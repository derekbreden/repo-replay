"""Generic command template adapter for arbitrary custom agent CLIs."""

from __future__ import annotations

import json
from typing import Iterable

from repo_replay.adapters._common import (
    AdapterContext,
    AdapterResult,
    BaseAdapter,
    looks_like_fence_block,
    run_streaming_command,
)
from repo_replay.guards import RunWatchdog
from repo_replay.trace import LANE_META, ReplayEvent, classify_lane


def format_generic_command(ctx: AdapterContext) -> list[str]:
    """Expand `{prompt}`, `{workdir}`, `{model}`, `{slot_dir}` placeholders in variant.command."""
    replacements = {
        "{prompt}": ctx.prompt,
        "{workdir}": str(ctx.workdir),
        "{model}": ctx.variant.model,
        "{slot_dir}": str(ctx.slot_dir),
        "{effort}": ctx.variant.effort,
        "{resume_session_id}": ctx.resume_session_id,
    }
    formatted: list[str] = []
    for token in ctx.variant.command:
        out = token
        for placeholder, value in replacements.items():
            if placeholder in out:
                out = out.replace(placeholder, value)
        formatted.append(out)
    return formatted


def parse_generic_output_lines(
    lines: Iterable[str],
    turn: int = 1,
    time_offset_s: float = 0.0,
    command_summary: str = "",
    exit_code: int = 0,
    duration_s: float = 0.0,
    stderr_text: str = "",
) -> tuple[list[ReplayEvent], str, str, float]:
    """Parse emitted ReplayEvent JSONL lines or synthesize clean command/message events."""
    events: list[ReplayEvent] = []
    plain_lines: list[str] = []
    session_id = ""
    final_message = ""
    total_cost_usd = 0.0
    step = 0

    for raw_line in lines:
        line = (raw_line or "").strip()
        if not line:
            continue
        parsed_event = False
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict):
                sid = obj.get("session_id")
                if isinstance(sid, str) and sid:
                    session_id = sid
                if "lane" in obj or "tool" in obj or "summary" in obj:
                    ev = ReplayEvent.from_dict(obj)
                    if "ts_offset_s" not in obj:
                        ev.ts_offset_s = round(time_offset_s + step * 0.25, 3)
                    else:
                        ev.ts_offset_s = round(time_offset_s + ev.ts_offset_s, 3)
                    ev.turn = int(obj.get("turn", turn))
                    if ev.lane not in LANE_META:
                        ev.lane = classify_lane(ev.tool, ev.summary, ok=ev.ok)
                    events.append(ev)
                    total_cost_usd += max(0.0, ev.cost_usd)
                    if ev.lane == "message" and (ev.detail or ev.summary):
                        final_message = ev.detail or ev.summary
                    step += 1
                    parsed_event = True
                elif "final_message" in obj or "total_cost_usd" in obj:
                    if isinstance(obj.get("final_message"), str):
                        final_message = obj["final_message"]
                    if isinstance(obj.get("total_cost_usd"), (int, float)):
                        total_cost_usd = max(total_cost_usd, float(obj["total_cost_usd"]))
                    parsed_event = True
        if not parsed_event:
            plain_lines.append(line)

    plain_text = "\n".join(plain_lines).strip()
    if not events:
        ok = exit_code == 0 and not looks_like_fence_block(plain_text + "\n" + stderr_text)
        lane = (
            "fence_block"
            if looks_like_fence_block(plain_text + "\n" + stderr_text)
            else ("shell" if ok else "error")
        )
        events.append(
            ReplayEvent(
                ts_offset_s=round(time_offset_s, 3),
                duration_s=round(max(0.01, duration_s), 3),
                lane=lane,
                tool="generic",
                summary=(command_summary or "generic command")[:160],
                ok=ok,
                turn=turn,
                detail=(plain_text or stderr_text)[:2000],
            )
        )
        if plain_text:
            events.append(
                ReplayEvent(
                    ts_offset_s=round(time_offset_s + max(0.01, duration_s), 3),
                    duration_s=0.05,
                    lane="message",
                    tool="assistant",
                    summary=" ".join(plain_text.split())[:160],
                    ok=ok,
                    turn=turn,
                    detail=plain_text[:2000],
                )
            )
    elif stderr_text.strip() and exit_code != 0:
        events.append(
            ReplayEvent(
                ts_offset_s=round(time_offset_s + max(0.01, duration_s), 3),
                duration_s=0.05,
                lane="error",
                tool="generic",
                summary=stderr_text.strip().splitlines()[0][:160],
                ok=False,
                turn=turn,
                detail=stderr_text[:2000],
            )
        )

    if not final_message and plain_text:
        final_message = plain_text

    return (events, final_message, session_id, round(total_cost_usd, 6))


class GenericAdapter(BaseAdapter):
    """Adapter executing a user-supplied command template under RunWatchdog."""

    name = "generic"

    def check_available(self) -> tuple[bool, str]:
        return (True, "generic template command adapter ready")

    def run(self, ctx: AdapterContext) -> AdapterResult:
        cmd = format_generic_command(ctx)
        if not cmd:
            raw_path = ctx.slot_dir / f"{self.name}_turn{ctx.turn_offset + 1}.jsonl"
            ctx.slot_dir.mkdir(parents=True, exist_ok=True)
            raw_path.write_text("", encoding="utf-8")
            return AdapterResult(
                exit_code=2,
                events=[
                    ReplayEvent(
                        ts_offset_s=ctx.time_offset_s,
                        duration_s=0.0,
                        lane="error",
                        tool="generic",
                        summary="variant.command is empty",
                        ok=False,
                        turn=ctx.turn_offset + 1,
                    )
                ],
                final_message="",
                session_id=ctx.resume_session_id,
                cost_usd=0.0,
                duration_s=0.0,
                aborted_reason="",
                raw_log_path=raw_path,
            )

        live_cost = 0.0

        def _on_line(line: str, watchdog: RunWatchdog) -> None:
            nonlocal live_cost
            s = line.strip()
            if not s.startswith("{"):
                return
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                return
            if not isinstance(obj, dict):
                return
            if isinstance(obj.get("total_cost_usd"), (int, float)):
                live_cost = max(live_cost, float(obj["total_cost_usd"]))
                watchdog.update_cost(live_cost)
            elif isinstance(obj.get("cost_usd"), (int, float)) and obj["cost_usd"] > 0:
                live_cost += float(obj["cost_usd"])
                watchdog.update_cost(live_cost)

        run_out = run_streaming_command(
            cmd=cmd,
            ctx=ctx,
            adapter_name=self.name,
            on_stdout_line=_on_line,
        )
        events, final_message, session_id, cost_usd = parse_generic_output_lines(
            run_out.stdout_lines,
            turn=ctx.turn_offset + 1,
            time_offset_s=ctx.time_offset_s,
            command_summary=" ".join(cmd),
            exit_code=run_out.exit_code,
            duration_s=run_out.duration_s,
            stderr_text=run_out.stderr_text,
        )
        final_cost = max(cost_usd, live_cost)
        return AdapterResult(
            exit_code=run_out.exit_code,
            events=events,
            final_message=final_message,
            session_id=session_id or ctx.resume_session_id,
            cost_usd=round(final_cost, 6),
            duration_s=run_out.duration_s,
            aborted_reason=run_out.aborted_reason,
            raw_log_path=run_out.raw_log_path,
        )
