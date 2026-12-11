# repo-replay

A Python 3.11+ CLI and library (stdlib only, no runtime dependencies) that replays past commits from a git repository across different coding agents, models, instruction files, and tool setups in isolated copies, grades each run, and writes a single offline HTML comparison report.

- Project page: https://derekbreden.github.io/repo-replay/
- Sample report output: https://derekbreden.github.io/repo-replay/demo-report.html

## What it does

1. **Time-travel snapshots (`snapshot.py`)** — Packs commits reachable from `base_commit` via read-only `git pack-objects` into a local bare `origin.git` and clones a slot working copy. Verifies the future commit (`ground_truth_commit` or live `HEAD`) fails `git cat-file -e` in both `.git` dirs, copies listed cache directories via APFS (`cp -Rc`) or Linux (`cp --reflink=auto`), scrubs files and dated markdown entries after `cutoff_date` inside `memory_paths`, and hashes source repo state (`HEAD`, status, staged and unstaged diffs) before and after each run.
2. **Local stand-ins (`standin.py`)** — Points `origin` at the slot's bare repo with a `core.sshCommand` wrapper so git fetch/push stays local while other SSH commands exit 128; prepends `gh`/`ssh`/`scp` PATH shims; optionally serves static files, mock JSON routes, or allowlisted read-only proxy paths on `127.0.0.1` and logs requests to JSONL.
3. **Fence & follow-up (`fence.py`, `runner.py`)** — Compiles `[fence]` into Claude Code and Antigravity `PreToolUse` hook/settings files and a shared evaluator checking symlinks, `..` traversals, source-repo paths, sibling slots, secrets, transcript directories, commands, and URLs. Blocks ask-user tools with a non-interactive reply and optionally sends one Turn-2 follow-up if Turn 1 ends with no edits.
4. **Admission & live watchdog (`guards.py`)** — Checks free disk, swap usage, and memory pressure (macOS `sysctl` / Linux `/proc/meminfo` + PSI) before starting slots, staggers concurrent launches, and terminates process groups (`os.killpg`) if per-run USD, suite USD, wall-clock time, or emergency free-disk limits are exceeded.
5. **Grading & HTML report (`grader.py`, `trace.py`, `report.py`)** — Commits variant setup overlays cleanly before Turn 1 so diffs contain only agent edits; runs shell checks (with `compare_to_baseline = true` to separate pre-existing failures from new regressions); verifies local and pushed commits; normalizes traces across 12 behavioral lanes; and generates a self-contained zero-CDN `report.html`.

## Install

```sh
uv tool install git+https://github.com/derekbreden/repo-replay.git
# or: pipx install git+https://github.com/derekbreden/repo-replay.git
# or editable: pip install -e .
```

## Usage

```sh
# Check host CoW mode, disk/swap/pressure telemetry, and installed agent CLIs
repo-replay doctor

# Run the built-in 2-scenario × 4-variant scripted demo (no API keys)
repo-replay demo --out demo-report.html

# Create replay.toml from a past commit in any git repo
repo-replay init /path/to/repo --commit HEAD~3 --out replay.toml
repo-replay validate replay.toml
repo-replay run replay.toml
```

See [examples/real-repo-ab/replay.toml](examples/real-repo-ab/replay.toml) for a multi-agent configuration (`claude`, `codex`, `opencode`, `antigravity`, `generic`, `scripted`).

## Commands

| Command | Description |
|---|---|
| `repo-replay doctor` | Inspect OS CoW mode, free disk, swap, memory pressure, and installed agent CLIs |
| `repo-replay init [repo]` | Generate a starter `replay.toml` anchored at the parent of `--commit` |
| `repo-replay capture --repo PATH` | Emit or `--append` a `[[scenarios]]` block from an existing commit |
| `repo-replay validate FILE` | Validate spec schema, resolve commits, and check configured adapters |
| `repo-replay run FILE` | Execute the scenario × variant matrix and write `results.json` + `report.html` |
| `repo-replay report FILE` | Render `report.html` from a saved `results.json` |
| `repo-replay demo` | Run the bundled 2×4 scripted demo on a temporary sample repo |
| `repo-replay clean` | Delete leftover slot directories |

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

MIT License — see [LICENSE](LICENSE).
