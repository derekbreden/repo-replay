"""Turn any real historical Git commit into a ready-to-run `replay.toml` scenario."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess


def _git_out(repo: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:48] or "captured-scenario"


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_multiline(value: str) -> str:
    cleaned = value.replace('"""', '\\"\\"\\"')
    return f'"""\n{cleaned.strip()}\n"""'


def _detect_default_check(repo: Path) -> tuple[str, str]:
    if (repo / "Cargo.toml").is_file():
        return ("cargo-test", "cargo test")
    if (repo / "package.json").is_file():
        return ("npm-test", "npm test")
    if (repo / "pyproject.toml").is_file() or (repo / "pytest.ini").is_file():
        return ("unit-tests", "python3 -m unittest discover -s tests")
    if (repo / "go.mod").is_file():
        return ("go-test", "go test ./...")
    return ("smoke-check", "git status --short")


def _detect_caches(repo: Path) -> list[str]:
    candidates = ("target", "node_modules", ".venv", ".pio", ".cache")
    return [c for c in candidates if (repo / c).exists()]


def _detect_memory_paths(repo: Path) -> list[str]:
    candidates = ("memory", ".agents/memory", ".claude/memory", "docs/notes")
    return [c for c in candidates if (repo / c).is_dir()]


def capture_scenario_toml(
    repo: Path,
    commit: str = "HEAD",
    *,
    scenario_id: str = "",
    prompt: str = "",
    check_cmd: str = "",
) -> dict[str, str]:
    """Inspect a historical commit and return metadata + a ready `replay.toml` snippet."""
    repo_path = repo.expanduser().resolve()
    if not (repo_path / ".git").exists():
        raise ValueError(f"Not a git repository: {repo_path}")

    truth_sha = _git_out(repo_path, ["rev-parse", "--verify", f"{commit}^{{commit}}"])
    try:
        base_sha = _git_out(repo_path, ["rev-parse", "--verify", f"{truth_sha}^1^{{commit}}"])
    except RuntimeError as exc:
        raise ValueError(
            f"Commit {truth_sha[:8]} has no parent commit; choose a commit with a parent."
        ) from exc

    cutoff_iso = _git_out(repo_path, ["show", "-s", "--format=%cI", base_sha])
    subject = _git_out(repo_path, ["show", "-s", "--format=%s", truth_sha])
    body = _git_out(repo_path, ["show", "-s", "--format=%b", truth_sha])

    # Extract quoted request if commit carries a `Derek:` or `Request:` trailer, otherwise subject.
    extracted_prompt = prompt.strip()
    if not extracted_prompt:
        m = re.search(r'^(?:Derek|Prompt|Request):\s*"?(.+?)"?$', body, re.MULTILINE)
        if m:
            extracted_prompt = m.group(1).strip()
        else:
            extracted_prompt = (
                f"{subject}\n\n"
                "Implement the change cleanly, verify with the test suite, and commit to origin/main."
            )

    sid = scenario_id.strip() or _slugify(subject)
    check_name, default_cmd = _detect_default_check(repo_path)
    cmd = check_cmd.strip() or default_cmd
    caches = _detect_caches(repo_path)
    mem_paths = _detect_memory_paths(repo_path)

    caches_toml = ", ".join(_toml_str(c) for c in caches)
    mem_toml = ", ".join(_toml_str(m) for m in mem_paths)

    snippet = f"""[[scenarios]]
id = {_toml_str(sid)}
title = {_toml_str(subject)}
repo = {_toml_str(str(repo_path))}
base_commit = {_toml_str(base_sha)}
cutoff_date = {_toml_str(cutoff_iso)}
ground_truth_commit = {_toml_str(truth_sha)}
memory_paths = [{mem_toml}]
preserve_caches = [{caches_toml}]
require_commit = true
require_push = true
auto_nudge_on_no_edit = true
prompt = {_toml_multiline(extracted_prompt)}

[scenarios.standin]
enable_git_remote = true
block_gh = true
block_ssh = true

[[scenarios.checks]]
name = {_toml_str(check_name)}
command = {_toml_str(cmd)}
required = true
compare_to_baseline = true
"""
    return {
        "id": sid,
        "title": subject,
        "base_sha": base_sha,
        "ground_truth_commit": truth_sha,
        "cutoff_iso": cutoff_iso,
        "toml": snippet,
    }


def render_starter_replay_toml(
    repo: Path,
    commit: str = "HEAD",
    *,
    prompt: str = "",
    check_cmd: str = "",
) -> str:
    """Generate a full, ready-to-run `replay.toml` for a repository."""
    captured = capture_scenario_toml(repo, commit=commit, prompt=prompt, check_cmd=check_cmd)
    repo_name = repo.expanduser().resolve().name
    return f"""[suite]
name = {_toml_str(f"{repo_name} · Agent A/B Replay")}
description = "Time-travel evaluation comparing models and AGENTS.md rules on a real commit."
workspace_root = ".repo-replay/slots"
output_dir = ".repo-replay/runs"

[guards]
max_parallel = 2
stagger_seconds = 5.0
max_cost_usd_per_run = 4.00
max_total_cost_usd = 20.00
max_minutes_per_run = 15.0
min_free_disk_gb = 5.0
emergency_free_disk_gb = 2.0
max_swap_used_gb = 10.0
max_memory_pressure = 3

[fence]
block_secrets = true
block_transcripts = true
block_ask_user = true

{captured["toml"]}
[[variants]]
id = "baseline"
label = "Claude Sonnet · Current AGENTS.md"
adapter = "claude"
model = "sonnet"
effort = "high"
is_baseline = true

[[variants]]
id = "candidate-rules"
label = "Claude Sonnet · Candidate AGENTS.md"
adapter = "claude"
model = "sonnet"
effort = "high"
agents_md_prepend = \"\"\"
## Evaluation Variant Note
Run the narrowest failing test first before editing, then verify the full suite before committing.
\"\"\"
"""
