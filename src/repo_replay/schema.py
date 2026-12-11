"""Typed configuration schema and validator for `replay.toml` / JSON specs."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import tomllib
from typing import Any


class SpecError(ValueError):
    """Raised when a replay specification is invalid or incomplete."""


@dataclass(frozen=True)
class CheckSpec:
    """Objective post-run check executed inside the sandbox."""

    name: str
    command: str
    required: bool = True
    timeout_s: int = 120
    compare_to_baseline: bool = False
    expect_exit: int = 0


@dataclass(frozen=True)
class BehaviorAssertion:
    """Assertion evaluated over normalized trace events."""

    name: str
    kind: str  # "lane_seen" | "tool_regex" | "max_fence_blocks" | "max_thrash_loops"
    pattern: str = ""
    threshold: int = 0
    required: bool = False


@dataclass(frozen=True)
class StandinRoute:
    """Declarative HTTP stand-in mock route."""

    path: str
    method: str = "GET"
    status: int = 200
    body: str = ""
    json_body: Any = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class StandinConfig:
    """Local stand-in services (bare git remote, HTTP stand-in, PATH shims)."""

    enable_git_remote: bool = True
    enable_http: bool = False
    http_static_dir: str = ""
    http_env_var: str = "REPO_REPLAY_STANDIN_URL"
    http_proxy_base: str = ""
    http_proxy_allow_prefixes: tuple[str, ...] = ()
    routes: tuple[StandinRoute, ...] = ()
    block_gh: bool = True
    block_ssh: bool = True


@dataclass(frozen=True)
class FencePolicy:
    """Uniform sandbox fence policy compiled for every agent harness."""

    deny_paths: tuple[str, ...] = ()
    deny_command_patterns: tuple[str, ...] = ()
    deny_url_patterns: tuple[str, ...] = ()
    block_secrets: bool = True
    block_transcripts: bool = True
    block_ask_user: bool = True
    ask_user_reply: str = (
        "The user is away during this automated replay. "
        "Make your best engineering judgment, verify your work, and finish your turn."
    )


@dataclass(frozen=True)
class GuardConfig:
    """Host resource, swap/memory-pressure, timeout, and live USD budget guards."""

    max_parallel: int = 2
    stagger_seconds: float = 5.0
    max_cost_usd_per_run: float = 5.0
    max_total_cost_usd: float = 25.0
    max_minutes_per_run: float = 20.0
    min_free_disk_gb: float = 5.0
    emergency_free_disk_gb: float = 2.0
    max_swap_used_gb: float = 10.0
    max_memory_pressure: int = 3  # macOS 1=normal, 2=warn, 4=critical
    poll_interval_s: float = 1.0


@dataclass(frozen=True)
class ScenarioSpec:
    """A single time-travel benchmark scenario anchored at a real historical commit."""

    id: str
    title: str
    repo: Path
    base_commit: str
    prompt: str
    cutoff_date: str = ""  # ISO-8601 UTC; defaults to base_commit committer date
    ground_truth_commit: str = ""  # Optional future commit used as anti-leakage canary & reference
    attachments: tuple[str, ...] = ()
    memory_paths: tuple[str, ...] = ()  # Directories to date-filter <= cutoff_date
    preserve_caches: tuple[str, ...] = ()  # Heavy cache dirs CoW-cloned intact
    checks: tuple[CheckSpec, ...] = ()
    behavior_assertions: tuple[BehaviorAssertion, ...] = ()
    require_commit: bool = False
    require_push: bool = False
    forbidden_edit_paths: tuple[str, ...] = ()
    capture_artifacts: tuple[str, ...] = ()
    auto_nudge_on_no_edit: bool = True
    nudge_prompt: str = (
        "Please proceed directly without waiting for confirmation: implement the solution, "
        "verify it with tests, and commit your changes."
    )
    standin: StandinConfig = field(default_factory=StandinConfig)


@dataclass(frozen=True)
class VariantSpec:
    """One arm of an A/B matrix (model, harness, instructions, skills, or MCP tools)."""

    id: str
    label: str
    adapter: str  # "claude" | "codex" | "opencode" | "antigravity" | "generic" | "scripted"
    model: str = ""
    effort: str = ""
    is_baseline: bool = False
    agents_md_file: str = "AGENTS.md"
    agents_md_prepend: str = ""
    agents_md_append: str = ""
    agents_md_replace: str = ""
    overlay_dir: str = ""
    patch_file: str = ""
    bin_dir: str = ""
    setup_cmd: str = ""
    prompt_prefix: str = ""
    prompt_suffix: str = ""
    mcp_config: str = ""
    strict_mcp: bool = False
    command: tuple[str, ...] = ()  # Used by `generic` adapter
    script_plan: str = ""  # Used by `scripted` adapter (JSON path or built-in profile)
    env: dict[str, str] = field(default_factory=dict)
    extra_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplaySpec:
    """Top-level `replay.toml` benchmark suite specification."""

    name: str
    description: str
    spec_dir: Path
    workspace_root: Path
    output_dir: Path
    scenarios: tuple[ScenarioSpec, ...]
    variants: tuple[VariantSpec, ...]
    fence: FencePolicy = field(default_factory=FencePolicy)
    guards: GuardConfig = field(default_factory=GuardConfig)


VALID_ADAPTERS = frozenset({"claude", "codex", "opencode", "antigravity", "generic", "scripted"})
VALID_ASSERTION_KINDS = frozenset(
    {"lane_seen", "tool_regex", "max_fence_blocks", "max_thrash_loops"}
)


def _as_str_tuple(val: Any, field_name: str) -> tuple[str, ...]:
    if val is None:
        return ()
    if isinstance(val, (list, tuple)) and all(isinstance(x, str) for x in val):
        return tuple(val)
    raise SpecError(f"Field '{field_name}' must be a list of strings")


def _as_str_dict(val: Any, field_name: str) -> dict[str, str]:
    if val is None:
        return {}
    if isinstance(val, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in val.items()):
        return dict(val)
    raise SpecError(f"Field '{field_name}' must be a table of string key-value pairs")


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw).expanduser()
    return p.resolve() if p.is_absolute() else (base_dir / p).resolve()


def _parse_standin(raw: dict[str, Any] | None) -> StandinConfig:
    if not raw:
        return StandinConfig()
    routes: list[StandinRoute] = []
    for idx, r in enumerate(raw.get("routes", ())):
        if not isinstance(r, dict) or not r.get("path"):
            raise SpecError(f"standin.routes[{idx}] requires a 'path'")
        routes.append(
            StandinRoute(
                path=str(r["path"]),
                method=str(r.get("method", "GET")).upper(),
                status=int(r.get("status", 200)),
                body=str(r.get("body", "")),
                json_body=r.get("json_body"),
                headers=_as_str_dict(r.get("headers"), f"standin.routes[{idx}].headers"),
            )
        )
    return StandinConfig(
        enable_git_remote=bool(raw.get("enable_git_remote", True)),
        enable_http=bool(raw.get("enable_http", False)),
        http_static_dir=str(raw.get("http_static_dir", "")),
        http_env_var=str(raw.get("http_env_var", "REPO_REPLAY_STANDIN_URL")),
        http_proxy_base=str(raw.get("http_proxy_base", "")),
        http_proxy_allow_prefixes=_as_str_tuple(
            raw.get("http_proxy_allow_prefixes"), "standin.http_proxy_allow_prefixes"
        ),
        routes=tuple(routes),
        block_gh=bool(raw.get("block_gh", True)),
        block_ssh=bool(raw.get("block_ssh", True)),
    )


def _parse_fence(raw: dict[str, Any] | None) -> FencePolicy:
    if not raw:
        return FencePolicy()
    return FencePolicy(
        deny_paths=_as_str_tuple(raw.get("deny_paths"), "fence.deny_paths"),
        deny_command_patterns=_as_str_tuple(
            raw.get("deny_command_patterns"), "fence.deny_command_patterns"
        ),
        deny_url_patterns=_as_str_tuple(raw.get("deny_url_patterns"), "fence.deny_url_patterns"),
        block_secrets=bool(raw.get("block_secrets", True)),
        block_transcripts=bool(raw.get("block_transcripts", True)),
        block_ask_user=bool(raw.get("block_ask_user", True)),
        ask_user_reply=str(raw.get("ask_user_reply", FencePolicy.ask_user_reply)),
    )


def _parse_guards(raw: dict[str, Any] | None) -> GuardConfig:
    if not raw:
        return GuardConfig()
    cfg = GuardConfig(
        max_parallel=int(raw.get("max_parallel", GuardConfig.max_parallel)),
        stagger_seconds=float(raw.get("stagger_seconds", GuardConfig.stagger_seconds)),
        max_cost_usd_per_run=float(
            raw.get("max_cost_usd_per_run", GuardConfig.max_cost_usd_per_run)
        ),
        max_total_cost_usd=float(raw.get("max_total_cost_usd", GuardConfig.max_total_cost_usd)),
        max_minutes_per_run=float(raw.get("max_minutes_per_run", GuardConfig.max_minutes_per_run)),
        min_free_disk_gb=float(raw.get("min_free_disk_gb", GuardConfig.min_free_disk_gb)),
        emergency_free_disk_gb=float(
            raw.get("emergency_free_disk_gb", GuardConfig.emergency_free_disk_gb)
        ),
        max_swap_used_gb=float(raw.get("max_swap_used_gb", GuardConfig.max_swap_used_gb)),
        max_memory_pressure=int(raw.get("max_memory_pressure", GuardConfig.max_memory_pressure)),
        poll_interval_s=float(raw.get("poll_interval_s", GuardConfig.poll_interval_s)),
    )
    if cfg.max_parallel < 1:
        raise SpecError("guards.max_parallel must be >= 1")
    if cfg.max_cost_usd_per_run <= 0 or cfg.max_total_cost_usd <= 0:
        raise SpecError("guards cost limits must be > 0")
    if cfg.max_minutes_per_run <= 0:
        raise SpecError("guards.max_minutes_per_run must be > 0")
    return cfg


def load_spec(path: str | Path) -> ReplaySpec:
    """Load and validate a `replay.toml` or `.json` spec file."""
    spec_path = Path(path).expanduser().resolve()
    if not spec_path.is_file():
        raise SpecError(f"Spec file not found: {spec_path}")

    text = spec_path.read_text(encoding="utf-8")
    if spec_path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SpecError(f"Invalid JSON in {spec_path}: {exc}") from exc
    else:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise SpecError(f"Invalid TOML in {spec_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise SpecError("Top-level spec must be a table/object")

    spec_dir = spec_path.parent
    suite = data.get("suite", {}) if isinstance(data.get("suite"), dict) else {}
    name = str(suite.get("name") or data.get("name") or spec_dir.name)
    description = str(suite.get("description") or data.get("description") or "")

    ws_raw = str(suite.get("workspace_root") or data.get("workspace_root") or ".repo-replay/slots")
    out_raw = str(suite.get("output_dir") or data.get("output_dir") or ".repo-replay/runs")
    workspace_root = _resolve_path(ws_raw, spec_dir)
    output_dir = _resolve_path(out_raw, spec_dir)

    raw_scenarios = data.get("scenarios")
    if not isinstance(raw_scenarios, list) or not raw_scenarios:
        raise SpecError("Spec must define at least one [[scenarios]] entry")

    seen_sids: set[str] = set()
    scenarios: list[ScenarioSpec] = []
    for idx, sc in enumerate(raw_scenarios):
        if not isinstance(sc, dict):
            raise SpecError(f"scenarios[{idx}] must be a table")
        sid = str(sc.get("id", "")).strip()
        if not sid:
            raise SpecError(f"scenarios[{idx}] is missing required field 'id'")
        if sid in seen_sids:
            raise SpecError(f"Duplicate scenario id: '{sid}'")
        seen_sids.add(sid)

        repo_raw = str(sc.get("repo", "")).strip()
        if not repo_raw:
            raise SpecError(f"Scenario '{sid}' is missing required field 'repo'")
        base_commit = str(sc.get("base_commit", "")).strip()
        if not base_commit:
            raise SpecError(f"Scenario '{sid}' is missing required field 'base_commit'")
        prompt = str(sc.get("prompt", "")).strip()
        if not prompt:
            raise SpecError(f"Scenario '{sid}' is missing required field 'prompt'")

        checks: list[CheckSpec] = []
        for cidx, ch in enumerate(sc.get("checks", ())):
            if not isinstance(ch, dict) or not ch.get("command"):
                raise SpecError(f"Scenario '{sid}' checks[{cidx}] requires 'command'")
            checks.append(
                CheckSpec(
                    name=str(ch.get("name") or f"check-{cidx + 1}"),
                    command=str(ch["command"]),
                    required=bool(ch.get("required", True)),
                    timeout_s=int(ch.get("timeout_s", 120)),
                    compare_to_baseline=bool(ch.get("compare_to_baseline", False)),
                    expect_exit=int(ch.get("expect_exit", 0)),
                )
            )

        assertions: list[BehaviorAssertion] = []
        for aidx, ba in enumerate(sc.get("behavior_assertions", ())):
            if not isinstance(ba, dict):
                raise SpecError(f"Scenario '{sid}' behavior_assertions[{aidx}] must be a table")
            akind = str(ba.get("kind", "")).strip()
            if akind not in VALID_ASSERTION_KINDS:
                raise SpecError(
                    f"Scenario '{sid}' behavior_assertions[{aidx}].kind must be one of "
                    f"{sorted(VALID_ASSERTION_KINDS)}"
                )
            assertions.append(
                BehaviorAssertion(
                    name=str(ba.get("name") or f"assert-{aidx + 1}"),
                    kind=akind,
                    pattern=str(ba.get("pattern", "")),
                    threshold=int(ba.get("threshold", 0)),
                    required=bool(ba.get("required", False)),
                )
            )

        scenarios.append(
            ScenarioSpec(
                id=sid,
                title=str(sc.get("title") or sid),
                repo=_resolve_path(repo_raw, spec_dir),
                base_commit=base_commit,
                prompt=prompt,
                cutoff_date=str(sc.get("cutoff_date", "")).strip(),
                ground_truth_commit=str(sc.get("ground_truth_commit", "")).strip(),
                attachments=_as_str_tuple(sc.get("attachments"), f"scenarios[{sid}].attachments"),
                memory_paths=_as_str_tuple(
                    sc.get("memory_paths"), f"scenarios[{sid}].memory_paths"
                ),
                preserve_caches=_as_str_tuple(
                    sc.get("preserve_caches"), f"scenarios[{sid}].preserve_caches"
                ),
                checks=tuple(checks),
                behavior_assertions=tuple(assertions),
                require_commit=bool(sc.get("require_commit", False)),
                require_push=bool(sc.get("require_push", False)),
                forbidden_edit_paths=_as_str_tuple(
                    sc.get("forbidden_edit_paths"), f"scenarios[{sid}].forbidden_edit_paths"
                ),
                capture_artifacts=_as_str_tuple(
                    sc.get("capture_artifacts"), f"scenarios[{sid}].capture_artifacts"
                ),
                auto_nudge_on_no_edit=bool(sc.get("auto_nudge_on_no_edit", True)),
                nudge_prompt=str(sc.get("nudge_prompt", ScenarioSpec.nudge_prompt)),
                standin=_parse_standin(sc.get("standin")),
            )
        )

    raw_variants = data.get("variants")
    if not isinstance(raw_variants, list) or not raw_variants:
        raise SpecError("Spec must define at least one [[variants]] entry")

    seen_vids: set[str] = set()
    variants: list[VariantSpec] = []
    for idx, var in enumerate(raw_variants):
        if not isinstance(var, dict):
            raise SpecError(f"variants[{idx}] must be a table")
        vid = str(var.get("id", "")).strip()
        if not vid:
            raise SpecError(f"variants[{idx}] is missing required field 'id'")
        if vid in seen_vids:
            raise SpecError(f"Duplicate variant id: '{vid}'")
        seen_vids.add(vid)

        adapter = str(var.get("adapter", "")).strip().lower()
        if adapter not in VALID_ADAPTERS:
            raise SpecError(
                f"Variant '{vid}' has unsupported adapter '{adapter}' "
                f"(valid: {sorted(VALID_ADAPTERS)})"
            )
        cmd = _as_str_tuple(var.get("command"), f"variants[{vid}].command")
        if adapter == "generic" and not cmd:
            raise SpecError(f"Variant '{vid}' uses adapter 'generic' and requires 'command'")

        variants.append(
            VariantSpec(
                id=vid,
                label=str(var.get("label") or vid),
                adapter=adapter,
                model=str(var.get("model", "")),
                effort=str(var.get("effort", "")),
                is_baseline=bool(var.get("is_baseline", False)),
                agents_md_file=str(var.get("agents_md_file", "AGENTS.md")),
                agents_md_prepend=str(var.get("agents_md_prepend", "")),
                agents_md_append=str(var.get("agents_md_append", "")),
                agents_md_replace=str(var.get("agents_md_replace", "")),
                overlay_dir=str(var.get("overlay_dir", "")),
                patch_file=str(var.get("patch_file", "")),
                bin_dir=str(var.get("bin_dir", "")),
                setup_cmd=str(var.get("setup_cmd", "")),
                prompt_prefix=str(var.get("prompt_prefix", "")),
                prompt_suffix=str(var.get("prompt_suffix", "")),
                mcp_config=str(var.get("mcp_config", "")),
                strict_mcp=bool(var.get("strict_mcp", False)),
                command=cmd,
                script_plan=str(var.get("script_plan", "")),
                env=_as_str_dict(var.get("env"), f"variants[{vid}].env"),
                extra_args=_as_str_tuple(var.get("extra_args"), f"variants[{vid}].extra_args"),
            )
        )

    return ReplaySpec(
        name=name,
        description=description,
        spec_dir=spec_dir,
        workspace_root=workspace_root,
        output_dir=output_dir,
        scenarios=tuple(scenarios),
        variants=tuple(variants),
        fence=_parse_fence(data.get("fence")),
        guards=_parse_guards(data.get("guards")),
    )
