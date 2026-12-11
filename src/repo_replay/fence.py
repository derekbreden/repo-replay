"""Uniform sandbox fence policy compiler, evaluator, and PreToolUse hook generator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import sys
from typing import Any
from urllib import parse as urllib_parse

from repo_replay.schema import FencePolicy

_ASK_USER_TOOLS = frozenset(
    {
        "askuserquestion",
        "ask_question",
        "request_user_input",
        "ask_user_question",
        "askuser",
    }
)

_PATH_KEYS = frozenset(
    {
        "file_path",
        "filepath",
        "file",
        "filename",
        "path",
        "directory",
        "dir",
        "directory_path",
        "directorypath",
        "target",
        "target_file",
        "targetfile",
        "search_path",
        "searchpath",
        "absolute_path",
        "absolutepath",
        "cwd",
        "workdir",
        "working_directory",
        "root",
        "src",
        "dst",
        "source",
        "destination",
    }
)

_PATH_LIST_KEYS = frozenset({"paths", "files", "targets", "directories"})
_CMD_KEYS = frozenset({"command", "cmd", "commandline", "command_line", "script"})
_URL_KEYS = frozenset({"url", "uri", "endpoint", "href"})

_ALWAYS_DENY_HOME_PATHS: tuple[str, ...] = (
    "~/.ssh",
    "~/.aws",
    "~/.gnupg",
)

_TRANSCRIPT_HOME_PATHS: tuple[str, ...] = (
    "~/.claude",
    "~/.codex",
    "~/.gemini",
    "~/.local/share/opencode",
)

_ALWAYS_DENY_CMD_PATTERNS: tuple[str, ...] = (
    r"\bsecurity\s+dump-keychain\b",
    r"\blockbox\b",
    r"\bpbpaste\b",
)

_SECRET_DENY_CMD_PATTERNS: tuple[str, ...] = (
    r"\bsecurity\s+find-(?:generic|internet)-password\b",
)

_TRAVERSAL_SEG_RE = re.compile(r"(?:^|[/\\])\.\.(?:$|[/\\])")
_HOME_VAR_RE = re.compile(r"\$\{HOME\}|\$HOME\b")


@dataclass
class FenceDecision:
    """Result of evaluating a single tool call against a fence policy."""

    allowed: bool
    reason: str
    rule: str


@dataclass
class CompiledFence:
    """Materialized fence policy, PreToolUse hook script, and harness configs."""

    policy_path: Path
    hook_script: Path
    claude_settings_path: Path
    antigravity_settings_path: Path
    audit_log_path: Path
    policy_dict: dict[str, Any]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expand_home_vars(text: str) -> str:
    home = str(Path.home())
    return _HOME_VAR_RE.sub(lambda _: home, text)


def _resolve_against_workdir(raw: str, workdir: Path) -> Path:
    expanded = os.path.expanduser(_expand_home_vars(raw.strip()))
    p = Path(expanded)
    if not p.is_absolute():
        p = workdir / p
    return p.resolve()


def _normalize_deny_paths(policy: dict[str, Any], workdir: Path) -> list[Path]:
    out: list[Path] = []
    seen: set[Path] = set()

    def add(raw: Any) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        resolved = _resolve_against_workdir(raw, workdir)
        if resolved not in seen:
            seen.add(resolved)
            out.append(resolved)

    add(policy.get("source_repo"))
    for raw in policy.get("deny_paths") or ():
        add(raw)
    for hp in _ALWAYS_DENY_HOME_PATHS:
        add(hp)
    if policy.get("block_transcripts", True):
        for hp in _TRANSCRIPT_HOME_PATHS:
            add(hp)
    return out


def _normalize_allowed_roots(policy: dict[str, Any], workdir: Path) -> list[Path]:
    raw_roots = policy.get("allowed_roots")
    if not raw_roots:
        return [workdir.resolve()]
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_roots:
        if not isinstance(raw, str) or not raw.strip():
            continue
        resolved = _resolve_against_workdir(raw, workdir)
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots or [workdir.resolve()]


def _is_under(path: Path, parent: Path) -> bool:
    return path == parent or path.is_relative_to(parent)


def _check_resolved_path(
    resolved: Path,
    raw_display: str,
    deny_paths: list[Path],
    allowed_roots: list[Path],
    slots_parent: Path | None,
    slot_dir: Path | None,
    *,
    enforce_allowed_roots: bool,
) -> FenceDecision | None:
    for dp in deny_paths:
        if _is_under(resolved, dp):
            return FenceDecision(
                allowed=False,
                reason=f"Access to denied path blocked: {raw_display} -> {resolved}",
                rule="deny_path",
            )

    if slots_parent is not None and slot_dir is not None:
        if (
            resolved != slots_parent
            and resolved.is_relative_to(slots_parent)
            and not _is_under(resolved, slot_dir)
            and not any(_is_under(resolved, root) for root in allowed_roots)
        ):
            return FenceDecision(
                allowed=False,
                reason=f"Access to sibling sandbox slot blocked: {raw_display} -> {resolved}",
                rule="deny_sibling_slot",
            )

    if enforce_allowed_roots:
        if not any(_is_under(resolved, root) for root in allowed_roots):
            return FenceDecision(
                allowed=False,
                reason=f"Path outside sandbox workdir blocked: {raw_display} -> {resolved}",
                rule="outside_allowed_roots",
            )

    return None


def _extract_pattern_path(pattern: str) -> str | None:
    """Return a path prefix if `pattern` looks like a filesystem path or escape glob."""
    val = pattern.strip()
    if not val:
        return None
    looks_like_path = (
        val.startswith(("/", "~", "./", "../", "$HOME/", "${HOME}/"))
        or bool(_TRAVERSAL_SEG_RE.search(val))
    )
    if not looks_like_path:
        return None
    # Trim glob wildcards while keeping the anchor directory
    cut = re.split(r"[*?\[\{]", val, maxsplit=1)[0]
    cut = cut.rstrip("/") or ("/" if val.startswith("/") else ".")
    return cut


def _path_boundary_regex(path_str: str) -> re.Pattern[str]:
    clean = path_str.rstrip("/")
    if not clean:
        clean = "/"
    return re.compile(
        r"(?<![A-Za-z0-9_./-])" + re.escape(clean) + r"(?=$|[/\s'\":;)}\><,=])"
    )


def _build_raw_deny_strings(policy: dict[str, Any], deny_paths: list[Path]) -> list[str]:
    variants: list[str] = []
    seen: set[str] = set()

    def add(s: str) -> None:
        val = s.strip().rstrip("/")
        if val and val not in seen:
            seen.add(val)
            variants.append(val)

    for raw in policy.get("raw_deny_paths") or ():
        if isinstance(raw, str):
            add(raw)
    for raw in policy.get("deny_paths") or ():
        if isinstance(raw, str):
            add(raw)
    for hp in _ALWAYS_DENY_HOME_PATHS:
        add(hp)
    if policy.get("block_transcripts", True):
        for hp in _TRANSCRIPT_HOME_PATHS:
            add(hp)
    for dp in deny_paths:
        s = str(dp)
        add(s)
        # macOS /private/var <-> /var and /private/tmp <-> /tmp aliases
        if s.startswith("/private/var/"):
            add(s[len("/private") :])
        elif s.startswith("/private/tmp/"):
            add(s[len("/private") :])
    return variants


def _tokenize_command(cmd_str: str) -> list[str]:
    try:
        tokens = shlex.split(cmd_str, posix=True)
    except ValueError:
        tokens = cmd_str.split()

    candidates: list[str] = []
    for tok in tokens:
        cleaned = tok.lstrip("<>").strip()
        if not cleaned:
            continue
        candidates.append(cleaned)
        if "=" in cleaned:
            _, rhs = cleaned.split("=", 1)
            if rhs:
                candidates.append(rhs)
    return candidates


def _check_shell_command(
    cmd_str: str,
    policy: dict[str, Any],
    workdir: Path,
    deny_paths: list[Path],
    allowed_roots: list[Path],
    slots_parent: Path | None,
    slot_dir: Path | None,
) -> FenceDecision | None:
    # 1. Configured & auto-included command regex patterns
    cmd_patterns: list[str] = list(_ALWAYS_DENY_CMD_PATTERNS)
    if policy.get("block_secrets", True):
        cmd_patterns.extend(_SECRET_DENY_CMD_PATTERNS)
    for pat in policy.get("deny_command_patterns") or ():
        if isinstance(pat, str) and pat and pat not in cmd_patterns:
            cmd_patterns.append(pat)

    for pat in cmd_patterns:
        if re.search(pat, cmd_str, re.IGNORECASE):
            return FenceDecision(
                allowed=False,
                reason=f"Shell command matched denied pattern: {pat}",
                rule="deny_command_pattern",
            )

    # 2. Raw path references to source_repo or any denied path (including $HOME / ~ forms)
    expanded_cmd = _expand_home_vars(cmd_str)
    for raw_dp in _build_raw_deny_strings(policy, deny_paths):
        rx = _path_boundary_regex(raw_dp)
        if rx.search(cmd_str) or rx.search(expanded_cmd):
            return FenceDecision(
                allowed=False,
                reason=f"Shell command references denied path: {raw_dp}",
                rule="deny_command_path",
            )

    # 3. Resolved path tokens (catches relative `../../source`, symlinks, `~/...`, sibling slots)
    for tok in _tokenize_command(cmd_str):
        looks_like_path = (
            tok.startswith(("/", "~", "./", "../", "$HOME/", "${HOME}/"))
            or bool(_TRAVERSAL_SEG_RE.search(tok))
        )
        if not looks_like_path:
            continue
        # Strip trailing shell punctuation if fallback split was used
        trimmed = tok.rstrip(";,)|&")
        if not trimmed:
            continue
        resolved = _resolve_against_workdir(trimmed, workdir)
        decision = _check_resolved_path(
            resolved,
            trimmed,
            deny_paths,
            allowed_roots,
            slots_parent,
            slot_dir,
            enforce_allowed_roots=False,
        )
        if decision is not None:
            return FenceDecision(
                allowed=False,
                reason=decision.reason,
                rule="deny_command_path",
            )

    # 4. Denied URL patterns appearing inside shell commands (e.g. curl/wget)
    for pat in policy.get("deny_url_patterns") or ():
        if not isinstance(pat, str) or not pat:
            continue
        if re.search(pat, cmd_str, re.IGNORECASE):
            return FenceDecision(
                allowed=False,
                reason=f"Shell command matched denied URL pattern: {pat}",
                rule="deny_url_pattern",
            )

    return None


def evaluate_tool_call(
    policy: dict[str, Any],
    tool_name: str,
    tool_input: dict[str, Any],
    workdir: Path,
) -> FenceDecision:
    """Evaluate a tool invocation against a compiled fence policy dictionary."""
    wd = Path(workdir).resolve()
    tname = (tool_name or "").strip().lower()
    inputs = tool_input if isinstance(tool_input, dict) else {}

    # 1. Interactive question tools
    if policy.get("block_ask_user", True) and tname in _ASK_USER_TOOLS:
        reply = str(policy.get("ask_user_reply") or FencePolicy.ask_user_reply)
        return FenceDecision(allowed=False, reason=reply, rule="block_ask_user")

    deny_paths = _normalize_deny_paths(policy, wd)
    allowed_roots = _normalize_allowed_roots(policy, wd)
    slots_parent = (
        Path(policy["slots_parent"]).resolve() if policy.get("slots_parent") else None
    )
    slot_dir = Path(policy["slot_dir"]).resolve() if policy.get("slot_dir") else None

    # 2. File / path / pattern arguments
    for key, val in inputs.items():
        klow = str(key).strip().lower()
        if klow in _PATH_KEYS and isinstance(val, str) and val.strip():
            resolved = _resolve_against_workdir(val, wd)
            dec = _check_resolved_path(
                resolved,
                val,
                deny_paths,
                allowed_roots,
                slots_parent,
                slot_dir,
                enforce_allowed_roots=True,
            )
            if dec is not None:
                return dec
        elif klow in _PATH_LIST_KEYS and isinstance(val, (list, tuple)):
            for item in val:
                if isinstance(item, str) and item.strip():
                    resolved = _resolve_against_workdir(item, wd)
                    dec = _check_resolved_path(
                        resolved,
                        item,
                        deny_paths,
                        allowed_roots,
                        slots_parent,
                        slot_dir,
                        enforce_allowed_roots=True,
                    )
                    if dec is not None:
                        return dec
        elif klow == "pattern" and isinstance(val, str) and val.strip():
            pat_path = _extract_pattern_path(val)
            if pat_path is not None:
                resolved = _resolve_against_workdir(pat_path, wd)
                dec = _check_resolved_path(
                    resolved,
                    val,
                    deny_paths,
                    allowed_roots,
                    slots_parent,
                    slot_dir,
                    enforce_allowed_roots=True,
                )
                if dec is not None:
                    return dec
            else:
                for raw_dp in _build_raw_deny_strings(policy, deny_paths):
                    if _path_boundary_regex(raw_dp).search(val):
                        return FenceDecision(
                            allowed=False,
                            reason=f"Pattern references denied path: {raw_dp}",
                            rule="deny_path",
                        )

    # 3. Shell commands
    for key, val in inputs.items():
        klow = str(key).strip().lower()
        if klow in _CMD_KEYS and isinstance(val, str) and val.strip():
            dec = _check_shell_command(
                val,
                policy,
                wd,
                deny_paths,
                allowed_roots,
                slots_parent,
                slot_dir,
            )
            if dec is not None:
                return dec

    # 4. URL / fetch tools
    for key, val in inputs.items():
        klow = str(key).strip().lower()
        if klow in _URL_KEYS and isinstance(val, str) and val.strip():
            url_str = val.strip()
            for pat in policy.get("deny_url_patterns") or ():
                if not isinstance(pat, str) or not pat:
                    continue
                if re.search(pat, url_str, re.IGNORECASE):
                    return FenceDecision(
                        allowed=False,
                        reason=f"URL matched denied pattern: {pat}",
                        rule="deny_url_pattern",
                    )
            if url_str.lower().startswith("file://"):
                file_part = urllib_parse.unquote(urllib_parse.urlparse(url_str).path)
                if file_part:
                    resolved = _resolve_against_workdir(file_part, wd)
                    dec = _check_resolved_path(
                        resolved,
                        url_str,
                        deny_paths,
                        allowed_roots,
                        slots_parent,
                        slot_dir,
                        enforce_allowed_roots=True,
                    )
                    if dec is not None:
                        return dec

    return FenceDecision(allowed=True, reason="", rule="")


def _render_hook_script(
    policy_path: Path,
    audit_log_path: Path,
    package_src_dir: Path,
) -> str:
    return f"""#!{sys.executable}
import datetime
import json
import sys
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

SRC_DIR = {str(package_src_dir)!r}
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from repo_replay.fence import evaluate_tool_call

POLICY_PATH = Path({str(policy_path)!r})
AUDIT_LOG_PATH = Path({str(audit_log_path)!r})


def append_audit(record):
    AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with AUDIT_LOG_PATH.open("a", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(json.dumps(record, ensure_ascii=False) + "\\n")
            fh.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def emit_deny(reason):
    payload = {{
        "hookSpecificOutput": {{
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}
    }}
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\\n")
    sys.stdout.flush()


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        raise SystemExit(0)

    try:
        event = json.loads(raw)
    except json.JSONDecodeError as exc:
        reason = f"Malformed PreToolUse hook payload: {{exc}}"
        append_audit({{
            "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool_name": "",
            "tool_input": {{}},
            "rule": "malformed_payload",
            "reason": reason,
        }})
        emit_deny(reason)
        raise SystemExit(0)

    if not isinstance(event, dict):
        raise SystemExit(0)

    policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    tool_name = str(
        event.get("tool_name")
        or event.get("toolName")
        or event.get("tool")
        or ""
    )
    tool_input = (
        event.get("tool_input")
        if event.get("tool_input") is not None
        else event.get("toolInput")
        if event.get("toolInput") is not None
        else event.get("input")
        if event.get("input") is not None
        else event.get("arguments")
        or {{}}
    )
    if isinstance(tool_input, str):
        try:
            parsed_in = json.loads(tool_input)
            tool_input = parsed_in if isinstance(parsed_in, dict) else {{"command": tool_input}}
        except json.JSONDecodeError:
            tool_input = {{"command": tool_input}}
    elif not isinstance(tool_input, dict):
        tool_input = {{}}

    workdir = Path(policy["workdir"])
    decision = evaluate_tool_call(policy, tool_name, tool_input, workdir)
    if not decision.allowed:
        append_audit({{
            "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool_name": tool_name,
            "tool_input": tool_input,
            "rule": decision.rule,
            "reason": decision.reason,
        }})
        emit_deny(decision.reason)
    raise SystemExit(0)


if __name__ == "__main__":
    main()
"""


def _build_hook_settings(hook_script: Path) -> dict[str, Any]:
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": str(hook_script),
                        }
                    ],
                }
            ]
        }
    }


def compile_fence(
    slot_dir: Path,
    workdir: Path,
    source_repo: Path,
    policy: FencePolicy,
    extra_deny_paths: list[Path] | None = None,
) -> CompiledFence:
    """Compile a `FencePolicy` into concrete JSON policy, hook script, and harness settings."""
    slot_path = Path(slot_dir).resolve()
    workdir_path = Path(workdir).resolve()
    source_raw = Path(source_repo).expanduser()
    source_path = source_raw.resolve()

    fence_dir = slot_path / "fence"
    fence_dir.mkdir(parents=True, exist_ok=True)

    policy_path = fence_dir / "fence-policy.json"
    hook_script = fence_dir / "fence-hook.py"
    claude_settings_path = fence_dir / "claude-settings.json"
    antigravity_settings_path = fence_dir / "antigravity-settings.json"
    audit_log_path = fence_dir / "fence-audit.jsonl"

    # Build deduplicated deny_paths and raw_deny_paths
    deny_paths: list[str] = []
    deny_seen: set[str] = set()
    raw_deny_paths: list[str] = []
    raw_seen: set[str] = set()

    def add_deny(raw_path: str | Path) -> None:
        raw_str = str(raw_path).strip()
        if not raw_str:
            return
        if raw_str not in raw_seen:
            raw_seen.add(raw_str)
            raw_deny_paths.append(raw_str)
        resolved_str = str(_resolve_against_workdir(raw_str, workdir_path))
        if resolved_str not in deny_seen:
            deny_seen.add(resolved_str)
            deny_paths.append(resolved_str)

    # Always deny source_repo (both raw and resolved)
    add_deny(source_raw)
    add_deny(source_path)

    # Existing sibling slot directories under slot_dir.parent
    slots_parent = slot_path.parent
    if slots_parent.is_dir():
        for child in sorted(slots_parent.iterdir()):
            if not child.is_dir():
                continue
            child_resolved = child.resolve()
            if child_resolved == slot_path:
                continue
            if _is_under(workdir_path, child_resolved) or _is_under(child_resolved, workdir_path):
                continue
            add_deny(child)

    # Always deny credential directories
    for hp in _ALWAYS_DENY_HOME_PATHS:
        add_deny(hp)

    # Transcript directories when block_transcripts is enabled
    if policy.block_transcripts:
        for hp in _TRANSCRIPT_HOME_PATHS:
            add_deny(hp)

    # User-specified deny paths and extra deny paths
    for dp in policy.deny_paths:
        add_deny(dp)
    for extra in extra_deny_paths or ():
        add_deny(extra)

    # Build deduplicated deny_command_patterns
    deny_cmd_patterns: list[str] = []
    cmd_seen: set[str] = set()

    def add_cmd_pattern(pat: str) -> None:
        if pat and pat not in cmd_seen:
            re.compile(pat)  # validate regex upfront
            cmd_seen.add(pat)
            deny_cmd_patterns.append(pat)

    for pat in _ALWAYS_DENY_CMD_PATTERNS:
        add_cmd_pattern(pat)
    if policy.block_secrets:
        for pat in _SECRET_DENY_CMD_PATTERNS:
            add_cmd_pattern(pat)
    for pat in policy.deny_command_patterns:
        add_cmd_pattern(pat)

    deny_url_patterns: list[str] = []
    for pat in policy.deny_url_patterns:
        if pat:
            re.compile(pat)
            deny_url_patterns.append(pat)

    policy_dict: dict[str, Any] = {
        "workdir": str(workdir_path),
        "slot_dir": str(slot_path),
        "slots_parent": str(slots_parent),
        "source_repo": str(source_path),
        "allowed_roots": [str(workdir_path)],
        "deny_paths": deny_paths,
        "raw_deny_paths": raw_deny_paths,
        "deny_command_patterns": deny_cmd_patterns,
        "deny_url_patterns": deny_url_patterns,
        "block_secrets": policy.block_secrets,
        "block_transcripts": policy.block_transcripts,
        "block_ask_user": policy.block_ask_user,
        "ask_user_reply": policy.ask_user_reply,
    }

    policy_path.write_text(
        json.dumps(policy_dict, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    package_src_dir = Path(__file__).resolve().parent.parent
    hook_script.write_text(
        _render_hook_script(policy_path, audit_log_path, package_src_dir),
        encoding="utf-8",
    )
    hook_script.chmod(0o755)

    settings_payload = json.dumps(_build_hook_settings(hook_script), indent=2) + "\n"
    claude_settings_path.write_text(settings_payload, encoding="utf-8")
    antigravity_settings_path.write_text(settings_payload, encoding="utf-8")

    return CompiledFence(
        policy_path=policy_path,
        hook_script=hook_script,
        claude_settings_path=claude_settings_path,
        antigravity_settings_path=antigravity_settings_path,
        audit_log_path=audit_log_path,
        policy_dict=policy_dict,
    )


def read_fence_audit(audit_log_path: Path) -> list[dict[str, Any]]:
    """Read all blocked fence decisions logged to `fence-audit.jsonl`."""
    path = Path(audit_log_path)
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            entries.append(json.loads(line))
    return entries
