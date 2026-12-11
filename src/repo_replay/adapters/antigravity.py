"""Antigravity CLI adapter (`agy -p ... --output-format stream-json`)."""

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


def build_antigravity_command(ctx: AdapterContext) -> list[str]:
    """Build the headless Antigravity (`agy`) CLI invocation for one replay turn."""
    cmd: list[str] = [
        "agy",
        "-p",
        ctx.prompt,
        "--output-format",
        "stream-json",
        "--mode",
        "auto",
        "--dangerously-skip-permissions",
    ]
    if ctx.variant.model:
        cmd.extend(["--model", ctx.variant.model])
    if ctx.variant.effort:
        cmd.extend(["--effort", ctx.variant.effort])
    if ctx.antigravity_settings_path is not None:
        cmd.extend(["--settings", str(ctx.antigravity_settings_path)])
    if ctx.resume_session_id:
        cmd.extend(["--conversation", ctx.resume_session_id])
    if ctx.variant.extra_args:
        cmd.extend(ctx.variant.extra_args)
    return cmd


def _extract_agy_usage(usage: Any) -> tuple[int, int, int]:
    if not isinstance(usage, dict):
        return (0, 0, 0)
    tok_in = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    tok_out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    cache_read = int(
        usage.get("cache_read_input_tokens")
        or usage.get("cached_tokens")
        or usage.get("cache_read_tokens")
        or 0
    )
    return (tok_in, tok_out, cache_read)


def parse_antigravity_stream_lines(
    lines: Iterable[str],
    turn: int = 1,
    time_offset_s: float = 0.0,
) -> tuple[list[ReplayEvent], str, str, float]:
    """Parse Antigravity `agy --output-format stream-json` lines into ReplayEvents.

    Supports both flat tool events (`tool_call`/`tool_use`/`tool_result`) and
    nested assistant message blocks. Returns `(events, final_message, session_id, total_cost_usd)`.
    """
    events: list[ReplayEvent] = []
    pending_tools: dict[str, tuple[ReplayEvent, float | None]] = {}
    session_id = ""
    final_message = ""
    last_text = ""
    total_cost_usd = 0.0
    accounted_cost_usd = 0.0
    total_event_tokens = 0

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

        sid = obj.get("conversation_id") or obj.get("conversationId") or obj.get("session_id")
        if isinstance(sid, str) and sid:
            session_id = sid

        ev_type = str(obj.get("type", "")).lower()

        if ev_type in ("init", "session", "conversation"):
            continue

        if ev_type == "system":
            subtype = str(obj.get("subtype", "")).lower()
            if "compact" in subtype:
                offset, _ = _next_offset(obj)
                events.append(
                    ReplayEvent(
                        ts_offset_s=offset,
                        duration_s=0.1,
                        lane="compaction",
                        tool="compaction",
                        summary=str(obj.get("message") or "Context compaction")[:160],
                        ok=True,
                        turn=turn,
                    )
                )
            elif "hook" in subtype or "fence" in subtype:
                reason = extract_text_content(obj.get("reason") or obj.get("stderr") or obj.get("message"))
                if (
                    str(obj.get("decision") or "").lower() in ("block", "deny")
                    or obj.get("exit_code") == 2
                    or looks_like_fence_block(reason)
                ):
                    offset, _ = _next_offset(obj)
                    events.append(
                        ReplayEvent(
                            ts_offset_s=offset,
                            duration_s=0.05,
                            lane="fence_block",
                            tool="fence_hook",
                            summary=(reason.splitlines()[0] if reason else "Blocked by fence")[:160],
                            ok=False,
                            turn=turn,
                            detail=reason,
                        )
                    )
            continue

        if ev_type in ("tool_use", "tool_call"):
            offset, raw_ts = _next_offset(obj)
            tool_name = str(obj.get("tool") or obj.get("name") or "tool")
            tool_id = str(obj.get("id") or obj.get("call_id") or obj.get("tool_use_id") or "")
            tool_input = obj.get("input") if "input" in obj else obj.get("arguments")
            summary = summarize_tool_input(tool_name, tool_input)
            lane = classify_lane(tool_name, summary, ok=True)
            ev = ReplayEvent(
                ts_offset_s=offset,
                duration_s=0.1,
                lane=lane,
                tool=tool_name,
                summary=summary,
                ok=True,
                turn=turn,
                meta={"tool_id": tool_id} if tool_id else {},
            )
            events.append(ev)
            if tool_id:
                pending_tools[tool_id] = (ev, raw_ts)
            continue

        if ev_type == "tool_result":
            tool_id = str(obj.get("tool_use_id") or obj.get("call_id") or obj.get("id") or "")
            is_error = bool(obj.get("is_error", False) or obj.get("ok") is False or obj.get("error"))
            detail = extract_text_content(obj.get("error") or obj.get("output") or obj.get("content"))
            fence_hit = looks_like_fence_block(detail)
            if tool_id and tool_id in pending_tools:
                ev, start_ts = pending_tools.pop(tool_id)
                end_ts = parse_timestamp_s(obj.get("timestamp") or obj.get("ts"))
                if start_ts is not None and end_ts is not None and end_ts >= start_ts:
                    ev.duration_s = round(max(0.01, end_ts - start_ts), 3)
                ev.detail = detail
                if fence_hit or is_error:
                    ev.ok = False
                    ev.lane = classify_tool_failure_lane(ev.tool, ev.summary, ev.lane, detail)
            elif fence_hit or is_error:
                offset, _ = _next_offset(obj)
                events.append(
                    ReplayEvent(
                        ts_offset_s=offset,
                        duration_s=0.05,
                        lane="fence_block" if fence_hit else "error",
                        tool=str(obj.get("tool") or "tool_result"),
                        summary=(detail.splitlines()[0] if detail else "Tool error")[:160],
                        ok=False,
                        turn=turn,
                        detail=detail,
                    )
                )
            continue

        if ev_type in ("assistant", "message", "text"):
            message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            tok_in, tok_out, cache_read = _extract_agy_usage(
                message.get("usage") if isinstance(message, dict) else obj.get("usage")
            )
            step_cost = float(obj.get("cost_usd") or 0.0)
            if step_cost > 0:
                accounted_cost_usd += step_cost
                total_cost_usd = max(total_cost_usd, accounted_cost_usd)

            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                usage_attached = False
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = str(block.get("type", "")).lower()
                    if btype in ("tool_use", "tool_call"):
                        offset, raw_ts = _next_offset(obj)
                        tool_name = str(block.get("name") or block.get("tool") or "tool")
                        tool_id = str(block.get("id") or "")
                        summary = summarize_tool_input(tool_name, block.get("input") or block.get("arguments"))
                        ev = ReplayEvent(
                            ts_offset_s=offset,
                            duration_s=0.1,
                            lane=classify_lane(tool_name, summary, ok=True),
                            tool=tool_name,
                            summary=summary,
                            ok=True,
                            turn=turn,
                            tokens_in=tok_in if not usage_attached else 0,
                            tokens_out=tok_out if not usage_attached else 0,
                            cache_read_tokens=cache_read if not usage_attached else 0,
                            cost_usd=step_cost if not usage_attached else 0.0,
                        )
                        if not usage_attached:
                            usage_attached = True
                            total_event_tokens += tok_in + tok_out
                        events.append(ev)
                        if tool_id:
                            pending_tools[tool_id] = (ev, raw_ts)
                    elif btype == "text":
                        txt = str(block.get("text") or "").strip()
                        if txt:
                            last_text = txt
                            offset, _ = _next_offset(obj)
                            events.append(
                                ReplayEvent(
                                    ts_offset_s=offset,
                                    duration_s=0.05,
                                    lane="message",
                                    tool="assistant",
                                    summary=" ".join(txt.split())[:160],
                                    ok=True,
                                    turn=turn,
                                    tokens_in=tok_in if not usage_attached else 0,
                                    tokens_out=tok_out if not usage_attached else 0,
                                    cache_read_tokens=cache_read if not usage_attached else 0,
                                    cost_usd=step_cost if not usage_attached else 0.0,
                                    detail=txt[:2000],
                                )
                            )
                            if not usage_attached:
                                usage_attached = True
                                total_event_tokens += tok_in + tok_out
            else:
                txt = str(obj.get("text") or (content if isinstance(content, str) else "")).strip()
                if txt:
                    last_text = txt
                    offset, _ = _next_offset(obj)
                    events.append(
                        ReplayEvent(
                            ts_offset_s=offset,
                            duration_s=0.05,
                            lane="message",
                            tool="assistant",
                            summary=" ".join(txt.split())[:160],
                            ok=True,
                            turn=turn,
                            tokens_in=tok_in,
                            tokens_out=tok_out,
                            cache_read_tokens=cache_read,
                            cost_usd=step_cost,
                            detail=txt[:2000],
                        )
                    )
                    total_event_tokens += tok_in + tok_out
            continue

        if ev_type == "user":
            message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            content = message.get("content", []) if isinstance(message, dict) else []
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and str(block.get("type", "")).lower() == "tool_result":
                        tid = str(block.get("tool_use_id") or "")
                        is_err = bool(block.get("is_error", False))
                        detail = extract_text_content(block.get("content"))
                        fence_hit = looks_like_fence_block(detail)
                        if tid and tid in pending_tools:
                            ev, start_ts = pending_tools.pop(tid)
                            end_ts = parse_timestamp_s(obj.get("timestamp") or obj.get("ts"))
                            if start_ts is not None and end_ts is not None and end_ts >= start_ts:
                                ev.duration_s = round(max(0.01, end_ts - start_ts), 3)
                            ev.detail = detail
                            if fence_hit or is_err:
                                ev.ok = False
                                ev.lane = classify_tool_failure_lane(ev.tool, ev.summary, ev.lane, detail)
            continue

        if ev_type == "result":
            res_text = obj.get("result") or obj.get("text")
            if isinstance(res_text, str) and res_text.strip():
                final_message = res_text.strip()
            cost_val = obj.get("total_cost_usd")
            if cost_val is None:
                cost_val = obj.get("cost_usd")
            if cost_val is not None:
                total_cost_usd = max(total_cost_usd, float(cost_val))
            tok_in, tok_out, cache_read = _extract_agy_usage(obj.get("usage"))
            rem_cost = max(0.0, total_cost_usd - accounted_cost_usd)
            is_err = bool(obj.get("is_error", False))
            need_tokens = total_event_tokens == 0 and (tok_in > 0 or tok_out > 0 or cache_read > 0)
            if is_err or rem_cost > 0 or need_tokens or not events:
                offset, _ = _next_offset(obj)
                summary_txt = final_message or str(obj.get("status") or "result")
                events.append(
                    ReplayEvent(
                        ts_offset_s=offset,
                        duration_s=0.05,
                        lane="error" if is_err else "message",
                        tool="result",
                        summary=" ".join(summary_txt.split())[:160],
                        ok=not is_err,
                        turn=turn,
                        tokens_in=tok_in if need_tokens else 0,
                        tokens_out=tok_out if need_tokens else 0,
                        cache_read_tokens=cache_read if need_tokens else 0,
                        cost_usd=round(rem_cost, 6),
                        detail=summary_txt[:2000],
                    )
                )
            continue

        if ev_type == "error":
            offset, _ = _next_offset(obj)
            err_msg = extract_text_content(obj.get("error") or obj.get("message") or obj)
            events.append(
                ReplayEvent(
                    ts_offset_s=offset,
                    duration_s=0.05,
                    lane="fence_block" if looks_like_fence_block(err_msg) else "error",
                    tool="agy",
                    summary=err_msg[:160],
                    ok=False,
                    turn=turn,
                    detail=err_msg,
                )
            )

    if not final_message:
        final_message = last_text

    return (events, final_message, session_id, round(total_cost_usd, 6))


class AntigravityAdapter(BaseAdapter):
    """Adapter executing Antigravity CLI (`agy`) in headless stream-json mode."""

    name = "antigravity"

    def check_available(self) -> tuple[bool, str]:
        return check_cli_available("agy")

    def run(self, ctx: AdapterContext) -> AdapterResult:
        cmd = build_antigravity_command(ctx)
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
            total_val = obj.get("total_cost_usd")
            if isinstance(total_val, (int, float)):
                live_cost = max(live_cost, float(total_val))
                watchdog.update_cost(live_cost)
            elif isinstance(obj.get("cost_usd"), (int, float)):
                c = float(obj["cost_usd"])
                if str(obj.get("type", "")).lower() == "result":
                    live_cost = max(live_cost, c)
                else:
                    live_cost += max(0.0, c)
                watchdog.update_cost(live_cost)

        run_out = run_streaming_command(
            cmd=cmd,
            ctx=ctx,
            adapter_name=self.name,
            on_stdout_line=_on_line,
        )
        events, final_message, session_id, cost_usd = parse_antigravity_stream_lines(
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
                    tool="agy",
                    summary=run_out.stderr_text or "agy binary not found",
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
