"""OpenCode CLI adapter (`opencode run --format json`)."""

from __future__ import annotations

import json
from typing import Any, Iterable

from repo_replay.adapters._common import (
    AdapterContext,
    AdapterResult,
    BaseAdapter,
    check_cli_available,
    classify_tool_failure_lane,
    extract_text_content,
    looks_like_fence_block,
    parse_timestamp_s,
    run_streaming_command,
    summarize_tool_input,
)
from repo_replay.guards import RunWatchdog
from repo_replay.trace import ReplayEvent, classify_lane


def build_opencode_command(ctx: AdapterContext) -> list[str]:
    """Build the headless OpenCode CLI invocation for one replay turn."""
    cmd: list[str] = ["opencode", "run", "--format", "json"]
    if ctx.variant.model:
        cmd.extend(["--model", ctx.variant.model])
    if ctx.variant.extra_args:
        cmd.extend(ctx.variant.extra_args)
    cmd.append(ctx.prompt)
    return cmd


def _extract_opencode_tokens(tokens: Any) -> tuple[int, int, int]:
    if not isinstance(tokens, dict):
        return (0, 0, 0)
    tok_in = int(tokens.get("input") or tokens.get("input_tokens") or 0)
    tok_out = int(tokens.get("output") or tokens.get("output_tokens") or 0) + int(
        tokens.get("reasoning") or 0
    )
    cache = tokens.get("cache")
    if isinstance(cache, dict):
        cache_read = int(cache.get("read") or 0)
        tok_in += int(cache.get("write") or 0)
    else:
        cache_read = int(tokens.get("cache_read") or tokens.get("cache_read_tokens") or 0)
    return (tok_in, tok_out, cache_read)


def parse_opencode_stream_lines(
    lines: Iterable[str],
    turn: int = 1,
    time_offset_s: float = 0.0,
) -> tuple[list[ReplayEvent], str, str, float]:
    """Parse OpenCode `run --format json` JSONL lines into normalized ReplayEvents.

    Returns `(events, final_message, session_id, total_cost_usd)`.
    """
    events: list[ReplayEvent] = []
    session_id = ""
    final_message = ""
    total_cost_usd = 0.0

    first_ts: float | None = None
    synthetic_step = 0

    def _next_offset(obj: dict[str, Any]) -> tuple[float, float | None]:
        nonlocal first_ts, synthetic_step
        ts = parse_timestamp_s(obj.get("timestamp") or obj.get("ts"))
        if ts is not None:
            if first_ts is None:
                first_ts = ts
            return (round(time_offset_s + max(0.0, ts - first_ts), 3), ts)
        offset = round(time_offset_s + synthetic_step * 0.5, 3)
        synthetic_step += 1
        return (offset, None)

    for raw_line in lines:
        line = (raw_line or "").strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        sid = obj.get("sessionID") or obj.get("session_id")
        if isinstance(sid, str) and sid:
            session_id = sid

        ev_type = str(obj.get("type", "")).lower()
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}

        if ev_type == "tool_use":
            offset, _ = _next_offset(obj)
            tool_name = str(part.get("tool") or obj.get("tool") or "tool")
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            tool_input = state.get("input") if "input" in state else (part.get("input") or obj.get("input"))
            status = str(state.get("status") or obj.get("status") or "completed").lower()
            err = state.get("error") or obj.get("error")
            output = extract_text_content(err if err else (state.get("output") or obj.get("output") or ""))
            summary = summarize_tool_input(tool_name, tool_input)

            dur_s = 0.1
            time_info = state.get("time") if isinstance(state.get("time"), dict) else {}
            t_start = parse_timestamp_s(time_info.get("start"))
            t_end = parse_timestamp_s(time_info.get("end"))
            if t_start is not None and t_end is not None and t_end >= t_start:
                dur_s = round(max(0.01, t_end - t_start), 3)

            ok = (err is None) and status not in ("error", "failed") and not looks_like_fence_block(output)
            base_lane = classify_lane(tool_name, summary, ok=True)
            lane = base_lane if ok else classify_tool_failure_lane(tool_name, summary, base_lane, output)

            events.append(
                ReplayEvent(
                    ts_offset_s=offset,
                    duration_s=dur_s,
                    lane=lane,
                    tool=tool_name,
                    summary=summary,
                    ok=ok,
                    turn=turn,
                    detail=output,
                )
            )
            continue

        if ev_type == "text":
            text = str(part.get("text") or obj.get("text") or "").strip()
            if text:
                final_message = text
                offset, _ = _next_offset(obj)
                events.append(
                    ReplayEvent(
                        ts_offset_s=offset,
                        duration_s=0.05,
                        lane="message",
                        tool="text",
                        summary=" ".join(text.split())[:160],
                        ok=True,
                        turn=turn,
                        detail=text[:2000],
                    )
                )
            continue

        if ev_type == "step_finish":
            cost = float(part.get("cost") if part.get("cost") is not None else (obj.get("cost") or 0.0))
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else obj.get("tokens")
            tok_in, tok_out, cache_read = _extract_opencode_tokens(tokens)
            total_cost_usd += max(0.0, cost)
            if events:
                events[-1].tokens_in += tok_in
                events[-1].tokens_out += tok_out
                events[-1].cache_read_tokens += cache_read
                events[-1].cost_usd = round(events[-1].cost_usd + max(0.0, cost), 6)
            else:
                offset, _ = _next_offset(obj)
                events.append(
                    ReplayEvent(
                        ts_offset_s=offset,
                        duration_s=0.05,
                        lane="message",
                        tool="step_finish",
                        summary=str(part.get("reason") or "step_finish"),
                        ok=True,
                        turn=turn,
                        tokens_in=tok_in,
                        tokens_out=tok_out,
                        cache_read_tokens=cache_read,
                        cost_usd=round(max(0.0, cost), 6),
                    )
                )
            continue

        if ev_type == "error":
            offset, _ = _next_offset(obj)
            err_msg = extract_text_content(obj.get("error") or part.get("error") or obj.get("message") or obj)
            events.append(
                ReplayEvent(
                    ts_offset_s=offset,
                    duration_s=0.05,
                    lane="fence_block" if looks_like_fence_block(err_msg) else "error",
                    tool="opencode",
                    summary=err_msg[:160],
                    ok=False,
                    turn=turn,
                    detail=err_msg,
                )
            )

    return (events, final_message, session_id, round(total_cost_usd, 6))


class OpenCodeAdapter(BaseAdapter):
    """Adapter executing OpenCode CLI in headless JSON mode."""

    name = "opencode"

    def check_available(self) -> tuple[bool, str]:
        return check_cli_available("opencode")

    def run(self, ctx: AdapterContext) -> AdapterResult:
        cmd = build_opencode_command(ctx)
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
            if str(obj.get("type", "")).lower() == "step_finish":
                part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
                c = part.get("cost") if part.get("cost") is not None else obj.get("cost")
                if isinstance(c, (int, float)) and c > 0:
                    live_cost += float(c)
                    watchdog.update_cost(live_cost)

        run_out = run_streaming_command(
            cmd=cmd,
            ctx=ctx,
            adapter_name=self.name,
            on_stdout_line=_on_line,
        )
        events, final_message, session_id, cost_usd = parse_opencode_stream_lines(
            run_out.stdout_lines,
            turn=ctx.turn_offset + 1,
            time_offset_s=ctx.time_offset_s,
        )
        final_cost = max(cost_usd, live_cost)
        if run_out.exit_code == 127 and not events:
            events.append(
                ReplayEvent(
                    ts_offset_s=ctx.time_offset_s,
                    duration_s=run_out.duration_s,
                    lane="error",
                    tool="opencode",
                    summary=run_out.stderr_text or "opencode binary not found",
                    ok=False,
                    turn=ctx.turn_offset + 1,
                    detail=run_out.stderr_text,
                )
            )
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
