"""Host resource telemetry, admission control, suite budget tracking, and run watchdog."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from repo_replay.schema import GuardConfig

_UNIT_TO_GB: dict[str, float] = {
    "B": 1.0 / (1024.0**3),
    "K": 1.0 / (1024.0**2),
    "KB": 1.0 / (1024.0**2),
    "KIB": 1.0 / (1024.0**2),
    "M": 1.0 / 1024.0,
    "MB": 1.0 / 1024.0,
    "MIB": 1.0 / 1024.0,
    "G": 1.0,
    "GB": 1.0,
    "GIB": 1.0,
    "T": 1024.0,
    "TB": 1024.0,
    "TIB": 1024.0,
}

_SWAP_FIELD_RE = re.compile(
    r"\b(total|used|free)\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)",
    re.IGNORECASE,
)
_MEMINFO_LINE_RE = re.compile(r"^([A-Za-z0-9_()]+):\s+([0-9]+)\s*([A-Za-z]*)$")
_PSI_AVG10_RE = re.compile(r"^(some|full)\s+.*\bavg10=([0-9]+(?:\.[0-9]+)?)", re.MULTILINE)


@dataclass
class HostTelemetry:
    """Point-in-time snapshot of host disk, swap, and memory pressure."""

    platform: str
    free_disk_gb: float
    swap_used_gb: float
    swap_total_gb: float
    memory_pressure: int  # 1=normal, 2=warn, 4=critical
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _to_gb(value: float, unit: str) -> float:
    key = (unit or "B").strip().upper()
    factor = _UNIT_TO_GB.get(key)
    if factor is None:
        # Handle single-letter fallback (e.g., "Mbytes")
        factor = _UNIT_TO_GB.get(key[:1], 1.0 / (1024.0**3))
    return value * factor


def parse_macos_swapusage(text: str) -> tuple[float, float]:
    """Parse macOS `sysctl vm.swapusage` output into `(swap_used_gb, swap_total_gb)`.

    Supports output like:
      `vm.swapusage: total = 6144.00M  used = 5071.44M  free = 1072.56M  (encrypted)`
    Handles B, K, M, G, and T units.
    """
    values: dict[str, float] = {}
    for match in _SWAP_FIELD_RE.finditer(text or ""):
        key = match.group(1).lower()
        amount = float(match.group(2))
        unit = match.group(3)
        values[key] = _to_gb(amount, unit)
    used_gb = round(values.get("used", 0.0), 4)
    total_gb = round(values.get("total", 0.0), 4)
    return used_gb, total_gb


def parse_linux_meminfo(text: str) -> tuple[float, float, int]:
    """Parse Linux `/proc/meminfo` text into `(swap_used_gb, swap_total_gb, memory_pressure)`.

    `memory_pressure` uses the same 1/2/4 scale as macOS (1=normal, 2=warn, 4=critical).
    """
    fields_kb: dict[str, float] = {}
    for raw_line in (text or "").splitlines():
        m = _MEMINFO_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        name, raw_val, unit = m.group(1), float(m.group(2)), (m.group(3) or "kB").upper()
        if unit in ("", "B"):
            val_kb = raw_val / 1024.0
        elif unit in ("KB", "K", "KIB"):
            val_kb = raw_val
        elif unit in ("MB", "M", "MIB"):
            val_kb = raw_val * 1024.0
        elif unit in ("GB", "G", "GIB"):
            val_kb = raw_val * 1024.0 * 1024.0
        else:
            val_kb = raw_val
        fields_kb[name] = val_kb

    swap_total_kb = fields_kb.get("SwapTotal", 0.0)
    swap_free_kb = fields_kb.get("SwapFree", swap_total_kb)
    swap_used_kb = max(0.0, swap_total_kb - swap_free_kb)
    swap_used_gb = round(swap_used_kb / (1024.0 * 1024.0), 4)
    swap_total_gb = round(swap_total_kb / (1024.0 * 1024.0), 4)

    mem_total = fields_kb.get("MemTotal", 0.0)
    if "MemAvailable" in fields_kb:
        mem_avail = fields_kb["MemAvailable"]
    else:
        mem_avail = (
            fields_kb.get("MemFree", 0.0)
            + fields_kb.get("Buffers", 0.0)
            + fields_kb.get("Cached", 0.0)
        )

    pressure = 1
    if mem_total > 0:
        avail_ratio = mem_avail / mem_total
        if avail_ratio < 0.08:
            pressure = 4
        elif avail_ratio < 0.20:
            pressure = 2

    if swap_total_kb > 0:
        swap_ratio = swap_used_kb / swap_total_kb
        if swap_ratio >= 0.95 and pressure >= 2:
            pressure = 4
        elif swap_ratio >= 0.85 and pressure < 2:
            pressure = 2

    return swap_used_gb, swap_total_gb, pressure


def _parse_linux_psi_pressure(text: str) -> int:
    """Derive 1/2/4 memory pressure level from `/proc/pressure/memory`."""
    some_10 = 0.0
    full_10 = 0.0
    for m in _PSI_AVG10_RE.finditer(text or ""):
        kind, val = m.group(1), float(m.group(2))
        if kind == "some":
            some_10 = val
        elif kind == "full":
            full_10 = val
    if full_10 >= 10.0 or some_10 >= 40.0:
        return 4
    if full_10 >= 2.0 or some_10 >= 15.0:
        return 2
    return 1


def _existing_disk_probe_path(path: Path) -> Path:
    cur = Path(path).expanduser()
    try:
        cur = cur.resolve()
    except OSError:
        pass
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur if cur.exists() else Path.cwd()


def sample_host_telemetry(path: Path) -> HostTelemetry:
    """Sample cross-platform disk, swap, and memory pressure without crashing on missing probes."""
    plat = sys.platform
    notes: list[str] = []
    free_disk_gb = 0.0
    swap_used_gb = 0.0
    swap_total_gb = 0.0
    memory_pressure = 1

    try:
        probe_target = _existing_disk_probe_path(path)
        usage = shutil.disk_usage(probe_target)
        free_disk_gb = round(usage.free / (1024.0**3), 4)
    except OSError as exc:
        notes.append(f"disk_usage unavailable: {exc}")

    if plat == "darwin":
        try:
            res = subprocess.run(
                ["sysctl", "-n", "vm.swapusage"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                swap_used_gb, swap_total_gb = parse_macos_swapusage(res.stdout)
            else:
                notes.append(f"sysctl vm.swapusage failed (rc={res.returncode})")
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"sysctl vm.swapusage unavailable: {exc}")

        try:
            res = subprocess.run(
                ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                memory_pressure = int(res.stdout.strip().splitlines()[-1])
            else:
                notes.append(f"sysctl memory pressure failed (rc={res.returncode})")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            notes.append(f"sysctl memory pressure unavailable: {exc}")

    elif plat.startswith("linux"):
        meminfo_path = Path("/proc/meminfo")
        try:
            if meminfo_path.is_file():
                swap_used_gb, swap_total_gb, memory_pressure = parse_linux_meminfo(
                    meminfo_path.read_text(encoding="utf-8", errors="replace")
                )
            else:
                notes.append("/proc/meminfo not found")
        except OSError as exc:
            notes.append(f"/proc/meminfo unreadable: {exc}")

        psi_path = Path("/proc/pressure/memory")
        try:
            if psi_path.is_file():
                psi_level = _parse_linux_psi_pressure(
                    psi_path.read_text(encoding="utf-8", errors="replace")
                )
                memory_pressure = max(memory_pressure, psi_level)
        except OSError as exc:
            notes.append(f"/proc/pressure/memory unreadable: {exc}")
    else:
        notes.append(f"swap/memory telemetry unsupported on platform '{plat}'")

    return HostTelemetry(
        platform=plat,
        free_disk_gb=free_disk_gb,
        swap_used_gb=swap_used_gb,
        swap_total_gb=swap_total_gb,
        memory_pressure=memory_pressure,
        notes=notes,
    )


def check_admission(telemetry: HostTelemetry, cfg: GuardConfig) -> tuple[bool, list[str]]:
    """Verify whether the host meets minimum resource thresholds to admit a new run."""
    reasons: list[str] = []
    if telemetry.free_disk_gb < cfg.min_free_disk_gb:
        reasons.append(
            f"free disk {telemetry.free_disk_gb:.2f} GB < minimum {cfg.min_free_disk_gb:.2f} GB"
        )
    if telemetry.swap_used_gb > cfg.max_swap_used_gb:
        reasons.append(
            f"swap used {telemetry.swap_used_gb:.2f} GB > maximum {cfg.max_swap_used_gb:.2f} GB"
        )
    if telemetry.memory_pressure > cfg.max_memory_pressure:
        reasons.append(
            f"memory pressure {telemetry.memory_pressure} > maximum {cfg.max_memory_pressure}"
        )
    return (len(reasons) == 0, reasons)


class BudgetTracker:
    """Thread-safe tracker for cumulative suite-wide USD spend."""

    def __init__(self, max_total_cost_usd: float, initial_cost_usd: float = 0.0) -> None:
        self.max_total_cost_usd = float(max_total_cost_usd)
        self._lock = threading.Lock()
        self._total = max(0.0, float(initial_cost_usd))

    def add_cost(self, delta: float) -> float:
        """Add an incremental spend delta and return the updated total cost."""
        inc = float(delta)
        with self._lock:
            if inc > 0.0:
                self._total += inc
            return round(self._total, 6)

    def total_cost(self) -> float:
        with self._lock:
            return round(self._total, 6)

    def remaining_budget(self) -> float:
        with self._lock:
            return round(max(0.0, self.max_total_cost_usd - self._total), 6)

    def is_exceeded(self) -> bool:
        with self._lock:
            return self._total > self.max_total_cost_usd


def terminate_process_group(
    proc: subprocess.Popen[Any],
    grace_seconds: float = 3.0,
) -> None:
    """Terminate a process group cleanly with SIGTERM, escalating to SIGKILL after grace_seconds."""
    if proc.poll() is not None:
        return

    pgid: int | None = None
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError, OSError):
        pgid = None

    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.terminate()
            except OSError:
                pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass

    deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(min(0.05, max(0.01, deadline - time.monotonic())))

    if proc.poll() is None:
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


class RunWatchdog:
    """Live kill-switch monitoring runtime, per-run/suite USD spend, disk, and memory pressure."""

    def __init__(
        self,
        guards: GuardConfig,
        budget: BudgetTracker,
        disk_path: Path,
        telemetry_fn: Callable[[Path], HostTelemetry] = sample_host_telemetry,
        grace_seconds: float = 3.0,
    ) -> None:
        self.guards = guards
        self.budget = budget
        self.disk_path = Path(disk_path)
        self._telemetry_fn = telemetry_fn
        self._grace_seconds = float(grace_seconds)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[Any] | None = None
        self._thread: threading.Thread | None = None
        self._start_time = time.monotonic()
        self._run_cost_usd = 0.0
        self._reported_to_budget = 0.0
        self._trip_reason = ""

    @property
    def trip_reason(self) -> str:
        with self._lock:
            return self._trip_reason

    @property
    def tripped(self) -> bool:
        with self._lock:
            return bool(self._trip_reason)

    @property
    def run_cost_usd(self) -> float:
        with self._lock:
            return round(self._run_cost_usd, 6)

    @property
    def elapsed_s(self) -> float:
        return max(0.0, time.monotonic() - self._start_time)

    def attach(self, proc: subprocess.Popen[Any] | None) -> None:
        """Attach or swap the currently active subprocess monitored by this watchdog."""
        with self._lock:
            self._proc = proc
            already_tripped = bool(self._trip_reason)
        if already_tripped and proc is not None:
            terminate_process_group(proc, grace_seconds=self._grace_seconds)

    def start(self, proc: subprocess.Popen[Any] | None = None) -> "RunWatchdog":
        """Begin background polling of time, budget, disk, and memory pressure."""
        self._start_time = time.monotonic()
        self._stop_event.clear()
        if proc is not None:
            self.attach(proc)
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._poll_loop,
                name="repo-replay-watchdog",
                daemon=True,
            )
            self._thread.start()
        return self

    def stop(self) -> None:
        """Stop the background polling thread cleanly."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, self.guards.poll_interval_s + 0.5))

    def __enter__(self) -> "RunWatchdog":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def update_cost(self, cumulative_run_cost_usd: float) -> str:
        """Update cumulative cost for this run, sync delta into BudgetTracker, and enforce caps."""
        cost = max(0.0, float(cumulative_run_cost_usd))
        delta = 0.0
        with self._lock:
            if cost > self._run_cost_usd:
                delta = cost - self._reported_to_budget
                self._run_cost_usd = cost
                self._reported_to_budget = cost
        if delta > 0.0:
            self.budget.add_cost(delta)

        if cost > self.guards.max_cost_usd_per_run:
            return self.trip("run_budget_exceeded")
        if self.budget.is_exceeded() or self.budget.total_cost() > self.guards.max_total_cost_usd:
            return self.trip("suite_budget_exceeded")
        return self.trip_reason

    def trip(self, reason: str) -> str:
        """Record the first trip reason and terminate any attached process group."""
        proc_to_kill: subprocess.Popen[Any] | None = None
        with self._lock:
            if not self._trip_reason:
                self._trip_reason = reason
            recorded = self._trip_reason
            proc_to_kill = self._proc
        self._stop_event.set()
        if proc_to_kill is not None:
            terminate_process_group(proc_to_kill, grace_seconds=self._grace_seconds)
        return recorded

    def check_now(self) -> str:
        """Run one synchronous check across timeout, budgets, emergency disk, and memory pressure."""
        if self.tripped:
            return self.trip_reason

        if self.elapsed_s > self.guards.max_minutes_per_run * 60.0:
            return self.trip("timeout")

        if self.run_cost_usd > self.guards.max_cost_usd_per_run:
            return self.trip("run_budget_exceeded")

        if self.budget.is_exceeded() or self.budget.total_cost() > self.guards.max_total_cost_usd:
            return self.trip("suite_budget_exceeded")

        try:
            telemetry = self._telemetry_fn(self.disk_path)
        except Exception:
            return self.trip_reason

        if telemetry.free_disk_gb < self.guards.emergency_free_disk_gb:
            return self.trip("emergency_disk")

        if (
            telemetry.memory_pressure > self.guards.max_memory_pressure
            or telemetry.swap_used_gb > self.guards.max_swap_used_gb
        ):
            return self.trip("memory_pressure")

        return ""

    def _poll_loop(self) -> None:
        interval = max(0.02, float(self.guards.poll_interval_s))
        while not self._stop_event.wait(interval):
            if self.check_now():
                return
            with self._lock:
                proc = self._proc
            if proc is not None and proc.poll() is not None:
                return
