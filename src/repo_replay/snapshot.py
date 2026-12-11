"""Zero-copy, future-free time-travel git snapshotting and memory scrubbing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time
from typing import Any

_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
_FRONTMATTER_KEY_RE = re.compile(r"^\s*(date|updated)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_RE = re.compile(r"^([ \t]*)(?:[-*+]|\d+\.)\s+(.*)$")
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


@dataclass
class RepoFingerprint:
    """Immutable snapshot of a repository's observable git state."""

    head_sha: str
    branch: str
    status_hash: str
    dirty_files: int
    captured_at: str


@dataclass
class SnapshotResult:
    """Artifacts and anti-leakage verification metadata for a time-travel slot."""

    workdir: Path
    origin_bare: Path
    clone_strategy: str
    clone_ms: float
    base_sha: str
    cutoff_iso: str
    canary_sha: str
    canary_verified_absent: bool
    memory_scrub: dict[str, Any]
    caches_preserved: list[str]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def _run_git(
    repo: Path,
    args: list[str],
    *,
    check: bool = True,
    text: bool = True,
    input_data: bytes | str | None = None,
) -> subprocess.CompletedProcess[Any]:
    cmd = ["git", "--no-optional-locks", "-C", str(repo), *args]
    return subprocess.run(
        cmd,
        input=input_data,
        capture_output=True,
        text=text,
        check=check,
        env=_git_env(),
    )


def fingerprint_repo(repo: Path) -> RepoFingerprint:
    """Capture HEAD, branch, and working-tree hash without modifying the repo."""
    repo_path = Path(repo).resolve()
    head_sha = _run_git(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
    branch = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()

    status_bytes = _run_git(
        repo_path, ["status", "--porcelain=v1", "-uall"], text=False
    ).stdout
    diff_head_bytes = _run_git(repo_path, ["diff", "HEAD"], text=False).stdout
    diff_cached_bytes = _run_git(repo_path, ["diff", "--cached"], text=False).stdout

    hasher = hashlib.sha256()
    hasher.update(b"STATUS\0")
    hasher.update(status_bytes)
    hasher.update(b"\0DIFF_HEAD\0")
    hasher.update(diff_head_bytes)
    hasher.update(b"\0DIFF_CACHED\0")
    hasher.update(diff_cached_bytes)

    status_text = status_bytes.decode("utf-8", errors="replace")
    dirty_files = sum(1 for line in status_text.splitlines() if line)

    return RepoFingerprint(
        head_sha=head_sha,
        branch=branch,
        status_hash=hasher.hexdigest(),
        dirty_files=dirty_files,
        captured_at=_utc_now_iso(),
    )


def fingerprints_match(before: RepoFingerprint, after: RepoFingerprint) -> tuple[bool, str]:
    """Compare two repository fingerprints and explain any detected drift."""
    diffs: list[str] = []
    if before.head_sha != after.head_sha:
        diffs.append(f"HEAD changed ({before.head_sha[:12]} -> {after.head_sha[:12]})")
    if before.branch != after.branch:
        diffs.append(f"branch changed ({before.branch!r} -> {after.branch!r})")
    if before.status_hash != after.status_hash:
        diffs.append(
            f"working tree hash changed ({before.status_hash[:12]} -> {after.status_hash[:12]})"
        )
    if before.dirty_files != after.dirty_files:
        diffs.append(f"dirty file count changed ({before.dirty_files} -> {after.dirty_files})")

    if diffs:
        return False, "; ".join(diffs)
    return True, "fingerprints match"


def resolve_commit(repo: Path, rev: str) -> str:
    """Resolve any git revision to its canonical commit SHA."""
    repo_path = Path(repo).resolve()
    res = _run_git(repo_path, ["rev-parse", "--verify", f"{rev}^{{commit}}"], check=False)
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        raise ValueError(f"Cannot resolve git commit {rev!r} in {repo_path}: {err}")
    return res.stdout.strip()


def commit_timestamp_iso(repo: Path, rev: str) -> str:
    """Return a commit's committer timestamp formatted as ISO-8601 UTC."""
    repo_path = Path(repo).resolve()
    sha = resolve_commit(repo_path, rev)
    res = _run_git(repo_path, ["show", "-s", "--format=%ct", sha])
    epoch = int(res.stdout.strip())
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_cutoff_iso(cutoff_date: str, repo: Path, base_sha: str) -> str:
    raw = cutoff_date.strip()
    if not raw:
        return commit_timestamp_iso(repo, base_sha)
    if len(raw) == 10 and _parse_valid_date(raw) is not None:
        return f"{raw}T23:59:59Z"
    parsed = _parse_iso_datetime(raw)
    if parsed is None:
        raise ValueError(f"Invalid ISO cutoff_date: {cutoff_date!r}")
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def cow_copy(src: Path, dst: Path) -> tuple[str, float]:
    """Copy a file or directory using OS-native Copy-on-Write with copytree fallback.

    Returns `(strategy, elapsed_ms)` where strategy is one of:
    `"apfs-cow"`, `"reflink-cow"`, or `"copytree"`.
    """
    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.exists() and not src_path.is_symlink():
        raise FileNotFoundError(f"Source path does not exist: {src_path}")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists() or dst_path.is_symlink():
        _remove_path(dst_path)

    system = platform.system()
    t0 = time.perf_counter()

    if system == "Darwin":
        res = subprocess.run(
            ["cp", "-Rc", str(src_path), str(dst_path)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return "apfs-cow", elapsed_ms
        if dst_path.exists() or dst_path.is_symlink():
            _remove_path(dst_path)
    elif system == "Linux":
        res = subprocess.run(
            ["cp", "-a", "--reflink=auto", str(src_path), str(dst_path)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return "reflink-cow", elapsed_ms
        if dst_path.exists() or dst_path.is_symlink():
            _remove_path(dst_path)

    if src_path.is_symlink() or src_path.is_file():
        shutil.copy2(src_path, dst_path, follow_symlinks=False)
    else:
        shutil.copytree(src_path, dst_path, symlinks=True)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return "copytree", elapsed_ms


def _probe_cow_strategy(slot_dir: Path) -> str:
    probe_src = slot_dir / ".cow-probe-src"
    probe_dst = slot_dir / ".cow-probe-dst"
    try:
        probe_src.write_bytes(b"0")
        strategy, _ = cow_copy(probe_src, probe_dst)
        return strategy
    finally:
        probe_src.unlink(missing_ok=True)
        probe_dst.unlink(missing_ok=True)


def _parse_valid_date(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _parse_iso_datetime(raw: str) -> datetime | None:
    text = raw.strip().strip("\"'")
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_valid_dates(text: str) -> list[str]:
    found: list[str] = []
    for match in _ISO_DATE_RE.findall(text):
        if _parse_valid_date(match) is not None:
            found.append(match)
    return found


def _value_after_cutoff(raw_value: str, cutoff_iso: str, cutoff_date: str) -> bool:
    cleaned = raw_value.strip().strip("\"'")
    if not cleaned:
        return False

    has_time = bool(re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", cleaned))
    cutoff_has_time = bool(re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", cutoff_iso))
    if has_time and cutoff_has_time:
        val_dt = _parse_iso_datetime(cleaned)
        cut_dt = _parse_iso_datetime(cutoff_iso)
        if val_dt is not None and cut_dt is not None:
            return val_dt > cut_dt

    return any(d > cutoff_date for d in _extract_valid_dates(cleaned))


def _frontmatter_after_cutoff(text: str, cutoff_iso: str, cutoff_date: str) -> bool:
    stripped = text.lstrip("\ufeff")
    lines = stripped.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        s = line.strip()
        if s in ("---", "..."):
            break
        m = _FRONTMATTER_KEY_RE.match(line)
        if m and _value_after_cutoff(m.group(2), cutoff_iso, cutoff_date):
            return True
    return False


def _strip_future_markdown_entries(text: str, cutoff_date: str) -> tuple[str, int]:
    """Strip markdown headings and bullet entries dated strictly after `cutoff_date`."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    stripped_count = 0

    i = 0
    n = len(lines)
    in_fence = False
    fence_char = ""
    fence_len = 0

    # Skip YAML frontmatter intact if present
    if n > 0 and lines[0].lstrip("\ufeff").strip() == "---":
        out.append(lines[0])
        i = 1
        while i < n:
            out.append(lines[i])
            if lines[i].strip() in ("---", "..."):
                i += 1
                break
            i += 1

    while i < n:
        line = lines[i]
        raw_no_nl = line.rstrip("\r\n")

        fm = _FENCE_RE.match(raw_no_nl)
        if fm:
            marker = fm.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            out.append(line)
            i += 1
            continue

        if in_fence:
            out.append(line)
            i += 1
            continue

        hm = _HEADING_RE.match(raw_no_nl)
        if hm:
            level = len(hm.group(1))
            heading_text = hm.group(2)
            if any(d > cutoff_date for d in _extract_valid_dates(heading_text)):
                stripped_count += 1
                i += 1
                sec_in_fence = False
                sec_fence_char = ""
                sec_fence_len = 0
                while i < n:
                    next_raw = lines[i].rstrip("\r\n")
                    sfm = _FENCE_RE.match(next_raw)
                    if sfm:
                        sm = sfm.group(1)
                        if not sec_in_fence:
                            sec_in_fence = True
                            sec_fence_char = sm[0]
                            sec_fence_len = len(sm)
                        elif sm[0] == sec_fence_char and len(sm) >= sec_fence_len:
                            sec_in_fence = False
                        i += 1
                        continue
                    if not sec_in_fence:
                        nhm = _HEADING_RE.match(next_raw)
                        if nhm and len(nhm.group(1)) <= level:
                            break
                    i += 1
                continue

        bm = _BULLET_RE.match(raw_no_nl)
        if bm:
            indent_len = len(bm.group(1).expandtabs(4))
            bullet_text = bm.group(2)
            if any(d > cutoff_date for d in _extract_valid_dates(bullet_text)):
                stripped_count += 1
                i += 1
                while i < n:
                    cont_raw = lines[i].rstrip("\r\n")
                    if not cont_raw.strip():
                        break
                    cont_indent = len(cont_raw[: len(cont_raw) - len(cont_raw.lstrip(" \t"))].expandtabs(4))
                    if cont_indent > indent_len:
                        i += 1
                    else:
                        break
                continue

        out.append(line)
        i += 1

    return "".join(out), stripped_count


def _git_tracked_files(root: Path) -> tuple[bool, set[Path]]:
    """If `root` resides in a git repository, return `(True, set_of_tracked_paths)`."""
    probe = root if root.is_dir() else root.parent
    if not probe.exists():
        return False, set()
    top = _run_git(probe, ["rev-parse", "--show-toplevel"], check=False)
    if top.returncode != 0:
        return False, set()
    repo_root = Path(top.stdout.strip()).resolve()
    ls = _run_git(repo_root, ["ls-files", "-z"], check=False, text=False)
    if ls.returncode != 0:
        return True, set()
    tracked: set[Path] = set()
    for entry in ls.stdout.split(b"\0"):
        if entry:
            tracked.add((repo_root / entry.decode("utf-8", errors="surrogateescape")).resolve())
    return True, tracked


def scrub_memory_tree(root: Path, cutoff_iso: str) -> dict[str, Any]:
    """Remove future-dated memory files and strip future-dated markdown entries.

    Returns counts of `files_removed`, `files_filtered`, `sections_stripped`, and `kept_files`.
    """
    stats: dict[str, Any] = {
        "files_removed": 0,
        "files_filtered": 0,
        "sections_stripped": 0,
        "kept_files": 0,
    }
    root_path = Path(root)
    if not root_path.exists():
        return stats

    cutoff_date = cutoff_iso.strip()[:10]
    if _parse_valid_date(cutoff_date) is None:
        raise ValueError(f"Invalid cutoff_iso date prefix: {cutoff_iso!r}")
    cutoff_dt = _parse_iso_datetime(
        cutoff_iso if len(cutoff_iso.strip()) > 10 else f"{cutoff_date}T23:59:59Z"
    )

    in_git_repo, tracked_files = _git_tracked_files(root_path)

    if root_path.is_file():
        candidates = [root_path]
    else:
        candidates = sorted(
            p
            for p in root_path.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root_path).parts
        )

    for file_path in candidates:
        # 1. Filename carries an ISO date strictly after cutoff_date
        if any(d > cutoff_date for d in _extract_valid_dates(file_path.name)):
            file_path.unlink(missing_ok=True)
            stats["files_removed"] += 1
            continue

        # 2. Untracked file inside a git repo whose mtime is strictly after cutoff_dt
        if in_git_repo and cutoff_dt is not None:
            resolved = file_path.resolve()
            if resolved not in tracked_files:
                mtime_dt = datetime.fromtimestamp(file_path.stat().st_mtime, tz=timezone.utc)
                if mtime_dt > cutoff_dt:
                    file_path.unlink(missing_ok=True)
                    stats["files_removed"] += 1
                    continue

        # 3. Read text for YAML frontmatter & markdown section/bullet filtering
        try:
            content = file_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            stats["kept_files"] += 1
            continue

        if _frontmatter_after_cutoff(content, cutoff_iso, cutoff_date):
            file_path.unlink(missing_ok=True)
            stats["files_removed"] += 1
            continue

        if file_path.suffix.lower() in {".md", ".markdown", ".mdx"}:
            new_content, stripped = _strip_future_markdown_entries(content, cutoff_date)
            if stripped > 0:
                file_path.write_text(new_content, encoding="utf-8")
                stats["files_filtered"] += 1
                stats["sections_stripped"] += stripped

        stats["kept_files"] += 1

    return stats


def _create_hermetic_bundle(source_repo: Path, base_sha: str, bundle_path: Path) -> None:
    """Create a git bundle containing ONLY objects reachable from `base_sha`, without touching `source_repo`."""
    fmt_res = _run_git(source_repo, ["rev-parse", "--show-object-format"], check=False)
    obj_format = fmt_res.stdout.strip() if fmt_res.returncode == 0 else "sha1"

    if obj_format == "sha256":
        header = f"# v3 git bundle\n@object-format=sha256\n{base_sha} refs/heads/main\n\n".encode("ascii")
    else:
        header = f"# v2 git bundle\n{base_sha} refs/heads/main\n\n".encode("ascii")

    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    with bundle_path.open("wb") as fh:
        fh.write(header)
        fh.flush()
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                str(source_repo),
                "pack-objects",
                "--stdout",
                "--revs",
                "-q",
            ],
            input=f"{base_sha}\n".encode("ascii"),
            stdout=fh,
            stderr=subprocess.PIPE,
            env=_git_env(),
        )
    if proc.returncode != 0:
        bundle_path.unlink(missing_ok=True)
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Failed to pack hermetic bundle for {base_sha}: {err}")


def _is_ancestor(repo: Path, ancestor_sha: str, descendant_sha: str) -> bool:
    res = _run_git(
        repo, ["merge-base", "--is-ancestor", ancestor_sha, descendant_sha], check=False
    )
    return res.returncode == 0


def _ensure_local_git_identity(workdir: Path) -> None:
    name_res = _run_git(workdir, ["config", "--get", "user.name"], check=False)
    if name_res.returncode != 0 or not name_res.stdout.strip():
        _run_git(workdir, ["config", "--local", "user.name", "Repo Replay Sandbox"])
    email_res = _run_git(workdir, ["config", "--get", "user.email"], check=False)
    if email_res.returncode != 0 or not email_res.stdout.strip():
        _run_git(workdir, ["config", "--local", "user.email", "sandbox@repo-replay.local"])
    _run_git(workdir, ["config", "--local", "commit.gpgsign", "false"])


def create_time_travel_snapshot(
    source_repo: Path,
    slot_dir: Path,
    base_commit: str,
    cutoff_date: str = "",
    ground_truth_commit: str = "",
    memory_paths: tuple[str, ...] = (),
    preserve_caches: tuple[str, ...] = (),
) -> SnapshotResult:
    """Build a future-free sandbox checkout and hermetic bare origin at `base_commit`."""
    src_repo = Path(source_repo).resolve()
    slot_path = Path(slot_dir).resolve()
    slot_path.mkdir(parents=True, exist_ok=True)

    # 1. Resolve base_sha and cutoff_iso
    base_sha = resolve_commit(src_repo, base_commit)
    cutoff_iso = _normalize_cutoff_iso(cutoff_date, src_repo, base_sha)

    # Determine canary commit (explicit ground_truth_commit or strictly newer source HEAD)
    canary_sha = ""
    if ground_truth_commit.strip():
        canary_sha = resolve_commit(src_repo, ground_truth_commit.strip())
    else:
        source_head = resolve_commit(src_repo, "HEAD")
        if source_head != base_sha and not _is_ancestor(src_repo, source_head, base_sha):
            canary_sha = source_head

    origin_bare = slot_path / "origin.git"
    workdir = slot_path / "workdir"
    tmp_bundle = slot_path / ".snapshot.bundle"

    if origin_bare.exists():
        _remove_path(origin_bare)
    if workdir.exists():
        _remove_path(workdir)

    clone_t0 = time.perf_counter()

    # 2. Hermetic future-free git bundle -> fresh bare origin.git on branch `main`
    try:
        _create_hermetic_bundle(src_repo, base_sha, tmp_bundle)
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(origin_bare)],
            capture_output=True,
            text=True,
            check=True,
            env=_git_env(),
        )
        _run_git(
            origin_bare,
            ["fetch", "--no-tags", str(tmp_bundle), "refs/heads/main:refs/heads/main"],
        )
        _run_git(origin_bare, ["symbolic-ref", "HEAD", "refs/heads/main"])
    finally:
        tmp_bundle.unlink(missing_ok=True)

    # 3. Clone workdir from origin_bare onto branch `main` at `base_sha`
    subprocess.run(
        [
            "git",
            "clone",
            "--no-hardlinks",
            "--branch",
            "main",
            str(origin_bare),
            str(workdir),
        ],
        capture_output=True,
        text=True,
        check=True,
        env=_git_env(),
    )

    # 4. CoW-clone preserved caches (and detect clone strategy)
    caches_preserved: list[str] = []
    strategies_used: list[str] = []
    workdir_resolved = workdir.resolve()

    for rel in preserve_caches:
        rel_clean = rel.strip()
        if not rel_clean:
            continue
        src_cache = (src_repo / rel_clean).resolve()
        dst_cache = (workdir_resolved / rel_clean).resolve()
        if not src_cache.is_relative_to(src_repo):
            raise ValueError(f"preserve_caches entry escapes source_repo: {rel!r}")
        if not dst_cache.is_relative_to(workdir_resolved) or dst_cache == workdir_resolved:
            raise ValueError(f"preserve_caches entry escapes workdir: {rel!r}")
        if ".git" in dst_cache.relative_to(workdir_resolved).parts:
            raise ValueError(f"preserve_caches entry cannot target .git: {rel!r}")
        if not src_cache.exists() and not src_cache.is_symlink():
            continue
        strat, _ = cow_copy(src_cache, dst_cache)
        strategies_used.append(strat)
        caches_preserved.append(rel_clean)

    if strategies_used:
        clone_strategy = "copytree" if "copytree" in strategies_used else strategies_used[0]
    else:
        clone_strategy = _probe_cow_strategy(slot_path)

    clone_ms = round((time.perf_counter() - clone_t0) * 1000.0, 2)

    # 5. Time-scrub memory_paths inside workdir against cutoff_iso
    memory_scrub: dict[str, Any] = {
        "files_removed": 0,
        "files_filtered": 0,
        "sections_stripped": 0,
        "kept_files": 0,
    }
    seen_mem_roots: set[Path] = set()
    for rel in memory_paths:
        rel_clean = rel.strip()
        if not rel_clean:
            continue
        target = (workdir_resolved / rel_clean).resolve()
        if not target.is_relative_to(workdir_resolved):
            raise ValueError(f"memory_paths entry escapes workdir: {rel!r}")
        if target in seen_mem_roots:
            continue
        seen_mem_roots.add(target)
        part = scrub_memory_tree(target, cutoff_iso)
        for key in memory_scrub:
            memory_scrub[key] += part[key]

    # 6. Cryptographic anti-leakage verification
    canary_verified_absent = False
    if canary_sha:
        wd_check = _run_git(workdir, ["cat-file", "-e", canary_sha], check=False)
        bare_check = _run_git(origin_bare, ["cat-file", "-e", canary_sha], check=False)
        if wd_check.returncode == 0 or bare_check.returncode == 0:
            raise RuntimeError(
                f"Anti-leakage check failed: canary commit {canary_sha} leaked into "
                f"{'workdir' if wd_check.returncode == 0 else 'origin_bare'}"
            )
        canary_verified_absent = True

    # 7. Ensure local git identity so sandboxed agents can commit cleanly
    _ensure_local_git_identity(workdir)

    return SnapshotResult(
        workdir=workdir,
        origin_bare=origin_bare,
        clone_strategy=clone_strategy,
        clone_ms=clone_ms,
        base_sha=base_sha,
        cutoff_iso=cutoff_iso,
        canary_sha=canary_sha,
        canary_verified_absent=canary_verified_absent,
        memory_scrub=memory_scrub,
        caches_preserved=caches_preserved,
    )
