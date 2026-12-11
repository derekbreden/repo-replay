"""Command-line interface for `repo-replay`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from typing import Sequence

from . import __version__
from .adapters import get_adapter, list_adapters
from .capture import capture_scenario_toml, render_starter_replay_toml
from .demo import run_demo
from .guards import check_admission, sample_host_telemetry
from .report import render_report
from .runner import run_suite
from .schema import GuardConfig, SpecError, load_spec
from .snapshot import resolve_commit


def _cmd_init(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    out = Path(args.out).expanduser().resolve()
    if out.exists() and not args.force:
        print(f"error: {out} already exists (use --force to overwrite)", file=sys.stderr)
        return 2
    content = render_starter_replay_toml(
        repo,
        commit=args.commit,
        prompt=args.prompt or "",
        check_cmd=args.check or "",
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content, encoding="utf-8")
    print(f"Wrote starter benchmark spec to {out}")
    return 0


def _cmd_capture(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    info = capture_scenario_toml(
        repo,
        commit=args.commit,
        scenario_id=args.id or "",
        prompt=args.prompt or "",
        check_cmd=args.check or "",
    )
    if args.append:
        target = Path(args.append).expanduser().resolve()
        existing = target.read_text(encoding="utf-8") if target.is_file() else ""
        sep = "\n" if existing and not existing.endswith("\n\n") else ""
        target.write_text(existing + sep + info["toml"], encoding="utf-8")
        print(
            f"Appended scenario '{info['id']}' (base {info['base_sha'][:8]}, "
            f"canary {info['ground_truth_commit'][:8]}) to {target}"
        )
    else:
        print(info["toml"], end="")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        spec = load_spec(args.spec)
    except SpecError as exc:
        print(f"INVALID SPEC: {exc}", file=sys.stderr)
        return 1

    errors: list[str] = []
    warnings: list[str] = []

    for sc in spec.scenarios:
        if not (sc.repo / ".git").exists():
            errors.append(f"Scenario '{sc.id}': not a git repo: {sc.repo}")
            continue
        try:
            sha = resolve_commit(sc.repo, sc.base_commit)
            print(f"  scenario {sc.id}: repo={sc.repo.name} base={sha[:8]} checks={len(sc.checks)}")
        except Exception as exc:
            errors.append(f"Scenario '{sc.id}': cannot resolve base_commit '{sc.base_commit}': {exc}")

    for var in spec.variants:
        adapter = get_adapter(var.adapter)
        avail, detail = adapter.check_available()
        status = "OK" if avail else "MISSING"
        print(f"  variant  {var.id}: adapter={var.adapter} [{status}] {detail}")
        if not avail:
            warnings.append(f"Variant '{var.id}' adapter '{var.adapter}' unavailable: {detail}")

    for w in warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"VALID: {len(spec.scenarios)} scenario(s) × {len(spec.variants)} variant(s)")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    cwd = Path(args.path).expanduser().resolve()
    tel = sample_host_telemetry(cwd)
    admitted, reasons = check_admission(tel, GuardConfig())

    git_ver = "missing"
    git_proc = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
    if git_proc.returncode == 0:
        git_ver = git_proc.stdout.strip()

    sys_name = platform.system()
    cow_mode = (
        "macOS APFS cp -Rc"
        if sys_name == "Darwin"
        else ("Linux cp --reflink=auto" if sys_name == "Linux" else "copytree fallback")
    )

    print(f"repo-replay {__version__} · host diagnostics")
    print(f"  platform:        {tel.platform} ({platform.machine()})")
    print(f"  python:          {platform.python_version()}")
    print(f"  git:             {git_ver}")
    print(f"  CoW snapshots:   {cow_mode}")
    print(f"  free disk:       {tel.free_disk_gb:.2f} GiB")
    print(f"  swap used/total: {tel.swap_used_gb:.2f} / {tel.swap_total_gb:.2f} GiB")
    print(f"  memory pressure: level {tel.memory_pressure} (1=normal, 2=warn, 4=critical)")
    print(f"  default gate:    {'ADMIT' if admitted else 'HOLD (' + '; '.join(reasons) + ')'}")
    print("  adapters:")
    for name in list_adapters():
        avail, detail = get_adapter(name).check_available()
        mark = "ready" if avail else "not found"
        print(f"    - {name:<12} [{mark}] {detail}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        spec = load_spec(args.spec)
    except SpecError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    sc_filter = set(args.scenario) if args.scenario else None
    var_filter = set(args.variant) if args.variant else None

    try:
        results, results_path = run_suite(
            spec,
            scenario_filter=sc_filter,
            variant_filter=var_filter,
            ignore_guards=args.ignore_guards,
            keep_slots=args.keep_slots,
            run_id=args.run_id,
            progress_cb=lambda msg: print(msg, flush=True),
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    report_path: Path | None = None
    if not args.no_report:
        report_path = (
            Path(args.report_out).expanduser().resolve()
            if args.report_out
            else results_path.parent / "report.html"
        )
        render_report(results, report_path)

    passed = sum(1 for r in results["runs"] if r["passed"])
    total = len(results["runs"])
    print(
        f"\nCompleted {total} run(s): {passed}/{total} passed · "
        f"${results['suite']['total_cost_usd']:.2f} total · "
        f"{results['suite']['total_duration_s']:.1f}s wall clock"
    )
    print(f"  results: {results_path}")
    if report_path:
        print(f"  report:  {report_path}")
    return 0 if passed == total else 1


def _cmd_report(args: argparse.Namespace) -> int:
    res_path = Path(args.results).expanduser().resolve()
    if not res_path.is_file():
        print(f"error: results file not found: {res_path}", file=sys.stderr)
        return 2
    results = json.loads(res_path.read_text(encoding="utf-8"))
    out_path = (
        Path(args.out).expanduser().resolve()
        if args.out
        else res_path.parent / "report.html"
    )
    render_report(results, out_path)
    print(f"Rendered interactive HTML report to {out_path}")
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    out_path = Path(args.out).expanduser().resolve()
    res_out = Path(args.results_out).expanduser().resolve() if args.results_out else None
    results, report_path = run_demo(
        report_out=out_path,
        results_out=res_out,
        progress_cb=lambda msg: print(msg, flush=True),
    )
    passed = sum(1 for r in results["runs"] if r["passed"])
    total = len(results["runs"])
    print(
        f"\nDemo finished ({passed}/{total} passed across {len(results['scenarios'])} scenarios × "
        f"{len(results['variants'])} variants in {results['suite']['total_duration_s']:.2f}s)."
    )
    print(f"  interactive report: {report_path}")
    if res_out:
        print(f"  raw results JSON:   {res_out}")
    return 0


def _cmd_clean(args: argparse.Namespace) -> int:
    ws = Path(args.workspace).expanduser().resolve()
    if not ws.exists():
        print(f"Nothing to clean ({ws} does not exist)")
        return 0
    shutil.rmtree(ws)
    print(f"Removed sandbox slot directory: {ws}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repo-replay",
        description="Zero-copy time-travel evaluation harness for coding agents on your real repo.",
    )
    parser.add_argument("--version", action="version", version=f"repo-replay {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create a starter replay.toml from a real Git commit")
    p_init.add_argument("repo", nargs="?", default=".", help="Path to target git repo (default: .)")
    p_init.add_argument("--commit", default="HEAD", help="Historical commit to replay (default: HEAD)")
    p_init.add_argument("--prompt", default="", help="Override task prompt")
    p_init.add_argument("--check", default="", help="Override verification check command")
    p_init.add_argument("--out", default="replay.toml", help="Output TOML path")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_init.set_defaults(func=_cmd_init)

    p_cap = sub.add_parser("capture", help="Capture a historical commit into a [[scenarios]] block")
    p_cap.add_argument("--repo", default=".", help="Path to target git repo")
    p_cap.add_argument("--commit", default="HEAD", help="Commit to capture (parent becomes base_commit)")
    p_cap.add_argument("--id", default="", help="Custom scenario id")
    p_cap.add_argument("--prompt", default="", help="Override task prompt")
    p_cap.add_argument("--check", default="", help="Override check command")
    p_cap.add_argument("--append", default="", help="Append scenario directly to an existing replay.toml")
    p_cap.set_defaults(func=_cmd_capture)

    p_val = sub.add_parser("validate", help="Validate a replay.toml spec and check available adapters")
    p_val.add_argument("spec", help="Path to replay.toml or JSON spec")
    p_val.set_defaults(func=_cmd_validate)

    p_doc = sub.add_parser("doctor", help="Inspect host CoW support, swap/memory pressure, and agent CLIs")
    p_doc.add_argument("--path", default=".", help="Filesystem path to check free disk on")
    p_doc.set_defaults(func=_cmd_doctor)

    p_run = sub.add_parser("run", help="Run a time-travel A/B benchmark matrix")
    p_run.add_argument("spec", help="Path to replay.toml or JSON spec")
    p_run.add_argument("--scenario", action="append", help="Filter to scenario id (repeatable)")
    p_run.add_argument("--variant", action="append", help="Filter to variant id (repeatable)")
    p_run.add_argument("--run-id", default=None, help="Explicit run folder name")
    p_run.add_argument("--ignore-guards", action="store_true", help="Bypass pre-launch host resource gate")
    p_run.add_argument("--keep-slots", action="store_true", help="Keep sandbox slot directories after grading")
    p_run.add_argument("--no-report", action="store_true", help="Skip HTML report rendering")
    p_run.add_argument("--report-out", default="", help="Custom HTML report output path")
    p_run.set_defaults(func=_cmd_run)

    p_rep = sub.add_parser("report", help="Render an interactive HTML report from results.json")
    p_rep.add_argument("results", help="Path to results.json")
    p_rep.add_argument("--out", default="", help="Output HTML path (default: sibling report.html)")
    p_rep.set_defaults(func=_cmd_report)

    p_demo = sub.add_parser("demo", help="Run a real zero-API-cost 2×4 sandboxed benchmark demo")
    p_demo.add_argument("--out", default="repo-replay-demo.html", help="Output HTML report path")
    p_demo.add_argument("--results-out", default="", help="Optional raw results.json output path")
    p_demo.set_defaults(func=_cmd_demo)

    p_clean = sub.add_parser("clean", help="Remove leftover sandbox slot directories")
    p_clean.add_argument("--workspace", default=".repo-replay/slots", help="Slot directory to delete")
    p_clean.set_defaults(func=_cmd_clean)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
