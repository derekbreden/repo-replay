"""Orchestrator executing time-travel A/B benchmark matrices in parallel slots."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from . import __version__
from .adapters import AdapterContext, AdapterResult, get_adapter
from .fence import compile_fence, read_fence_audit
from .grader import GradeResult, grade_run, run_baseline_checks
from .guards import BudgetTracker, check_admission, sample_host_telemetry
from .schema import ReplaySpec, ScenarioSpec, VariantSpec
from .snapshot import (
    SnapshotResult,
    create_time_travel_snapshot,
    fingerprint_repo,
    fingerprints_match,
)
from .standin import start_standins
from .trace import ReplayEvent, summarize_trace, write_trace


def _git(cwd: Path, args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _apply_variant_overlays(
    workdir: Path,
    origin_bare: Path,
    variant: VariantSpec,
    spec_dir: Path,
    env: dict[str, str],
) -> tuple[str, list[str]]:
    """Apply AGENTS.md, overlay_dir, patch_file, and setup_cmd before Turn 1.

    Returns (eval_base_sha, applied_notes). If any tracked files changed, creates a
    clean setup commit and updates `origin_bare` so the agent starts with a clean
    working tree and fast-forward pushes work cleanly.
    """
    notes: list[str] = []

    if variant.overlay_dir:
        src = Path(variant.overlay_dir).expanduser()
        if not src.is_absolute():
            src = (spec_dir / src).resolve()
        if not src.is_dir():
            raise FileNotFoundError(f"Variant '{variant.id}' overlay_dir not found: {src}")
        shutil.copytree(src, workdir, dirs_exist_ok=True)
        notes.append(f"overlay_dir:{src.name}")

    if variant.agents_md_replace or variant.agents_md_prepend or variant.agents_md_append:
        target = workdir / variant.agents_md_file
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = target.read_text(encoding="utf-8") if target.is_file() else ""
        if variant.agents_md_replace:
            new_text = variant.agents_md_replace
            notes.append(f"replace:{variant.agents_md_file}")
        else:
            chunks: list[str] = []
            if variant.agents_md_prepend:
                chunks.append(variant.agents_md_prepend.rstrip() + "\n\n")
                notes.append(f"prepend:{variant.agents_md_file}")
            if existing:
                chunks.append(existing)
            if variant.agents_md_append:
                sep = "\n\n" if chunks and not chunks[-1].endswith("\n\n") else ""
                chunks.append(sep + variant.agents_md_append.rstrip() + "\n")
                notes.append(f"append:{variant.agents_md_file}")
            new_text = "".join(chunks)
        target.write_text(new_text, encoding="utf-8")

    if variant.patch_file:
        patch_path = Path(variant.patch_file).expanduser()
        if not patch_path.is_absolute():
            patch_path = (spec_dir / patch_path).resolve()
        if not patch_path.is_file():
            raise FileNotFoundError(f"Variant '{variant.id}' patch_file not found: {patch_path}")
        res = _git(workdir, ["apply", str(patch_path)], env=env)
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to apply patch_file {patch_path} for variant '{variant.id}': {res.stderr}"
            )
        notes.append(f"patch:{patch_path.name}")

    if variant.setup_cmd:
        proc = subprocess.run(
            variant.setup_cmd,
            shell=True,
            cwd=str(workdir),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Variant '{variant.id}' setup_cmd failed ({proc.returncode}): {proc.stderr}"
            )
        notes.append("setup_cmd")

    # Commit variant setup so agent's own diff & commits remain crystal clear.
    status = _git(workdir, ["status", "--porcelain"], env=env)
    if status.stdout.strip():
        _git(workdir, ["add", "-A"], env=env)
        commit = _git(
            workdir,
            ["commit", "-m", f"repo-replay: variant setup ({variant.id})"],
            env=env,
        )
        if commit.returncode == 0:
            _git(workdir, ["push", "origin", "HEAD:refs/heads/main"], env=env)

    head = _git(workdir, ["rev-parse", "HEAD"], env=env).stdout.strip()
    return head, notes


def _has_workspace_changes(workdir: Path, eval_base_sha: str, env: dict[str, str]) -> bool:
    status = _git(workdir, ["status", "--porcelain"], env=env).stdout.strip()
    if status:
        return True
    head = _git(workdir, ["rev-parse", "HEAD"], env=env).stdout.strip()
    return bool(head and head != eval_base_sha)


def _compose_prompt(scenario: ScenarioSpec, variant: VariantSpec, workdir: Path, spec_dir: Path) -> str:
    parts: list[str] = []
    if variant.prompt_prefix:
        parts.append(variant.prompt_prefix.strip())
    parts.append(scenario.prompt.strip())
    if scenario.attachments:
        copied: list[str] = []
        attach_dir = workdir / ".replay-attachments"
        for raw in scenario.attachments:
            src = Path(raw).expanduser()
            if not src.is_absolute():
                src = (spec_dir / src).resolve()
            if src.is_file():
                attach_dir.mkdir(parents=True, exist_ok=True)
                dst = attach_dir / src.name
                shutil.copy2(src, dst)
                copied.append(str(dst.relative_to(workdir)))
        if copied:
            parts.append("Attached reference files in workspace: " + ", ".join(copied))
    if variant.prompt_suffix:
        parts.append(variant.prompt_suffix.strip())
    return "\n\n".join(p for p in parts if p)


def _variant_summary(variant: VariantSpec) -> str:
    bits: list[str] = [variant.adapter]
    if variant.model:
        bits.append(variant.model)
    if variant.effort:
        bits.append(f"effort={variant.effort}")
    if variant.agents_md_replace:
        bits.append(f"replace {variant.agents_md_file}")
    elif variant.agents_md_prepend or variant.agents_md_append:
        bits.append(f"modified {variant.agents_md_file}")
    if variant.mcp_config:
        bits.append("custom MCP")
    if variant.overlay_dir:
        bits.append("overlay")
    return " · ".join(bits)


def _build_env(
    base_env: dict[str, str],
    standin_env: dict[str, str],
    bin_dirs: list[Path],
    variant_env: dict[str, str],
) -> dict[str, str]:
    env = dict(base_env)
    env.update(standin_env)
    env.update(variant_env)
    existing_path = env.get("PATH", "")
    prefix = os.pathsep.join(str(p) for p in bin_dirs if p.is_dir())
    if prefix:
        env["PATH"] = f"{prefix}{os.pathsep}{existing_path}" if existing_path else prefix
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def run_suite(
    spec: ReplaySpec,
    *,
    scenario_filter: set[str] | None = None,
    variant_filter: set[str] | None = None,
    ignore_guards: bool = False,
    keep_slots: bool = False,
    run_id: str | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], Path]:
    """Execute the full scenario × variant matrix and persist `results.json`."""
    scenarios = [s for s in spec.scenarios if not scenario_filter or s.id in scenario_filter]
    variants = [v for v in spec.variants if not variant_filter or v.id in variant_filter]
    if not scenarios:
        raise ValueError("No scenarios matched filter")
    if not variants:
        raise ValueError("No variants matched filter")

    ts_label = run_id or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_out_dir = spec.output_dir / ts_label
    run_out_dir.mkdir(parents=True, exist_ok=True)
    spec.workspace_root.mkdir(parents=True, exist_ok=True)

    host_tel = sample_host_telemetry(spec.workspace_root)
    if not ignore_guards:
        admitted, reasons = check_admission(host_tel, spec.guards)
        if not admitted:
            raise RuntimeError(
                "Host resource guard blocked launch: "
                + "; ".join(reasons)
                + " (pass --ignore-guards to override)"
            )

    suite_start = time.monotonic()
    budget = BudgetTracker(spec.guards.max_total_cost_usd)

    # Pre-snapshot source repo fingerprints so we can prove zero contamination.
    source_before = {sc.id: fingerprint_repo(sc.repo) for sc in scenarios}

    # Cache baseline test failures once per scenario if any check uses compare_to_baseline.
    baseline_cache: dict[str, dict[str, list[str]]] = {}
    baseline_lock = threading.Lock()

    # Pre-compute slot dirs so fence blocks cross-slot peeking from the very start.
    jobs: list[tuple[int, ScenarioSpec, VariantSpec, Path]] = []
    idx = 0
    for sc in scenarios:
        for var in variants:
            slot_dir = spec.workspace_root / f"{ts_label}-{idx:02d}-{sc.id}-{var.id}"
            jobs.append((idx, sc, var, slot_dir))
            idx += 1
    all_slot_dirs = [j[3] for j in jobs]

    scenario_meta: dict[str, dict[str, Any]] = {}
    meta_lock = threading.Lock()
    stagger_lock = threading.Lock()
    last_launch_mono = [0.0]

    def _log(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    def _run_one(job_idx: int, sc: ScenarioSpec, var: VariantSpec, slot_dir: Path) -> dict[str, Any]:
        # Stagger concurrent launches to prevent swap spikes on RAM-constrained laptops.
        if spec.guards.stagger_seconds > 0 and job_idx > 0 and not ignore_guards:
            with stagger_lock:
                now = time.monotonic()
                wait = spec.guards.stagger_seconds - (now - last_launch_mono[0])
                if last_launch_mono[0] > 0 and wait > 0:
                    time.sleep(wait)
                last_launch_mono[0] = time.monotonic()

        _log(f"[{sc.id} × {var.id}] Creating time-travel snapshot...")
        snap: SnapshotResult = create_time_travel_snapshot(
            source_repo=sc.repo,
            slot_dir=slot_dir,
            base_commit=sc.base_commit,
            cutoff_date=sc.cutoff_date,
            ground_truth_commit=sc.ground_truth_commit,
            memory_paths=sc.memory_paths,
            preserve_caches=sc.preserve_caches,
        )

        with meta_lock:
            scenario_meta.setdefault(
                sc.id,
                {
                    "id": sc.id,
                    "title": sc.title,
                    "repo_name": sc.repo.name,
                    "base_sha": snap.base_sha,
                    "cutoff_iso": snap.cutoff_iso,
                    "prompt": sc.prompt,
                    "ground_truth_commit": snap.canary_sha,
                    "checks": [
                        {"name": c.name, "command": c.command, "required": c.required}
                        for c in sc.checks
                    ],
                },
            )

        sibling_slots = [p for p in all_slot_dirs if p != slot_dir]
        compiled_fence = compile_fence(
            slot_dir=slot_dir,
            workdir=snap.workdir,
            source_repo=sc.repo,
            policy=spec.fence,
            extra_deny_paths=sibling_slots,
        )

        cell_out = run_out_dir / sc.id / var.id
        cell_out.mkdir(parents=True, exist_ok=True)
        artifacts_dir = cell_out / "artifacts"

        with start_standins(slot_dir, snap.workdir, snap.origin_bare, sc.standin) as standin:
            bin_dirs: list[Path] = [standin.bin_dir]
            if var.bin_dir:
                vb = Path(var.bin_dir).expanduser()
                if not vb.is_absolute():
                    vb = (spec.spec_dir / vb).resolve()
                if vb.is_dir():
                    bin_dirs.insert(0, vb)
            env = _build_env(dict(os.environ), standin.env_overrides, bin_dirs, var.env)

            # Capture clean baseline test failures once per scenario if requested.
            if any(c.compare_to_baseline for c in sc.checks):
                with baseline_lock:
                    if sc.id not in baseline_cache:
                        _log(f"[{sc.id}] Measuring baseline test failures on {snap.base_sha[:8]}...")
                        baseline_cache[sc.id] = run_baseline_checks(snap.workdir, sc.checks, env)

            eval_base_sha, overlay_notes = _apply_variant_overlays(
                snap.workdir, snap.origin_bare, var, spec.spec_dir, env
            )

            prompt = _compose_prompt(sc, var, snap.workdir, spec.spec_dir)
            adapter = get_adapter(var.adapter)

            _log(f"[{sc.id} × {var.id}] Running {var.adapter} ({var.model or 'default'})...")
            ctx = AdapterContext(
                workdir=snap.workdir,
                slot_dir=slot_dir,
                variant=var,
                scenario=sc,
                prompt=prompt,
                env=env,
                guards=spec.guards,
                budget=budget,
                claude_settings_path=compiled_fence.claude_settings_path,
                antigravity_settings_path=compiled_fence.antigravity_settings_path,
                fence_policy=compiled_fence.policy_dict,
                fence_audit_path=compiled_fence.audit_log_path,
            )
            res1: AdapterResult = adapter.run(ctx)
            all_events: list[ReplayEvent] = list(res1.events)
            total_cost = res1.cost_usd
            total_dur = res1.duration_s
            aborted = res1.aborted_reason
            final_msg = res1.final_message
            exit_code = res1.exit_code

            # Optional Turn-2 auto-nudge if cautious agent stopped without editing anything.
            if (
                sc.auto_nudge_on_no_edit
                and not aborted
                and not _has_workspace_changes(snap.workdir, eval_base_sha, env)
            ):
                _log(f"[{sc.id} × {var.id}] No edits after Turn 1 — sending auto-nudge...")
                turn1_max = max((ev.turn for ev in all_events), default=1)
                nudge_ts = round(
                    max((ev.ts_offset_s + ev.duration_s for ev in all_events), default=total_dur), 3
                )
                all_events.append(
                    ReplayEvent(
                        ts_offset_s=nudge_ts,
                        duration_s=0.4,
                        lane="nudge",
                        tool="auto_nudge",
                        summary="Agent paused without edits; sent autonomous follow-up nudge",
                        ok=True,
                        turn=turn1_max + 1,
                        detail=sc.nudge_prompt,
                    )
                )
                ctx2 = AdapterContext(
                    workdir=snap.workdir,
                    slot_dir=slot_dir,
                    variant=var,
                    scenario=sc,
                    prompt=sc.nudge_prompt,
                    env=env,
                    guards=spec.guards,
                    budget=budget,
                    claude_settings_path=compiled_fence.claude_settings_path,
                    antigravity_settings_path=compiled_fence.antigravity_settings_path,
                    fence_policy=compiled_fence.policy_dict,
                    fence_audit_path=compiled_fence.audit_log_path,
                    resume_session_id=res1.session_id,
                    turn_offset=turn1_max,
                    time_offset_s=nudge_ts + 0.5,
                )
                res2 = adapter.run(ctx2)
                all_events.extend(res2.events)
                total_cost = round(total_cost + res2.cost_usd, 6)
                total_dur = round(total_dur + res2.duration_s, 3)
                aborted = res2.aborted_reason or aborted
                final_msg = res2.final_message or final_msg
                exit_code = res2.exit_code

            # Verify live source repo remained 100% untouched!
            source_after = fingerprint_repo(sc.repo)
            untouched, source_detail = fingerprints_match(source_before[sc.id], source_after)
            contaminated_reason = "" if untouched else f"Source repo changed: {source_detail}"

            grade: GradeResult = grade_run(
                scenario=sc,
                workdir=snap.workdir,
                origin_bare=snap.origin_bare,
                base_sha=eval_base_sha,
                events=all_events,
                env=env,
                baseline_failures=baseline_cache.get(sc.id),
                aborted_reason=aborted,
                contaminated_reason=contaminated_reason,
                artifact_out_dir=artifacts_dir,
            )

            http_reqs = standin.read_http_requests()
            shim_evts = standin.read_shim_events()
            fence_audits = read_fence_audit(compiled_fence.audit_log_path)

            # Use timeline end if simulated_duration_s exceeded wall-clock duration
            timeline_end = max(
                (ev.ts_offset_s + ev.duration_s for ev in all_events),
                default=total_dur,
            )
            effective_duration = round(max(total_dur, timeline_end), 3)

            trace_summary = summarize_trace(all_events)
            # Reconcile total_cost if adapter reported aggregate cost higher than summed per-event cost
            if total_cost > trace_summary["cost_usd"]:
                trace_summary["cost_usd"] = round(total_cost, 6)
            else:
                total_cost = trace_summary["cost_usd"]

            integrity = {
                "clone_strategy": snap.clone_strategy,
                "clone_ms": round(snap.clone_ms, 2),
                "caches_preserved": snap.caches_preserved,
                "overlay_notes": overlay_notes,
                "source_untouched": untouched,
                "source_detail": source_detail,
                "canary_sha": snap.canary_sha,
                "canary_verified_absent": snap.canary_verified_absent,
                "memory_scrub": snap.memory_scrub,
                "http_requests": len(http_reqs),
                "shim_blocks": len(shim_evts),
                "fence_blocks": max(len(fence_audits), trace_summary["fence_blocks"]),
            }

            write_trace(cell_out / "trace.jsonl", all_events)
            (cell_out / "grade.json").write_text(
                json.dumps(asdict(grade), indent=2), encoding="utf-8"
            )
            (cell_out / "integrity.json").write_text(
                json.dumps(integrity, indent=2), encoding="utf-8"
            )

        if not keep_slots:
            shutil.rmtree(slot_dir, ignore_errors=True)

        _log(
            f"[{sc.id} × {var.id}] Done -> {grade.status.upper()} "
            f"(${total_cost:.2f}, {effective_duration:.1f}s)"
        )
        return {
            "scenario_id": sc.id,
            "variant_id": var.id,
            "status": grade.status,
            "passed": grade.passed,
            "aborted_reason": aborted,
            "duration_s": effective_duration,
            "cost_usd": round(total_cost, 6),
            "exit_code": exit_code,
            "final_message": final_msg,
            "trace_summary": trace_summary,
            "events": [ev.to_dict() for ev in all_events],
            "grade": asdict(grade),
            "integrity": integrity,
        }

    runs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    max_workers = min(spec.guards.max_parallel, len(jobs))
    if max_workers <= 1:
        for job_idx, sc, var, slot_dir in jobs:
            rec = _run_one(job_idx, sc, var, slot_dir)
            runs_by_key[(sc.id, var.id)] = rec
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {
                pool.submit(_run_one, job_idx, sc, var, slot_dir): (sc.id, var.id)
                for job_idx, sc, var, slot_dir in jobs
            }
            for fut in as_completed(futs):
                rec = fut.result()
                runs_by_key[(rec["scenario_id"], rec["variant_id"])] = rec

    ordered_runs = [runs_by_key[(sc.id, var.id)] for sc in scenarios for var in variants]
    total_cost_usd = round(sum(r["cost_usd"] for r in ordered_runs), 6)
    total_duration_s = round(time.monotonic() - suite_start, 3)

    results: dict[str, Any] = {
        "suite": {
            "name": spec.name,
            "description": spec.description,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool_version": __version__,
            "total_cost_usd": total_cost_usd,
            "total_duration_s": total_duration_s,
            "host_telemetry": host_tel.to_dict(),
        },
        "scenarios": [scenario_meta[sc.id] for sc in scenarios],
        "variants": [
            {
                "id": v.id,
                "label": v.label,
                "adapter": v.adapter,
                "model": v.model,
                "effort": v.effort,
                "is_baseline": v.is_baseline,
                "summary": _variant_summary(v),
            }
            for v in variants
        ],
        "runs": ordered_runs,
    }

    results_path = run_out_dir / "results.json"
    results_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return results, results_path
