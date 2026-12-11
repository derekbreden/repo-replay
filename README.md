# repo-replay

**Zero-copy time-travel evaluation harness to A/B test coding agents, frontier models, `AGENTS.md` / `CLAUDE.md` rules, skills, and MCP tools on your own real repository.**

👉 **Live Project Page & Interactive Swimlane Demo:** https://derekbreden.github.io/repo-replay/  
👉 **Full-Screen Live Generated Report:** https://derekbreden.github.io/repo-replay/demo-report.html

---

## Why `repo-replay`?

Synthetic benchmarks don't tell you whether a new model, a tighter `AGENTS.md`, or a new MCP server actually helps on **your real codebase**. Running ad-hoc trials on your live repo risks leaking future git history or memory notes, pushing to real GitHub, breaking dirty working trees, or wedging your laptop's swap.

`repo-replay` solves all six problems in one **zero-dependency Python 3.11+ CLI**:

1. **Hermetic Time-Travel Snapshots (Zero Future Leakage)** — Reconstructs a clean `.git` and local bare `origin.git` strictly up to `base_commit` via read-only `git pack-objects`, CoW-clones heavy build caches (`target/`, `node_modules/`, `.venv/`) via macOS APFS `cp -Rc` / Linux `cp --reflink=auto`, scrubs dated `memory_paths` strictly `<= cutoff_date`, and proves with `git cat-file -e` that the future ground-truth commit SHA does not exist in the sandbox.
2. **Safe on Live Dirty Checkouts** — SHA-256 fingerprints your source repo's `HEAD`, staged diff, working diff, and untracked files before and after every slot (`SOURCE_CONTAMINATED` if a single byte moves).
3. **Local Bare-Git & HTTP Stand-Ins** — `git push origin main` succeeds locally against the sandbox's bare `origin.git` (via `core.sshCommand` redirect) while blocking external SSH and `gh`; optional ephemeral `127.0.0.1` HTTP stand-in serves static builds, mocks API routes, and logs every request.
4. **Uniform Multi-Harness Fence + Turn-2 Auto-Nudge** — One `[fence]` policy in `replay.toml` compiles into native Claude Code / Antigravity `PreToolUse` hooks plus symlink-hardened path, command, secret, transcript, and URL checks. Intercepts `AskUserQuestion` and automatically sends a Turn-2 nudge when a cautious model stops without editing.
5. **Laptop-Safe `$`, Swap & Disk Watchdogs** — Checks macOS `sysctl` (`vm.swapusage`, memory pressure) and Linux `/proc/meminfo` + PSI before launching slots, staggers concurrent starts, and enforces live `os.killpg` aborts on per-run USD, suite USD, timeout, and emergency free-disk floors.
6. **Baseline-Diff Grading & Offline SVG Swimlane Reports** — `compare_to_baseline = true` separates inherited pre-existing test failures from new regressions, and renders a single zero-CDN HTML report with synchronized SVG behavioral swimlanes, thrash-loop brackets, cost/cache charts, side-by-side unified git diffs, and a cryptographic anti-leakage audit.

---

## Quickstart

Zero external runtime dependencies (Python 3.11+ stdlib only):

```sh
uv tool install git+https://github.com/derekbreden/repo-replay.git
# or: pipx install git+https://github.com/derekbreden/repo-replay.git
# or locally: pip install -e .
```

Try the real zero-API-cost 2-scenario × 4-variant sandbox demo (~5 seconds):

```sh
repo-replay doctor
repo-replay demo --out demo-report.html
open demo-report.html
```

Benchmark your own real repo starting from any historical commit:

```sh
repo-replay init /path/to/your/repo --commit HEAD~3 --out replay.toml
repo-replay validate replay.toml
repo-replay run replay.toml
```

See [examples/real-repo-ab/replay.toml](examples/real-repo-ab/replay.toml) for a full multi-agent A/B matrix (`claude`, `codex`, `opencode`, `antigravity`, `generic`, `scripted`).

---

## CLI Reference

| Command | Purpose |
|---|---|
| `repo-replay doctor` | Inspect OS CoW support, macOS/Linux swap & memory pressure, free disk, and available agent CLIs |
| `repo-replay init <repo>` | Create a starter `replay.toml` anchored at the parent of `--commit` (with `--commit` as canary) |
| `repo-replay capture --repo <repo>` | Emit or `--append` a single `[[scenarios]]` block from any real historical commit |
| `repo-replay validate <replay.toml>` | Validate TOML/JSON schema, verify commits resolve, and check configured adapters |
| `repo-replay run <replay.toml>` | Execute the scenario × variant matrix in parallel CoW slots and write `results.json` + `report.html` |
| `repo-replay report <results.json>` | Re-render an interactive zero-CDN HTML report from saved results |
| `repo-replay demo` | Run a real 2×4 sandboxed self-dogfood benchmark with zero API keys |
| `repo-replay clean` | Remove leftover slot directories |

---

## Development & Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

MIT License — see [LICENSE](LICENSE).
