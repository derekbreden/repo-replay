"""OpenAI Codex CLI adapter (`codex exec --json`)."""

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


def build_codex_command(ctx: AdapterContext) -> list[str]:
    """Build the headless Codex CLI invocation for one replay turn."""
    cmd: list[str] = ["codex", "exec", "--json", "--full-auto"]
    if ctx.variant.model:
        cmd.extend(["--model", ctx.variant.model])
    if ctx.variant.extra_args:
        cmd.extend(ctx.variant.extra_args)
    cmd.append(ctx.prompt)
    return cmd


def _make_codex_item_event(
    item: dict[str, Any],
    offset: float,
    turn: int,
) -> tuple[ReplayEvent | None, str]:
    item_type = str(item.get("type", "")).lower()
    status = str(item.get("status", "completed")).lower()

    if item_type == "command_execution":
        command = str(item.get("command") or "")
        exit_code = item.get("exit_code")
        output = extract_text_content(item.get("aggregated_output") or item.get("output") or "")
        ok = (exit_code in (None, 0)) and status != "failed" and not looks_like_fence_block(output)
        base_lane = classify_lane("shell", command, ok=True)
        lane = base_lane if ok else classify_tool_failure_lane("shell", command, base_lane, output)
        return (
            ReplayEvent(
                ts_offset_s=offset,
                duration_s=0.1,
                lane=lane,
                tool="command_execution",
                summary=command[:160],
                ok=ok,
                turn=turn,
                detail=output,
                meta={"exit_code": exit_code} if exit_code is not None else {},
            ),
            "",
        )

    if item_type == "file_change":
        changes = item.get("changes") or []
        paths: list[str] = []
        if isinstance(changes, list):
            for ch in changes:
                if isinstance(ch, dict) and ch.get("path"):
                    paths.append(str(ch["path"]))
                elif isinstance(ch, str):
                    paths.append(ch)
        summary = ", ".join(paths)[:160] if paths else "file_change"
        ok = status != "failed"
        return (
            ReplayEvent(
                ts_offset_s=offset,
                duration_s=0.1,
                lane="edit" if ok else "error",
                tool="apply_patch",
                summary=summary,
                ok=ok,
                turn=turn,
                detail=json.dumps(changes, ensure_ascii=False)[:2000] if changes else "",
            ),
            "",
        )

    if item_type == "mcp_tool_call":
        server = str(item.get("server") or "mcp")
        tool_name = str(item.get("tool") or "call")
        full_tool = f"mcp__{server}__{tool_name}"
        summary = summarize_tool_input(full_tool, item.get("arguments"))
        err = item.get("error")
        detail = extract_text_content(err if err else item.get("result"))
        ok = (err is None) and status != "failed" and not looks_like_fence_block(detail)
        lane = "fence_block" if looks_like_fence_block(detail) else ("mcp" if ok else "error")
        return (
            ReplayEvent(
                ts_offset_s=offset,
                duration_s=0.1,
                lane=lane,
                tool=full_tool,
                summary=summary,
                ok=ok,
                turn=turn,
                detail=detail,
            ),
            "",
        )

    if item_type == "agent_message":
        text = str(item.get("text") or "").strip()
        if not text:
            return (None, "")
        return (
            ReplayEvent(
                ts_offset_s=offset,
                duration_s=0.05,
                lane="message",
                tool="agent_message",
                summary=" ".join(text.split())[:160],
                ok=True,
                turn=turn,
                detail=text[:2000],
            ),
            text,
        )

    if item_type == "web_search":
        query = str(item.get("query") or "")
        return (
            ReplayEvent(
                ts_offset_s=offset,
                duration_s=0.1,
                lane="search",
                tool="web_search",
                summary=query[:160],
                ok=status != "failed",
                turn=turn,
            ),
            "",
        )

    if item_type == "error":
        msg = extract_text_content(item.get("message") or item)
        return (
            ReplayEvent(
                ts_offset_s=offset,
                duration_s=0.05,
                lane="fence_block" if looks_like_fence_block(msg) else "error",
                tool="codex",
                summary=msg[:160],
                ok=False,
                turn=turn,
                detail=msg,
            ),
            "",
        )

    return (None, "")


def parse_codex_stream_lines(
    lines: Iterable[str],
    turn: int = 1,
    time_offset_s: float = 0.0,
) -> tuple[list[ReplayEvent], str, str, float]:
    """Parse Codex `exec --json` JSONL lines into normalized ReplayEvents.

    Returns `(events, final_message, session_id, total_cost_usd)`.
    """
    events: list[ReplayEvent] = []
    started_items: dict[str, tuple[ReplayEvent, float | None]] = {}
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

        ev_type = str(obj.get("type", "")).lower()

        if ev_type == "thread.started":
            tid = obj.get("thread_id") or obj.get("session_id")
            if isinstance(tid, str) and tid:
                session_id = tid
            continue

        if ev_type == "item.started":
            item = obj.get("item")
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            offset, raw_ts = _next_offset(obj)
            ev, msg = _make_codex_item_event(item, offset, turn)
            if msg:
                final_message = msg
            if ev is not None:
                events.append(ev)
                if item_id:
                    started_items[item_id] = (ev, raw_ts)
            continue

        if ev_type == "item.completed":
            item = obj.get("item")
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            offset, raw_ts = _next_offset(obj)
            completed_ev, msg = _make_codex_item_event(item, offset, turn)
            if msg:
                final_message = msg
            if item_id and item_id in started_items and completed_ev is not None:
                existing, start_ts = started_items.pop(item_id)
                existing.lane = completed_ev.lane
                existing.tool = completed_ev.tool
                existing.summary = completed_ev.summary or existing.summary
                existing.ok = completed_ev.ok
                existing.detail = completed_ev.detail
                existing.meta.update(completed_ev.meta)
                if start_ts is not None and raw_ts is not None and raw_ts >= start_ts:
                    existing.duration_s = round(max(0.01, raw_ts - start_ts), 3)
            elif completed_ev is not None:
                events.append(completed_ev)
            continue

        if ev_type == "turn.completed":
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            tok_in = int(usage.get("input_tokens") or 0)
            tok_out = int(usage.get("output_tokens") or 0)
            cache_read = int(usage.get("cached_input_tokens") or usage.get("cache_read_tokens") or 0)
            cost = float(obj.get("total_cost_usd") or obj.get("cost_usd") or 0.0)
            if cost > 0:
                total_cost_usd += cost
            if events:
                events[-1].tokens_in += tok_in
                events[-1].tokens_out += tok_out
                events[-1].cache_read_tokens += cache_read
                events[-1].cost_usd = round(events[-1].cost_usd + cost, 6)
            else:
                offset, _ = _next_offset(obj)
                events.append(
                    ReplayEvent(
                        ts_offset_s=offset,
                        duration_s=0.05,
                        lane="message",
                        tool="turn.completed",
                        summary="Turn completed",
                        ok=True,
                        turn=turn,
                        tokens_in=tok_in,
                        tokens_out=tok_out,
                        cache_read_tokens=cache_read,
                        cost_usd=round(cost, 6),
                    )
                )
            continue

        if ev_type in ("turn.failed", "error"):
            offset, _ = _next_offset(obj)
            err_msg = extract_text_content(obj.get("error") or obj.get("message") or obj)
            events.append(
                ReplayEvent(
                    ts_offset_s=offset,
                    duration_s=0.05,
                    lane="fence_block" if looks_like_fence_block(err_msg) else "error",
                    tool="codex",
                    summary=err_msg[:160],
                    ok=False,
                    turn=turn,
                    detail=err_msg,
                )
            )

    return (events, final_message, session_id, round(total_cost_usd, 6))


class CodexAdapter(BaseAdapter):
    """Adapter executing OpenAI Codex CLI in headless JSONL mode."""

    name = "codex"

    def check_available(self) -> tuple[bool, str]:
        return check_cli_available("codex")

    def run(self, ctx: AdapterContext) -> AdapterResult:
        cmd = build_codex_command(ctx)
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
            if isinstance(obj, dict):
                c = obj.get("total_cost_usd") or obj.get("cost_usd")
                if isinstance(c, (int, float)) and c > 0:
                    live_cost += float(c)
                    watchdog.update_cost(live_cost)

        run_out = run_streaming_command(
            cmd=cmd,
            ctx=ctx,
            adapter_name=self.name,
            on_stdout_line=_on_line,
        )
        events, final_message, session_id, cost_usd = parse_codex_stream_lines(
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
                    tool="codex",
                    summary=run_out.stderr_text or "codex binary not found",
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
