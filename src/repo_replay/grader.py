"""Objective post-run grader: checks, baseline failure diffing, git delivery, behavior assertions, and artifacts."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import fnmatch
import mimetypes
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import time
from typing import Any

from repo_replay.guards import terminate_process_group
from repo_replay.schema import BehaviorAssertion, CheckSpec, ScenarioSpec
from repo_replay.trace import ReplayEvent, summarize_trace

_MAX_OUTPUT_CHARS = 65536
_MAX_DIFF_CHARS = 65536
_MAX_PREVIEW_CHARS = 4096

# Test failure extractors across Python unittest, pytest, cargo, go, jest/vitest/node/TAP
_UNITTEST_HEADER_RE = re.compile(r"^(?:FAIL|ERROR):\s+(\S+)\s+\(([^)]+)\)\s*$")
_UNITTEST_BARE_RE = re.compile(r"^(?:FAIL|ERROR):\s+([A-Za-z_][A-Za-z0-9_.:/-]*)\s*$")
_UNITTEST_VERBOSE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s+\(([^)]+)\)\s+\.\.\.\s+(?:FAIL|ERROR)\s*$")
_PYTEST_SUMMARY_RE = re.compile(r"^(?:FAILED|ERROR)\s+([^\s]+::[^\s]+?)(?:\s+-\s+.*)?$")
_PYTEST_VERBOSE_RE = re.compile(r"^([^\s]+::[^\s]+)\s+(?:FAILED|ERROR)(?:\s+\[.*\])?\s*$")
_PYTEST_COLLECT_RE = re.compile(r"^ERROR\s+collecting\s+(\S+)\s*$")
_CARGO_FAIL_RE = re.compile(r"^test\s+([A-Za-z0-9_:.-]+)\s+\.\.\.\s+FAILED\s*$")
_GO_FAIL_RE = re.compile(r"^\s*---\s+FAIL:\s+([^\s]+)\s+\(")
_TAP_FAIL_RE = re.compile(r"^not ok\s+\d+\s+-\s+(.+?)(?:\s+#.*)?$")
_NODE_SYMBOL_FAIL_RE = re.compile(r"^\s*[✕×✖✗]\s+(.+?)(?:\s+\(\d+(?:\.\d+)?\s*m?s\))?\s*$")
_JEST_FILE_FAIL_RE = re.compile(r"^\s*FAIL\s+(\S+\.(?:test|spec)\.[jt]sx?)\s*$")


@dataclass
class CheckResult:
    """Outcome of a single objective check command."""

    name: str
    command: str
    required: bool
    passed: bool
    exit_code: int
    duration_s: float
    stdout: str
    stderr: str
    baseline_failures: list[str] = field(default_factory=list)
    run_failures: list[str] = field(default_factory=list)
    new_failures: list[str] = field(default_factory=list)
    fixed_failures: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GradeResult:
    """Complete objective grading record for a replay run."""

    passed: bool
    status: str  # "pass" | "fail" | "partial" | "aborted" | "contaminated"
    checks: list[CheckResult]
    behavior_results: list[dict[str, Any]]
    commits_made: list[dict[str, str]]
    commits_pushed: list[dict[str, str]]
    changed_files: list[str]
    diff_stat: dict[str, int]
    diff_text: str
    forbidden_edits: list[str]
    captured_artifacts: list[dict[str, str]]
    failure_reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


def _normalize_unittest_id(name: str, paren: str) -> str:
    cls_part = paren.strip()
    if cls_part.endswith(f".{name}") or cls_part == name:
        return cls_part
    return f"{cls_part}.{name}"


def extract_test_failures(output: str) -> list[str]:
    """Extract deduplicated failing test identifiers from common test runner outputs."""
    found: list[str] = []
    seen: set[str] = set()
    jest_files: list[str] = []

    def _add(ident: str) -> None:
        cleaned = ident.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)

    for raw_line in (output or "").splitlines():
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped:
            continue

        m = _UNITTEST_HEADER_RE.match(stripped)
        if m:
            _add(_normalize_unittest_id(m.group(1), m.group(2)))
            continue

        m = _UNITTEST_VERBOSE_RE.match(stripped)
        if m:
            _add(_normalize_unittest_id(m.group(1), m.group(2)))
            continue

        m = _PYTEST_SUMMARY_RE.match(stripped)
        if m:
            _add(m.group(1))
            continue

        m = _PYTEST_VERBOSE_RE.match(stripped)
        if m:
            _add(m.group(1))
            continue

        m = _PYTEST_COLLECT_RE.match(stripped)
        if m:
            _add(f"collecting:{m.group(1)}")
            continue

        m = _CARGO_FAIL_RE.match(stripped)
        if m:
            _add(m.group(1))
            continue

        m = _GO_FAIL_RE.match(line)
        if m:
            _add(m.group(1))
            continue

        m = _TAP_FAIL_RE.match(stripped)
        if m:
            _add(m.group(1))
            continue

        m = _NODE_SYMBOL_FAIL_RE.match(line)
        if m:
            _add(m.group(1))
            continue

        m = _JEST_FILE_FAIL_RE.match(line)
        if m:
            jest_files.append(m.group(1))
            continue

        m = _UNITTEST_BARE_RE.match(stripped)
        if m:
            _add(m.group(1))
            continue

    if not found and jest_files:
        for jf in jest_files:
            _add(jf)

    return found


def _truncate_tail(text: str, max_chars: int = _MAX_OUTPUT_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return f"... [truncated {len(text) - max_chars} leading chars] ...\n" + text[-max_chars:]


def _truncate_head(text: str, max_chars: int = _MAX_DIFF_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n... [truncated {len(text) - max_chars} trailing chars] ..."


def _run_shell_check(
    command: str,
    workdir: Path,
    env: dict[str, str],
    timeout_s: int,
) -> tuple[int, str, str, float]:
    t0 = time.monotonic()
    proc = subprocess.Popen(
        ["/bin/sh", "-c", command],
        cwd=str(workdir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=max(1, int(timeout_s)))
        rc = proc.returncode if proc.returncode is not None else -1
    except subprocess.TimeoutExpired:
        terminate_process_group(proc, grace_seconds=1.5)
        stdout, stderr = proc.communicate()
        stderr = (stderr or "") + f"\n[check timed out after {timeout_s}s]"
        rc = 124
    return (rc, stdout or "", stderr or "", round(time.monotonic() - t0, 4))


def run_baseline_checks(
    workdir: Path,
    checks: tuple[CheckSpec, ...],
    env: dict[str, str],
) -> dict[str, list[str]]:
    """Run all `compare_to_baseline=True` checks on clean `base_commit` and return failing test IDs."""
    baseline_env = dict(env)
    baseline_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    results: dict[str, list[str]] = {}
    for check in checks:
        if not check.compare_to_baseline:
            continue
        _rc, stdout, stderr, _dur = _run_shell_check(
            command=check.command,
            workdir=workdir,
            env=baseline_env,
            timeout_s=check.timeout_s,
        )
        results[check.name] = extract_test_failures(stdout + "\n" + stderr)
    return results


def _run_git(args: list[str], cwd: Path | None = None) -> tuple[int, str]:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        return (res.returncode, res.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return (1, "")


def _parse_commit_log(output: str) -> list[dict[str, str]]:
    commits: list[dict[str, str]] = []
    for line in (output or "").splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f")
        if len(parts) >= 4:
            commits.append(
                {
                    "sha": parts[0],
                    "short_sha": parts[1],
                    "subject": parts[2],
                    "author": parts[3],
                }
            )
    return commits


def _inspect_git_state(
    workdir: Path,
    origin_bare: Path | None,
    base_sha: str,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[str], dict[str, int], str]:
    rc_rev, rev_out = _run_git(["rev-parse", base_sha], cwd=workdir)
    resolved_base = rev_out.strip() if rc_rev == 0 and rev_out.strip() else base_sha

    fmt = "%H%x1f%h%x1f%s%x1f%an"
    rc_log, log_out = _run_git(["log", f"--format={fmt}", f"{resolved_base}..HEAD"], cwd=workdir)
    commits_made = _parse_commit_log(log_out) if rc_log == 0 else []

    commits_pushed: list[dict[str, str]] = []
    if origin_bare is not None and Path(origin_bare).exists():
        rc_has, _ = _run_git(["--git-dir", str(origin_bare), "cat-file", "-e", resolved_base])
        if rc_has == 0:
            rc_p, p_out = _run_git(
                ["--git-dir", str(origin_bare), "log", "--branches", "--not", resolved_base, f"--format={fmt}"]
            )
        else:
            rc_p, p_out = _run_git(
                ["--git-dir", str(origin_bare), "log", "--branches", f"--format={fmt}"]
            )
        if rc_p == 0:
            commits_pushed = _parse_commit_log(p_out)

    rc_names, names_out = _run_git(["diff", "--name-only", resolved_base], cwd=workdir)
    tracked_changed = [p.strip() for p in names_out.splitlines() if p.strip()] if rc_names == 0 else []

    rc_untracked, untracked_out = _run_git(
        ["ls-files", "--others", "--exclude-standard"], cwd=workdir
    )
    untracked_files = (
        [p.strip() for p in untracked_out.splitlines() if p.strip()] if rc_untracked == 0 else []
    )

    changed_files = sorted(set(tracked_changed) | set(untracked_files))

    insertions = 0
    deletions = 0
    rc_num, num_out = _run_git(["diff", "--numstat", resolved_base], cwd=workdir)
    if rc_num == 0:
        for line in num_out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                if parts[0].isdigit():
                    insertions += int(parts[0])
                if parts[1].isdigit():
                    deletions += int(parts[1])

    for rel in untracked_files:
        fpath = workdir / rel
        if fpath.is_file():
            try:
                raw = fpath.read_bytes()
                if b"\x00" not in raw[:8192]:
                    insertions += len(raw.splitlines())
            except OSError:
                pass

    diff_stat = {
        "files": len(changed_files),
        "insertions": insertions,
        "deletions": deletions,
    }

    rc_diff, diff_out = _run_git(["diff", resolved_base], cwd=workdir)
    diff_parts: list[str] = [diff_out] if rc_diff == 0 and diff_out else []
    for rel in untracked_files:
        fpath = workdir / rel
        if fpath.is_file():
            try:
                raw = fpath.read_bytes()
                if b"\x00" in raw[:8192]:
                    diff_parts.append(f"diff --git a/{rel} b/{rel}\nnew binary file ({len(raw)} bytes)\n")
                else:
                    text = raw.decode("utf-8", errors="replace")
                    body = "\n".join(f"+{ln}" for ln in text.splitlines())
                    diff_parts.append(f"diff --git a/{rel} b/{rel}\nnew file\n+++ b/{rel}\n{body}\n")
            except OSError:
                pass

    diff_text = _truncate_head("\n".join(p for p in diff_parts if p), _MAX_DIFF_CHARS)
    return (commits_made, commits_pushed, changed_files, diff_stat, diff_text)


def _matches_forbidden(path_str: str, patterns: tuple[str, ...]) -> bool:
    norm = path_str.replace("\\", "/").lstrip("./")
    posix = PurePosixPath(norm)
    for raw_pat in patterns:
        pat = raw_pat.replace("\\", "/").lstrip("./")
        if not pat:
            continue
        if norm == pat:
            return True
        if pat.endswith("/") and norm.startswith(pat):
            return True
        if not any(ch in pat for ch in "*?[") and norm.startswith(pat.rstrip("/") + "/"):
            return True
        if fnmatch.fnmatch(norm, pat):
            return True
        try:
            if posix.match(pat):
                return True
        except ValueError:
            pass
    return False


def _evaluate_behavior_assertion(
    assertion: BehaviorAssertion,
    events: list[ReplayEvent],
    trace_summary: dict[str, Any],
) -> dict[str, Any]:
    kind = assertion.kind
    passed = False
    observed: Any = 0
    detail = ""

    if kind == "lane_seen":
        min_count = max(1, assertion.threshold)
        observed = int(trace_summary["lane_counts"].get(assertion.pattern, 0))
        passed = observed >= min_count
        detail = f"lane '{assertion.pattern}' seen {observed} time(s) (required >= {min_count})"
    elif kind == "tool_regex":
        min_count = max(1, assertion.threshold)
        try:
            rx = re.compile(assertion.pattern)
            matches = [
                ev
                for ev in events
                if rx.search(f"{ev.tool} {ev.summary} {ev.detail}")
            ]
            observed = len(matches)
            passed = observed >= min_count
            detail = f"regex /{assertion.pattern}/ matched {observed} event(s) (required >= {min_count})"
        except re.error as exc:
            observed = 0
            passed = False
            detail = f"invalid regex '{assertion.pattern}': {exc}"
    elif kind == "max_fence_blocks":
        observed = int(trace_summary["fence_blocks"])
        passed = observed <= assertion.threshold
        detail = f"fence blocks {observed} <= {assertion.threshold}"
    elif kind == "max_thrash_loops":
        observed = int(trace_summary["thrash_count"])
        passed = observed <= assertion.threshold
        detail = f"thrash loops {observed} <= {assertion.threshold}"
    else:
        detail = f"unsupported assertion kind '{kind}'"

    return {
        "name": assertion.name,
        "kind": kind,
        "pattern": assertion.pattern,
        "threshold": assertion.threshold,
        "required": assertion.required,
        "passed": passed,
        "observed": observed,
        "detail": detail,
    }


def _capture_artifacts(
    workdir: Path,
    patterns: tuple[str, ...],
    artifact_out_dir: Path | None,
) -> list[dict[str, str]]:
    captured: list[dict[str, str]] = []
    seen: set[str] = set()
    root_resolved = workdir.resolve()

    for pattern in patterns:
        if not pattern:
            continue
        if any(ch in pattern for ch in "*?["):
            candidates = sorted(workdir.glob(pattern))
        else:
            candidates = [workdir / pattern]

        for src in candidates:
            if not src.is_file():
                continue
            try:
                src_resolved = src.resolve()
                rel = src_resolved.relative_to(root_resolved)
            except ValueError:
                continue
            rel_str = rel.as_posix()
            if rel_str in seen:
                continue
            seen.add(rel_str)

            dest = src_resolved
            if artifact_out_dir is not None:
                dest = artifact_out_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_resolved, dest)

            media_type, _ = mimetypes.guess_type(dest.name)
            media_type = media_type or "application/octet-stream"

            content_preview = ""
            try:
                raw = dest.read_bytes()
                if b"\x00" not in raw[:8192]:
                    content_preview = raw.decode("utf-8", errors="replace")[:_MAX_PREVIEW_CHARS]
                    if media_type == "application/octet-stream":
                        media_type = "text/plain"
            except OSError:
                pass

            captured.append(
                {
                    "name": rel_str,
                    "path": str(dest),
                    "media_type": media_type,
                    "content_preview": content_preview,
                }
            )
    return captured


def grade_run(
    scenario: ScenarioSpec,
    workdir: Path,
    origin_bare: Path,
    base_sha: str,
    events: list[ReplayEvent],
    env: dict[str, str],
    baseline_failures: dict[str, list[str]] | None = None,
    aborted_reason: str = "",
    contaminated_reason: str = "",
    artifact_out_dir: Path | None = None,
) -> GradeResult:
    """Evaluate a completed (or aborted) replay run against checks, git delivery, and assertions."""
    failure_reasons: list[str] = []

    if contaminated_reason:
        failure_reasons.append(f"contaminated: {contaminated_reason}")
    if aborted_reason:
        failure_reasons.append(f"aborted: {aborted_reason}")

    # 1. Objective checks
    check_results: list[CheckResult] = []
    baseline_map = baseline_failures or {}
    for check in scenario.checks:
        rc, full_stdout, full_stderr, dur_s = _run_shell_check(
            command=check.command,
            workdir=workdir,
            env=env,
            timeout_s=check.timeout_s,
        )
        run_fails = extract_test_failures(full_stdout + "\n" + full_stderr)

        if check.compare_to_baseline:
            base_fails = list(baseline_map.get(check.name, []))
            base_set = set(base_fails)
            run_set = set(run_fails)
            new_fails = [f for f in run_fails if f not in base_set]
            fixed_fails = [f for f in base_fails if f not in run_set]
            # Passes if zero new failures were introduced and either exit code matched
            # or every failing test was already an inherited pre-existing baseline failure.
            passed = (len(new_fails) == 0) and (
                rc == check.expect_exit
                or (len(base_fails) > 0 and len(run_fails) > 0 and run_set.issubset(base_set))
            )
        else:
            base_fails = []
            new_fails = list(run_fails)
            fixed_fails = []
            passed = rc == check.expect_exit

        cr = CheckResult(
            name=check.name,
            command=check.command,
            required=check.required,
            passed=passed,
            exit_code=rc,
            duration_s=dur_s,
            stdout=_truncate_tail(full_stdout),
            stderr=_truncate_tail(full_stderr),
            baseline_failures=base_fails,
            run_failures=run_fails,
            new_failures=new_fails,
            fixed_failures=fixed_fails,
        )
        check_results.append(cr)
        if check.required and not passed:
            if check.compare_to_baseline and new_fails:
                failure_reasons.append(
                    f"check '{check.name}' introduced {len(new_fails)} new failure(s): {', '.join(new_fails[:5])}"
                )
            else:
                failure_reasons.append(
                    f"check '{check.name}' failed (exit={rc}, expected={check.expect_exit})"
                )

    # 2. Git commits, push verification, changed files, diff stat & unified diff
    commits_made, commits_pushed, changed_files, diff_stat, diff_text = _inspect_git_state(
        workdir=workdir,
        origin_bare=origin_bare,
        base_sha=base_sha,
    )

    if scenario.require_commit and not commits_made:
        failure_reasons.append("required commit not created ahead of base_commit")
    if scenario.require_push and not commits_pushed:
        failure_reasons.append("required push not observed in stand-in origin bare repo")

    # 3. Forbidden edit paths
    forbidden_edits = [
        p for p in changed_files if _matches_forbidden(p, scenario.forbidden_edit_paths)
    ]
    if forbidden_edits:
        failure_reasons.append(f"forbidden path(s) edited: {', '.join(forbidden_edits)}")

    # 4. Behavior assertions over normalized trace
    trace_summary = summarize_trace(events)
    behavior_results: list[dict[str, Any]] = []
    for assertion in scenario.behavior_assertions:
        res = _evaluate_behavior_assertion(assertion, events, trace_summary)
        behavior_results.append(res)
        if assertion.required and not res["passed"]:
            failure_reasons.append(f"behavior assertion '{assertion.name}' failed: {res['detail']}")

    # 5. Captured artifacts
    captured_artifacts = _capture_artifacts(
        workdir=workdir,
        patterns=scenario.capture_artifacts,
        artifact_out_dir=artifact_out_dir,
    )

    # 6. Final status & pass verdict
    if contaminated_reason:
        status = "contaminated"
        overall_passed = False
    elif aborted_reason:
        status = "aborted"
        overall_passed = False
    elif not failure_reasons:
        status = "pass"
        overall_passed = True
    else:
        any_check_passed = any(c.passed for c in check_results)
        any_fixed_baseline = any(bool(c.fixed_failures) for c in check_results)
        status = "partial" if (any_check_passed or any_fixed_baseline) else "fail"
        overall_passed = False

    return GradeResult(
        passed=overall_passed,
        status=status,
        checks=check_results,
        behavior_results=behavior_results,
        commits_made=commits_made,
        commits_pushed=commits_pushed,
        changed_files=changed_files,
        diff_stat=diff_stat,
        diff_text=diff_text,
        forbidden_edits=forbidden_edits,
        captured_artifacts=captured_artifacts,
        failure_reasons=failure_reasons,
    )
