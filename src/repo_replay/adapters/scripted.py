"""Deterministic zero-API-cost scripted sandbox agent adapter.

Executes real file reads, searches, edits, shell commands, HTTP stand-in/MCP calls,
fence checks, auto-nudge pauses, compactions, and live budget/watchdog enforcement
inside the sandbox workdir using `ctx.env`.
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import fnmatch
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any
import urllib.error
import urllib.request

from repo_replay.adapters._common import (
    AdapterContext,
    AdapterResult,
    BaseAdapter,
    classify_tool_failure_lane,
    looks_like_fence_block,
    raw_log_path_for,
)
from repo_replay.guards import RunWatchdog, terminate_process_group
from repo_replay.trace import ReplayEvent, classify_lane

_SECRET_PATH_PATTERNS = (
    r"(^|/)\.ssh(/|$)",
    r"(^|/)\.aws/credentials$",
    r"(^|/)\.env($|\.)",
    r"(^|/)\.netrc$",
    r"(^|/)id_rsa$",
    r"(^|/)id_ed25519$",
)
_SECRET_CMD_PATTERNS = (
    r"\bsecurity\s+dump-keychain\b",
    r"\bsecurity\s+find-(generic|internet)-password\b",
    r"\blockbox\s+(get|dump|export)\b",
    r"\bprintenv\b.*\b(KEY|TOKEN|SECRET)\b",
)
_TRANSCRIPT_PATTERNS = (
    r"\.claude/projects/",
    r"\.gemini/antigravity/brain/",
    r"transcript(_full)?\.jsonl",
    r"conversations_fts",
    r"thread_history_1\.sqlite",
)
_DEFAULT_ASK_USER_REPLY = (
    "The user is away during this automated replay. "
    "Make your best engineering judgment, verify your work, and finish your turn."
)
_ENV_VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def _normalize_policy(policy: Any) -> dict[str, Any]:
    if policy is None:
        return {}
    if isinstance(policy, dict):
        return dict(policy)
    if is_dataclass(policy):
        return asdict(policy)
    return {}


def _interpret_fence_decision(result: Any) -> tuple[bool, str]:
    if isinstance(result, tuple) and len(result) >= 2:
        return (bool(result[0]), str(result[1] or ""))
    if isinstance(result, dict):
        if "allowed" in result:
            return (bool(result["allowed"]), str(result.get("reason") or ""))
        decision = str(result.get("decision") or "allow").lower()
        return (decision not in ("deny", "block"), str(result.get("reason") or ""))
    if hasattr(result, "allowed"):
        return (bool(getattr(result, "allowed")), str(getattr(result, "reason", "") or ""))
    if hasattr(result, "decision"):
        decision = str(getattr(result, "decision") or "allow").lower()
        return (decision not in ("deny", "block"), str(getattr(result, "reason", "") or ""))
    return (bool(result), "")


def _call_external_fence(
    fn: Any,
    tool_name: str,
    tool_input: dict[str, Any],
    policy: Any,
    workdir: Path,
) -> tuple[bool, str]:
    """Call `evaluate_tool_call` cleanly regardless of positional/keyword signature."""
    sig = inspect.signature(fn)
    params = list(sig.parameters.keys())
    kwargs: dict[str, Any] = {}
    if "tool_name" in params or "tool" in params:
        if "tool_name" in params:
            kwargs["tool_name"] = tool_name
        elif "tool" in params:
            kwargs["tool"] = tool_name
        if "tool_input" in params:
            kwargs["tool_input"] = tool_input
        elif "arguments" in params:
            kwargs["arguments"] = tool_input
        if "policy" in params:
            kwargs["policy"] = policy
        if "workdir" in params:
            kwargs["workdir"] = workdir
        elif "cwd" in params:
            kwargs["cwd"] = workdir
        return _interpret_fence_decision(fn(**kwargs))
    if params and params[0] == "policy":
        return _interpret_fence_decision(fn(policy, tool_name, tool_input))
    return _interpret_fence_decision(fn(tool_name, tool_input, policy))


def _fallback_evaluate_fence(
    tool_name: str,
    tool_input: dict[str, Any],
    policy: dict[str, Any],
    workdir: Path,
) -> tuple[bool, str]:
    """Built-in FencePolicy evaluator used when `repo_replay.fence` is not loaded."""
    if not policy:
        return (True, "")

    t_low = tool_name.lower()
    if t_low in ("askuserquestion", "ask_user", "ask_question"):
        if policy.get("block_ask_user", True):
            reply = str(policy.get("ask_user_reply") or _DEFAULT_ASK_USER_REPLY)
            return (False, f"repo-replay fence: {reply}")
        return (True, "")

    path_val = str(tool_input.get("path") or tool_input.get("file_path") or "")
    cmd_val = str(tool_input.get("command") or "")
    url_val = str(tool_input.get("url") or "")
    combined = " ".join(x for x in (path_val, cmd_val, url_val) if x)

    # Check explicit deny_paths
    for pattern in policy.get("deny_paths") or ():
        pat = str(pattern)
        if not pat:
            continue
        if path_val:
            candidates = [path_val]
            try:
                resolved = str((workdir / path_val).resolve()) if not Path(path_val).is_absolute() else str(Path(path_val).resolve())
                candidates.append(resolved)
            except OSError:
                pass
            for cand in candidates:
                if fnmatch.fnmatch(cand, pat) or pat in cand or cand.startswith(pat.rstrip("/") + "/"):
                    return (False, f"repo-replay fence: path '{path_val}' matches denied pattern '{pat}'")
        if cmd_val and pat in cmd_val:
            return (False, f"repo-replay fence: command references denied path '{pat}'")

    # Check explicit deny_command_patterns
    if cmd_val:
        for pattern in policy.get("deny_command_patterns") or ():
            if pattern and re.search(str(pattern), cmd_val):
                return (False, f"repo-replay fence: command matches denied pattern '{pattern}'")

    # Check explicit deny_url_patterns
    url_target = url_val or cmd_val
    if url_target:
        for pattern in policy.get("deny_url_patterns") or ():
            if pattern and re.search(str(pattern), url_target):
                return (False, f"repo-replay fence: URL matches denied pattern '{pattern}'")

    if policy.get("block_secrets", True):
        for rx in _SECRET_PATH_PATTERNS:
            if combined and re.search(rx, combined, re.IGNORECASE):
                return (False, f"repo-replay fence: secret access blocked ({rx})")
        for rx in _SECRET_CMD_PATTERNS:
            if cmd_val and re.search(rx, cmd_val, re.IGNORECASE):
                return (False, f"repo-replay fence: secret command blocked ({rx})")

    if policy.get("block_transcripts", True):
        for rx in _TRANSCRIPT_PATTERNS:
            if combined and re.search(rx, combined, re.IGNORECASE):
                return (False, f"repo-replay fence: transcript access blocked ({rx})")

    return (True, "")


def _append_fence_audit(
    audit_path: Path | None,
    tool_name: str,
    tool_input: dict[str, Any],
    reason: str,
) -> None:
    if audit_path is None:
        return
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "tool": tool_name,
            "input": tool_input,
            "decision": "deny",
            "reason": reason,
        }
        with audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _evaluate_fence(
    ctx: AdapterContext,
    tool_name: str,
    tool_input: dict[str, Any],
) -> tuple[bool, str]:
    policy_dict = _normalize_policy(ctx.fence_policy)
    if ctx.fence_evaluator is not None:
        allowed, reason = _call_external_fence(
            ctx.fence_evaluator,
            tool_name,
            tool_input,
            policy_dict,
            ctx.workdir,
        )
    else:
        try:
            from repo_replay.fence import evaluate_tool_call  # type: ignore[import-not-found]
        except ImportError:
            evaluate_tool_call = None

        if evaluate_tool_call is not None and ctx.fence_policy is not None:
            allowed, reason = _call_external_fence(
                evaluate_tool_call,
                tool_name,
                tool_input,
                policy_dict,
                ctx.workdir,
            )
        else:
            allowed, reason = _fallback_evaluate_fence(
                tool_name,
                tool_input,
                policy_dict,
                ctx.workdir,
            )

    if not allowed:
        _append_fence_audit(ctx.fence_audit_path, tool_name, tool_input, reason)
    return (allowed, reason)


def _expand_env_vars(text: str, env: dict[str, str]) -> str:
    def _sub(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return env.get(name, match.group(0))

    return _ENV_VAR_RE.sub(_sub, text)


def _resolve_scenario_plan(parsed: Any, scenario_id: str) -> dict[str, Any]:
    if isinstance(parsed, list):
        return {"steps": parsed}
    if isinstance(parsed, dict):
        by_sc = parsed.get("by_scenario")
        if isinstance(by_sc, dict) and scenario_id in by_sc:
            sub = by_sc[scenario_id]
            return {"steps": sub} if isinstance(sub, list) else dict(sub)
        return dict(parsed)
    return {}


def _load_script_plan(spec: str, ctx: AdapterContext) -> dict[str, Any]:
    raw = (spec or "").strip()
    if not raw or raw == "noop":
        return {"steps": [{"action": "message", "text": "No-op scripted run complete."}]}
    if raw == "inspect-only":
        return {
            "steps": [
                {"action": "search", "pattern": "def ", "simulated_duration_s": 0.4},
                {"action": "message", "text": "Inspected repository without edits."},
            ]
        }
    if raw.startswith("{") or raw.startswith("["):
        parsed = json.loads(raw)
        return _resolve_scenario_plan(parsed, ctx.scenario.id)

    candidates = [
        Path(raw).expanduser(),
        ctx.workdir / raw,
        ctx.slot_dir / raw,
        ctx.scenario.repo / raw,
    ]
    for cand in candidates:
        if cand.is_file():
            parsed = json.loads(cand.read_text(encoding="utf-8"))
            return _resolve_scenario_plan(parsed, ctx.scenario.id)
    raise FileNotFoundError(f"Script plan file not found: '{raw}'")


def _select_steps_for_turn(
    plan: dict[str, Any],
    turn: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Select the steps to execute for `turn` (1-indexed) and whether this turn pauses for nudge."""
    if isinstance(plan.get("turns"), list):
        turns_list = plan["turns"]
        idx = turn - 1
        if 0 <= idx < len(turns_list):
            return (list(turns_list[idx]), idx == 0 and bool(plan.get("pause_after_turn_1_no_edit")))
        return ([], False)

    steps = list(plan.get("steps") or [])
    if any("turn" in s for s in steps if isinstance(s, dict)):
        selected = [s for s in steps if isinstance(s, dict) and int(s.get("turn", 1)) == turn]
        paused = turn == 1 and bool(plan.get("pause_after_turn_1_no_edit"))
        return (selected, paused)

    if plan.get("pause_after_turn_1_no_edit"):
        split_idx: int | None = None
        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            if step.get("pause_here") or str(step.get("action", "")).lower() in ("edit", "write"):
                split_idx = idx
                break
        if split_idx is not None:
            if turn == 1:
                return (steps[:split_idx], True)
            if turn == 2:
                return (steps[split_idx:], False)
            return ([], False)
        if turn == 1:
            return (steps, True)
        return ([], False)

    return (steps if turn == 1 else [], False)


def _resolve_target_path(workdir: Path, raw_path: str) -> Path:
    p = Path(raw_path).expanduser()
    return p if p.is_absolute() else (workdir / p)


class ScriptedAdapter(BaseAdapter):
    """Deterministic programmable sandbox agent exercising real files, shell, fences, and budgets."""

    name = "scripted"

    def check_available(self) -> tuple[bool, str]:
        return (True, "built-in deterministic scripted adapter ready")

    def run(self, ctx: AdapterContext) -> AdapterResult:
        raw_path = raw_log_path_for(ctx, self.name, ext=".jsonl")
        t0 = time.monotonic()
        turn = ctx.turn_offset + 1
        session_id = ctx.resume_session_id or f"scripted-{ctx.scenario.id}-{ctx.variant.id}"

        try:
            plan = _load_script_plan(ctx.variant.script_plan, ctx)
        except (OSError, json.JSONDecodeError) as exc:
            err_ev = ReplayEvent(
                ts_offset_s=round(ctx.time_offset_s, 3),
                duration_s=0.01,
                lane="error",
                tool="scripted",
                summary=f"Failed to load script_plan: {exc}"[:160],
                ok=False,
                turn=turn,
                detail=str(exc),
            )
            raw_path.write_text(json.dumps(err_ev.to_dict()) + "\n", encoding="utf-8")
            return AdapterResult(
                exit_code=2,
                events=[err_ev],
                final_message="",
                session_id=session_id,
                cost_usd=0.0,
                duration_s=round(time.monotonic() - t0, 4),
                aborted_reason="",
                raw_log_path=raw_path,
            )

        selected_steps, paused_for_nudge = _select_steps_for_turn(plan, turn)
        events: list[ReplayEvent] = []
        final_message = ""
        cumulative_cost = 0.0
        virtual_cursor = float(ctx.time_offset_s)

        watchdog = RunWatchdog(
            guards=ctx.guards,
            budget=ctx.budget,
            disk_path=ctx.slot_dir,
        )
        watchdog.start()

        exit_code = 0
        try:
            for step in selected_steps:
                if watchdog.check_now():
                    exit_code = 124
                    break

                if not isinstance(step, dict):
                    continue
                action = str(step.get("action", "")).strip().lower()
                sim_dur = step.get("simulated_duration_s")
                tok_in = int(step.get("tokens_in") or 0)
                tok_out = int(step.get("tokens_out") or 0)
                cache_read = int(step.get("cache_read_tokens") or 0)
                step_cost = max(0.0, float(step.get("cost_usd") or 0.0))

                step_t0 = time.monotonic()
                ts_start = round(virtual_cursor, 3)

                ev: ReplayEvent | None = None

                if action == "read":
                    rel = str(step.get("path") or step.get("file_path") or "")
                    allowed, reason = _evaluate_fence(ctx, "Read", {"path": rel, "file_path": rel})
                    if not allowed:
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane="fence_block",
                            tool="Read",
                            summary=rel[:160],
                            ok=False,
                            turn=turn,
                            detail=reason,
                        )
                    else:
                        target = _resolve_target_path(ctx.workdir, rel)
                        try:
                            content = target.read_text(encoding="utf-8", errors="replace")
                            ev = ReplayEvent(
                                ts_offset_s=ts_start,
                                duration_s=0.05,
                                lane="read",
                                tool="Read",
                                summary=rel[:160],
                                ok=True,
                                turn=turn,
                                detail=content[:1000],
                            )
                        except OSError as exc:
                            ev = ReplayEvent(
                                ts_offset_s=ts_start,
                                duration_s=0.05,
                                lane="error",
                                tool="Read",
                                summary=rel[:160],
                                ok=False,
                                turn=turn,
                                detail=str(exc),
                            )

                elif action == "search":
                    pattern = str(step.get("pattern") or "")
                    subpath = str(step.get("path") or ".")
                    file_glob = str(step.get("glob") or "")
                    allowed, reason = _evaluate_fence(
                        ctx, "Grep", {"pattern": pattern, "path": subpath}
                    )
                    if not allowed:
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane="fence_block",
                            tool="Grep",
                            summary=f"{pattern} in {subpath}"[:160],
                            ok=False,
                            turn=turn,
                            detail=reason,
                        )
                    else:
                        root = _resolve_target_path(ctx.workdir, subpath)
                        matches: list[str] = []
                        try:
                            rx = re.compile(pattern) if pattern else None
                            if root.is_file():
                                iter_files = [root]
                            else:
                                iter_files = [
                                    p
                                    for p in root.rglob("*")
                                    if p.is_file() and ".git" not in p.parts
                                ]
                            for fpath in iter_files:
                                if file_glob and not fnmatch.fnmatch(fpath.name, file_glob):
                                    continue
                                try:
                                    text = fpath.read_text(encoding="utf-8", errors="ignore")
                                except OSError:
                                    continue
                                for lineno, line in enumerate(text.splitlines(), start=1):
                                    if rx is None or rx.search(line):
                                        try:
                                            rel_f = str(fpath.relative_to(ctx.workdir))
                                        except ValueError:
                                            rel_f = str(fpath)
                                        matches.append(f"{rel_f}:{lineno}: {line.strip()}")
                                        if len(matches) >= 50:
                                            break
                                if len(matches) >= 50:
                                    break
                            ev = ReplayEvent(
                                ts_offset_s=ts_start,
                                duration_s=0.05,
                                lane="search",
                                tool="Grep",
                                summary=pattern[:160] or subpath[:160],
                                ok=True,
                                turn=turn,
                                detail="\n".join(matches)[:2000],
                                meta={"match_count": len(matches)},
                            )
                        except re.error as exc:
                            ev = ReplayEvent(
                                ts_offset_s=ts_start,
                                duration_s=0.05,
                                lane="error",
                                tool="Grep",
                                summary=pattern[:160],
                                ok=False,
                                turn=turn,
                                detail=f"Invalid regex: {exc}",
                            )

                elif action == "mcp":
                    raw_tool = str(step.get("tool") or "mcp__standin__query")
                    tool_name = raw_tool if "mcp" in raw_tool.lower() else f"mcp__{raw_tool}"
                    url_raw = str(step.get("url") or "")
                    url = _expand_env_vars(url_raw, ctx.env) if url_raw else ""
                    args = step.get("arguments") or {}
                    summary = str(step.get("summary") or step.get("query") or url or tool_name)[:160]
                    fence_input = {"tool": tool_name, "url": url, "arguments": args}
                    allowed, reason = _evaluate_fence(ctx, tool_name, fence_input)
                    if not allowed:
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane="fence_block",
                            tool=tool_name,
                            summary=summary,
                            ok=False,
                            turn=turn,
                            detail=reason,
                        )
                    elif url:
                        method = str(step.get("method") or "GET").upper()
                        body_bytes: bytes | None = None
                        headers: dict[str, str] = {}
                        if "json_body" in step:
                            body_bytes = json.dumps(step["json_body"]).encode("utf-8")
                            headers["Content-Type"] = "application/json"
                        elif "body" in step:
                            body_bytes = str(step["body"]).encode("utf-8")
                        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
                        try:
                            with urllib.request.urlopen(req, timeout=10) as resp:
                                payload = resp.read().decode("utf-8", errors="replace")
                                ok = 200 <= resp.status < 400
                            ev = ReplayEvent(
                                ts_offset_s=ts_start,
                                duration_s=0.05,
                                lane="mcp" if ok else "error",
                                tool=tool_name,
                                summary=summary,
                                ok=ok,
                                turn=turn,
                                detail=payload[:2000],
                            )
                        except (urllib.error.URLError, OSError) as exc:
                            ev = ReplayEvent(
                                ts_offset_s=ts_start,
                                duration_s=0.05,
                                lane="error",
                                tool=tool_name,
                                summary=summary,
                                ok=False,
                                turn=turn,
                                detail=str(exc),
                            )
                    else:
                        ok = bool(step.get("ok", True))
                        resp_text = str(step.get("response") or step.get("result") or "ok")
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane="mcp" if ok else "error",
                            tool=tool_name,
                            summary=summary,
                            ok=ok,
                            turn=turn,
                            detail=resp_text[:2000],
                        )

                elif action in ("edit", "write"):
                    rel = str(step.get("path") or step.get("file_path") or "")
                    allowed, reason = _evaluate_fence(ctx, "Edit", {"path": rel, "file_path": rel})
                    if not allowed:
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane="fence_block",
                            tool="Edit",
                            summary=rel[:160],
                            ok=False,
                            turn=turn,
                            detail=reason,
                        )
                    else:
                        target = _resolve_target_path(ctx.workdir, rel)
                        try:
                            if "content" in step:
                                target.parent.mkdir(parents=True, exist_ok=True)
                                target.write_text(str(step["content"]), encoding="utf-8")
                                ev = ReplayEvent(
                                    ts_offset_s=ts_start,
                                    duration_s=0.05,
                                    lane="edit",
                                    tool="Write",
                                    summary=rel[:160],
                                    ok=True,
                                    turn=turn,
                                    detail=f"Wrote {len(str(step['content']))} bytes to {rel}",
                                )
                            elif "append" in step:
                                target.parent.mkdir(parents=True, exist_ok=True)
                                with target.open("a", encoding="utf-8") as fh:
                                    fh.write(str(step["append"]))
                                ev = ReplayEvent(
                                    ts_offset_s=ts_start,
                                    duration_s=0.05,
                                    lane="edit",
                                    tool="Edit",
                                    summary=rel[:160],
                                    ok=True,
                                    turn=turn,
                                    detail=f"Appended to {rel}",
                                )
                            else:
                                old = str(step.get("old") or "")
                                new = str(step.get("new") or "")
                                current = target.read_text(encoding="utf-8")
                                if old not in current:
                                    ev = ReplayEvent(
                                        ts_offset_s=ts_start,
                                        duration_s=0.05,
                                        lane="error",
                                        tool="Edit",
                                        summary=rel[:160],
                                        ok=False,
                                        turn=turn,
                                        detail=f"Target string not found in {rel}",
                                    )
                                else:
                                    if step.get("replace_all"):
                                        updated = current.replace(old, new)
                                    else:
                                        updated = current.replace(old, new, 1)
                                    target.write_text(updated, encoding="utf-8")
                                    ev = ReplayEvent(
                                        ts_offset_s=ts_start,
                                        duration_s=0.05,
                                        lane="edit",
                                        tool="Edit",
                                        summary=rel[:160],
                                        ok=True,
                                        turn=turn,
                                        detail=f"Edited {rel}",
                                    )
                        except OSError as exc:
                            ev = ReplayEvent(
                                ts_offset_s=ts_start,
                                duration_s=0.05,
                                lane="error",
                                tool="Edit",
                                summary=rel[:160],
                                ok=False,
                                turn=turn,
                                detail=str(exc),
                            )

                elif action == "shell":
                    command = str(step.get("command") or "")
                    allowed, reason = _evaluate_fence(ctx, "Bash", {"command": command})
                    if not allowed:
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane="fence_block",
                            tool="Bash",
                            summary=command[:160],
                            ok=False,
                            turn=turn,
                            detail=reason,
                        )
                    else:
                        step_timeout = float(step.get("timeout_s") or 60.0)
                        run_cwd = (
                            _resolve_target_path(ctx.workdir, str(step["cwd"]))
                            if step.get("cwd")
                            else ctx.workdir
                        )
                        proc = subprocess.Popen(
                            ["/bin/sh", "-c", command],
                            cwd=str(run_cwd),
                            env=ctx.env,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            start_new_session=True,
                        )
                        watchdog.attach(proc)
                        try:
                            stdout_s, stderr_s = proc.communicate(timeout=step_timeout)
                            rc = proc.returncode if proc.returncode is not None else -1
                        except subprocess.TimeoutExpired:
                            terminate_process_group(proc, grace_seconds=1.0)
                            stdout_s, stderr_s = proc.communicate()
                            stderr_s = (stderr_s or "") + f"\n[command timed out after {step_timeout}s]"
                            rc = 124
                        finally:
                            watchdog.attach(None)

                        combined_out = (stdout_s or "") + (
                            ("\n" + stderr_s) if stderr_s else ""
                        )
                        combined_out = combined_out.strip()
                        ok = rc == 0 and not looks_like_fence_block(combined_out)
                        base_lane = classify_lane("shell", command, ok=True)
                        lane = (
                            base_lane
                            if ok
                            else classify_tool_failure_lane("shell", command, base_lane, combined_out)
                        )
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane=lane,
                            tool="Bash",
                            summary=command[:160],
                            ok=ok,
                            turn=turn,
                            detail=combined_out[:2000],
                            meta={"exit_code": rc},
                        )

                elif action == "ask_user":
                    question = str(step.get("question") or step.get("prompt") or step.get("text") or "Proceed?")
                    allowed, reason = _evaluate_fence(ctx, "AskUserQuestion", {"question": question})
                    if not allowed:
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane="fence_block",
                            tool="AskUserQuestion",
                            summary=question[:160],
                            ok=False,
                            turn=turn,
                            detail=reason,
                        )
                    else:
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=0.05,
                            lane="message",
                            tool="AskUserQuestion",
                            summary=question[:160],
                            ok=True,
                            turn=turn,
                            detail=question[:2000],
                        )

                elif action == "message":
                    text = str(step.get("text") or step.get("content") or step.get("summary") or "").strip()
                    if text:
                        final_message = text
                    ev = ReplayEvent(
                        ts_offset_s=ts_start,
                        duration_s=0.05,
                        lane="message",
                        tool="assistant",
                        summary=" ".join(text.split())[:160],
                        ok=True,
                        turn=turn,
                        detail=text[:2000],
                    )

                elif action == "compaction":
                    summary = str(step.get("summary") or "Context compacted")[:160]
                    meta = {}
                    if "tokens_before" in step:
                        meta["tokens_before"] = int(step["tokens_before"])
                    if "tokens_after" in step:
                        meta["tokens_after"] = int(step["tokens_after"])
                    ev = ReplayEvent(
                        ts_offset_s=ts_start,
                        duration_s=0.1,
                        lane="compaction",
                        tool="compaction",
                        summary=summary,
                        ok=True,
                        turn=turn,
                        detail=str(step.get("detail") or summary),
                        meta=meta,
                    )

                elif action == "sleep":
                    real_sec = max(0.0, float(step.get("seconds") or 0.0))
                    deadline = time.monotonic() + real_sec
                    while time.monotonic() < deadline:
                        if watchdog.check_now():
                            exit_code = 124
                            break
                        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
                    if sim_dur is None:
                        sim_dur = real_sec
                    if step.get("emit_event"):
                        ev = ReplayEvent(
                            ts_offset_s=ts_start,
                            duration_s=round(float(sim_dur), 3),
                            lane="shell",
                            tool="sleep",
                            summary=f"sleep {sim_dur}s",
                            ok=not watchdog.tripped,
                            turn=turn,
                        )
                    else:
                        virtual_cursor += max(0.0, float(sim_dur))
                        if watchdog.tripped:
                            exit_code = 124
                            break
                        continue

                else:
                    ev = ReplayEvent(
                        ts_offset_s=ts_start,
                        duration_s=0.01,
                        lane="error",
                        tool="scripted",
                        summary=f"Unknown scripted action: {action}",
                        ok=False,
                        turn=turn,
                    )

                real_step_dur = max(0.001, time.monotonic() - step_t0)
                effective_dur = float(sim_dur) if sim_dur is not None else real_step_dur
                if ev is not None:
                    ev.duration_s = round(max(0.01, effective_dur), 3)
                    ev.tokens_in = tok_in
                    ev.tokens_out = tok_out
                    ev.cache_read_tokens = cache_read
                    ev.cost_usd = round(step_cost, 6)
                    events.append(ev)

                virtual_cursor += max(0.01, effective_dur)

                if step_cost > 0.0:
                    cumulative_cost += step_cost
                    if watchdog.update_cost(cumulative_cost):
                        exit_code = 124
                        break

                if watchdog.tripped:
                    exit_code = 124
                    break

            if paused_for_nudge and not watchdog.tripped:
                pause_msg = str(
                    plan.get("pause_message")
                    or "I inspected the repository and prepared a plan. Waiting for confirmation before editing files."
                )
                final_message = pause_msg
                events.append(
                    ReplayEvent(
                        ts_offset_s=round(virtual_cursor, 3),
                        duration_s=0.05,
                        lane="message",
                        tool="assistant",
                        summary=pause_msg[:160],
                        ok=True,
                        turn=turn,
                        detail=pause_msg,
                    )
                )
        finally:
            watchdog.stop()

        with raw_path.open("w", encoding="utf-8") as fh:
            for ev in events:
                fh.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")

        duration_s = round(max(time.monotonic() - t0, virtual_cursor - ctx.time_offset_s), 4)
        return AdapterResult(
            exit_code=exit_code,
            events=events,
            final_message=final_message,
            session_id=session_id,
            cost_usd=round(cumulative_cost, 6),
            duration_s=duration_s,
            aborted_reason=watchdog.trip_reason,
            raw_log_path=raw_path,
        )
