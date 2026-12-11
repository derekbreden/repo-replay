"""Unit tests for repo_replay.guards (telemetry, admission, budget tracker, and watchdog)."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from repo_replay.guards import (
    BudgetTracker,
    HostTelemetry,
    RunWatchdog,
    check_admission,
    parse_linux_meminfo,
    parse_macos_swapusage,
    sample_host_telemetry,
)
from repo_replay.schema import GuardConfig


class TestTelemetryParsers(unittest.TestCase):
    def test_parse_macos_swapusage_megabytes(self) -> None:
        raw = "vm.swapusage: total = 6144.00M  used = 5071.44M  free = 1072.56M  (encrypted)"
        used_gb, total_gb = parse_macos_swapusage(raw)
        self.assertAlmostEqual(total_gb, 6.0, places=3)
        self.assertAlmostEqual(used_gb, 5071.44 / 1024.0, places=3)

    def test_parse_macos_swapusage_mixed_units(self) -> None:
        raw_g = "total = 8.00G  used = 512.00M  free = 7.50G"
        used_gb, total_gb = parse_macos_swapusage(raw_g)
        self.assertAlmostEqual(total_gb, 8.0, places=3)
        self.assertAlmostEqual(used_gb, 0.5, places=3)

        raw_kb = "total = 2097152K  used = 1048576K  free = 1048576K"
        used_gb, total_gb = parse_macos_swapusage(raw_kb)
        self.assertAlmostEqual(total_gb, 2.0, places=3)
        self.assertAlmostEqual(used_gb, 1.0, places=3)

        raw_b = f"total = {1024**3}B  used = {512 * 1024**2}B  free = {512 * 1024**2}B"
        used_gb, total_gb = parse_macos_swapusage(raw_b)
        self.assertAlmostEqual(total_gb, 1.0, places=3)
        self.assertAlmostEqual(used_gb, 0.5, places=3)

    def test_parse_macos_swapusage_empty(self) -> None:
        self.assertEqual(parse_macos_swapusage(""), (0.0, 0.0))

    def test_parse_linux_meminfo_normal_warn_critical(self) -> None:
        normal = """
MemTotal:       16777216 kB
MemFree:         2097152 kB
MemAvailable:    8388608 kB
SwapTotal:       4194304 kB
SwapFree:        3145728 kB
"""
        used, total, pressure = parse_linux_meminfo(normal)
        self.assertAlmostEqual(total, 4.0, places=3)
        self.assertAlmostEqual(used, 1.0, places=3)
        self.assertEqual(pressure, 1)

        warn = """
MemTotal:       16777216 kB
MemAvailable:    2097152 kB
SwapTotal:       4194304 kB
SwapFree:        2097152 kB
"""
        used_w, total_w, pressure_w = parse_linux_meminfo(warn)
        self.assertAlmostEqual(used_w, 2.0, places=3)
        self.assertAlmostEqual(total_w, 4.0, places=3)
        self.assertEqual(pressure_w, 2)

        critical = """
MemTotal:       16777216 kB
MemAvailable:     524288 kB
SwapTotal:       4194304 kB
SwapFree:         102400 kB
"""
        _used_c, _total_c, pressure_c = parse_linux_meminfo(critical)
        self.assertEqual(pressure_c, 4)

    def test_parse_linux_meminfo_fallback_without_memavailable(self) -> None:
        legacy = """
MemTotal:       10485760 kB
MemFree:          200000 kB
Buffers:          100000 kB
Cached:           100000 kB
SwapTotal:       2097152 kB
SwapFree:        2097152 kB
"""
        used, total, pressure = parse_linux_meminfo(legacy)
        self.assertAlmostEqual(used, 0.0, places=3)
        self.assertAlmostEqual(total, 2.0, places=3)
        self.assertEqual(pressure, 4)

    def test_sample_host_telemetry_live_and_missing_child_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nonexistent = Path(tmp) / "does" / "not" / "exist"
            tel = sample_host_telemetry(nonexistent)
            self.assertEqual(tel.platform, sys.platform)
            self.assertGreater(tel.free_disk_gb, 0.0)
            self.assertIn(tel.memory_pressure, (1, 2, 4))

    def test_sample_host_telemetry_probe_failure_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("repo_replay.guards.sys.platform", "darwin"):
                with mock.patch(
                    "repo_replay.guards.subprocess.run",
                    side_effect=OSError("sysctl missing"),
                ):
                    tel = sample_host_telemetry(Path(tmp))
                    self.assertEqual(tel.platform, "darwin")
                    self.assertEqual(tel.swap_used_gb, 0.0)
                    self.assertTrue(any("sysctl" in n for n in tel.notes))


class TestAdmissionAndBudget(unittest.TestCase):
    def test_check_admission_pass_and_reject(self) -> None:
        cfg = GuardConfig(min_free_disk_gb=5.0, max_swap_used_gb=8.0, max_memory_pressure=3)
        healthy = HostTelemetry(
            platform="darwin",
            free_disk_gb=20.0,
            swap_used_gb=4.0,
            swap_total_gb=8.0,
            memory_pressure=2,
        )
        ok, reasons = check_admission(healthy, cfg)
        self.assertTrue(ok)
        self.assertEqual(reasons, [])

        stressed = HostTelemetry(
            platform="darwin",
            free_disk_gb=2.5,
            swap_used_gb=9.5,
            swap_total_gb=10.0,
            memory_pressure=4,
        )
        ok2, reasons2 = check_admission(stressed, cfg)
        self.assertFalse(ok2)
        self.assertEqual(len(reasons2), 3)

    def test_budget_tracker_thread_safety(self) -> None:
        tracker = BudgetTracker(max_total_cost_usd=10.0)
        errors: list[Exception] = []

        def _worker() -> None:
            try:
                for _ in range(50):
                    tracker.add_cost(0.02)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertAlmostEqual(tracker.total_cost(), 4.0, places=4)
        self.assertAlmostEqual(tracker.remaining_budget(), 6.0, places=4)
        self.assertFalse(tracker.is_exceeded())

        tracker.add_cost(6.5)
        self.assertEqual(tracker.remaining_budget(), 0.0)
        self.assertTrue(tracker.is_exceeded())


class TestRunWatchdog(unittest.TestCase):
    def _healthy_telemetry(self, _path: Path) -> HostTelemetry:
        return HostTelemetry(
            platform="darwin",
            free_disk_gb=50.0,
            swap_used_gb=1.0,
            swap_total_gb=8.0,
            memory_pressure=1,
        )

    def test_watchdog_timeout_kills_entire_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_file = Path(tmp) / "child.pid"
            # Spawn a parent shell that spawns a background sleep grandchild and waits
            script = f"sleep 60 & echo $! > {child_pid_file}; wait"
            proc = subprocess.Popen(
                ["/bin/sh", "-c", script],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # Wait briefly for grandchild PID to be recorded
            deadline = time.monotonic() + 2.0
            while not child_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

            cfg = GuardConfig(
                max_minutes_per_run=0.004,  # ~0.24s
                poll_interval_s=0.04,
            )
            budget = BudgetTracker(max_total_cost_usd=10.0)
            wd = RunWatchdog(
                guards=cfg,
                budget=budget,
                disk_path=Path(tmp),
                telemetry_fn=self._healthy_telemetry,
                grace_seconds=0.5,
            )
            wd.start(proc)
            try:
                proc.wait(timeout=4.0)
            finally:
                wd.stop()
                if proc.stdout is not None:
                    proc.stdout.close()

            self.assertEqual(wd.trip_reason, "timeout")
            self.assertIsNotNone(proc.poll())
            # Give kernel a brief moment to reap the grandchild
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_watchdog_run_budget_kill_switch_and_sigkill_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Process that traps/ignores SIGTERM so SIGKILL escalation is exercised
            py_code = (
                "import signal, time; "
                "signal.signal(signal.SIGTERM, lambda s, f: None); "
                "print('ready', flush=True); "
                "time.sleep(60)"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", py_code],
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            assert proc.stdout is not None
            self.assertEqual(proc.stdout.readline().strip(), "ready")

            cfg = GuardConfig(max_cost_usd_per_run=0.50, max_total_cost_usd=5.0, poll_interval_s=0.1)
            budget = BudgetTracker(max_total_cost_usd=5.0)
            wd = RunWatchdog(
                guards=cfg,
                budget=budget,
                disk_path=Path(tmp),
                telemetry_fn=self._healthy_telemetry,
                grace_seconds=0.25,
            )
            wd.start(proc)
            try:
                self.assertEqual(wd.update_cost(0.25), "")
                self.assertAlmostEqual(budget.total_cost(), 0.25, places=4)
                reason = wd.update_cost(0.60)
                self.assertEqual(reason, "run_budget_exceeded")
                proc.wait(timeout=3.0)
            finally:
                wd.stop()
                if proc.stdout is not None:
                    proc.stdout.close()

            self.assertEqual(wd.trip_reason, "run_budget_exceeded")
            self.assertEqual(proc.returncode, -signal.SIGKILL)
            self.assertAlmostEqual(budget.total_cost(), 0.60, places=4)

    def test_watchdog_suite_budget_exceeded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
            cfg = GuardConfig(max_cost_usd_per_run=5.0, max_total_cost_usd=1.0, poll_interval_s=0.1)
            budget = BudgetTracker(max_total_cost_usd=1.0, initial_cost_usd=0.80)
            wd = RunWatchdog(
                guards=cfg,
                budget=budget,
                disk_path=Path(tmp),
                telemetry_fn=self._healthy_telemetry,
                grace_seconds=0.3,
            )
            wd.start(proc)
            try:
                reason = wd.update_cost(0.30)
                self.assertEqual(reason, "suite_budget_exceeded")
                proc.wait(timeout=3.0)
            finally:
                wd.stop()
                if proc.stdout is not None:
                    proc.stdout.close()
            self.assertIsNotNone(proc.poll())

    def test_watchdog_emergency_disk_and_memory_pressure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            low_disk = HostTelemetry("darwin", free_disk_gb=0.5, swap_used_gb=1.0, swap_total_gb=8.0, memory_pressure=1)
            cfg = GuardConfig(emergency_free_disk_gb=2.0, poll_interval_s=0.05)
            wd_disk = RunWatchdog(
                guards=cfg,
                budget=BudgetTracker(10.0),
                disk_path=Path(tmp),
                telemetry_fn=lambda _p: low_disk,
            )
            self.assertEqual(wd_disk.check_now(), "emergency_disk")

            high_pressure = HostTelemetry("darwin", free_disk_gb=50.0, swap_used_gb=1.0, swap_total_gb=8.0, memory_pressure=4)
            wd_mem = RunWatchdog(
                guards=cfg,
                budget=BudgetTracker(10.0),
                disk_path=Path(tmp),
                telemetry_fn=lambda _p: high_pressure,
            )
            self.assertEqual(wd_mem.check_now(), "memory_pressure")


if __name__ == "__main__":
    unittest.main()
