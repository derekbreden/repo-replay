"""Shared base classes, subprocess streaming runner, and parsing helpers for adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from repo_replay.guards import BudgetTracker, RunWatchdog
from repo_replay.schema import GuardConfig, ScenarioSpec, VariantSpec
from repo_replay.trace import ReplayEvent, classify_lane

_FENCE_MARKERS = (
    "repo-replay fence",
    "blocked by fence",
    "blocked by repo-replay",
    "repo_replay_fence",
    "fence_block",
    "the user is away during this automated replay",
    "blocked by stand-in",
    "stand-in blocked",
)


@dataclass
class AdapterContext:
    """Execution context passed to every agent adapter for one turn."""

    workdir: Path
    slot_dir: Path
    variant: VariantSpec
    scenario: ScenarioSpec
    prompt: str
    env: dict[str, str]
    guards: GuardConfig
    budget: BudgetTracker
    claude_settings_path: Path | None = None
    antigravity_settings_path: Path | None = None
    fence_policy: dict[str, Any] | None = None
    fence_audit_path: Path | None = None
    resume_session_id: str = ""
    turn_offset: int = 0
    time_offset_s: float = 0.0
    fence_evaluator: Callable[..., Any] | None = None


@dataclass
class AdapterResult:
    """Normalized result returned by an agent adapter turn."""

    exit_code: int
    events: list[ReplayEvent]
    final_message: str
    session_id: str
    cost_usd: float
    duration_s: float
    aborted_reason: str
    raw_log_path: Path


class BaseAdapter:
    """Base interface implemented by all repo-replay agent adapters."""

    name: str = ""

    def run(self, ctx: AdapterContext) -> AdapterResult:
        raise NotImplementedError

    def check_available(self) -> tuple[bool, str]:
        return (True, f"{self.name} adapter ready")


def check_cli_available(
    binary: str,
    version_args: tuple[str, ...] = ("--version",),
) -> tuple[bool, str]:
    """Check whether a CLI binary exists on PATH and optionally inspect its version."""
    resolved = shutil.which(binary)
    if not resolved:
        return (False, f"'{binary}' binary not found on PATH")
    try:
        res = subprocess.run(
            [resolved, *version_args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        ver = (res.stdout or res.stderr or "").strip().splitlines()
        detail = ver[0][:120] if ver else resolved
        return (True, detail)
    except (OSError, subprocess.SubprocessError):
        return (True, resolved)


def looks_like_fence_block(text: str) -> bool:
    """Return True if tool/hook error text indicates a repo-replay fence or shim block."""
    lower = (text or "").lower()
    return any(marker in lower for marker in _FENCE_MARKERS)


def parse_timestamp_s(value: Any) -> float | None:
    """Parse an epoch seconds/milliseconds number or ISO-8601 timestamp into epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num > 1e11:  # epoch milliseconds
            return num / 1000.0
        return num
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            num = float(raw)
            return num / 1000.0 if num > 1e11 else num
        except ValueError:
            pass
        try:
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            return datetime.fromisoformat(raw).timestamp()
        except ValueError:
            return None
    return None


def summarize_tool_input(tool_name: str, tool_input: Any, max_len: int = 160) -> str:
    """Build a concise one-line summary of a tool invocation's arguments."""
    if isinstance(tool_input, str):
        return " ".join(tool_input.split())[:max_len]
    if isinstance(tool_input, dict):
        for key in (
            "command",
            "cmd",
            "file_path",
            "path",
            "target_file",
            "pattern",
            "query",
            "url",
            "question",
            "prompt",
            "description",
        ):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())[:max_len]
        if tool_input:
            try:
                compact = json.dumps(tool_input, ensure_ascii=False, separators=(",", ":"))
                return compact[:max_len]
            except TypeError:
                return str(tool_input)[:max_len]
    return tool_name[:max_len]


def extract_text_content(content: Any, max_len: int = 2000) -> str:
    """Extract readable text from a string, list of content blocks, or dict."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content[:max_len]
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content") or item.get("output")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)[:max_len]
    if isinstance(content, dict):
        for key in ("text", "output", "content", "message", "error"):
            val = content.get(key)
            if isinstance(val, str):
                return val[:max_len]
        try:
            return json.dumps(content, ensure_ascii=False)[:max_len]
        except TypeError:
            return str(content)[:max_len]
    return str(content)[:max_len]


def classify_tool_failure_lane(tool: str, summary: str, current_lane: str, detail: str) -> str:
    """Preserve `test` lane on failing tests (for thrash detection) and detect fence blocks."""
    if looks_like_fence_block(detail):
        return "fence_block"
    if current_lane == "test":
        return "test"
    if current_lane in ("fence_block", "compaction", "nudge"):
        return current_lane
    return classify_lane(tool, summary, ok=False)


def raw_log_path_for(ctx: AdapterContext, adapter_name: str, ext: str = ".jsonl") -> Path:
    ctx.slot_dir.mkdir(parents=True, exist_ok=True)
    turn = ctx.turn_offset + 1
    return ctx.slot_dir / f"{adapter_name}_turn{turn}{ext}"


@dataclass
class StreamingRunOutput:
    exit_code: int
    stdout_lines: list[str]
    stderr_text: str
    duration_s: float
    aborted_reason: str
    raw_log_path: Path


def run_streaming_command(
    cmd: list[str],
    ctx: AdapterContext,
    adapter_name: str,
    on_stdout_line: Callable[[str, RunWatchdog], None] | None = None,
    log_ext: str = ".jsonl",
) -> StreamingRunOutput:
    """Run a CLI subprocess under RunWatchdog, streaming stdout line by line into raw_log_path."""
    raw_path = raw_log_path_for(ctx, adapter_name, ext=log_ext)
    t0 = time.monotonic()

    watchdog = RunWatchdog(
        guards=ctx.guards,
        budget=ctx.budget,
        disk_path=ctx.slot_dir,
    )

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ctx.workdir),
            env=ctx.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raw_path.write_text(f"Failed to launch command: {exc}\n", encoding="utf-8")
        return StreamingRunOutput(
            exit_code=127,
            stdout_lines=[],
            stderr_text=str(exc),
            duration_s=round(time.monotonic() - t0, 4),
            aborted_reason="",
            raw_log_path=raw_path,
        )

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        total_len = 0
        for chunk in proc.stderr:
            if total_len < 65536:
                stderr_chunks.append(chunk)
                total_len += len(chunk)

    stderr_thread = threading.Thread(
        target=_drain_stderr,
        name=f"repo-replay-{adapter_name}-stderr",
        daemon=True,
    )
    stderr_thread.start()

    stdout_lines: list[str] = []
    watchdog.start(proc)
    try:
        assert proc.stdout is not None
        with raw_path.open("w", encoding="utf-8") as log_fh:
            for raw_line in proc.stdout:
                log_fh.write(raw_line)
                log_fh.flush()
                line = raw_line.rstrip("\r\n")
                stdout_lines.append(line)
                if on_stdout_line is not None:
                    on_stdout_line(line, watchdog)
                if watchdog.tripped:
                    break
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            watchdog.trip(watchdog.trip_reason or "timeout")
    finally:
        watchdog.stop()
        stderr_thread.join(timeout=2.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()

    stderr_text = "".join(stderr_chunks)
    if stderr_text.strip():
        stderr_log = raw_path.with_suffix(".stderr.log")
        stderr_log.write_text(stderr_text, encoding="utf-8")

    exit_code = proc.returncode if proc.returncode is not None else -1
    return StreamingRunOutput(
        exit_code=exit_code,
        stdout_lines=stdout_lines,
        stderr_text=stderr_text,
        duration_s=round(time.monotonic() - t0, 4),
        aborted_reason=watchdog.trip_reason,
        raw_log_path=raw_path,
    )
