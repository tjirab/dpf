"""Platform policy and cross-capability contract validation."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Literal, Protocol

from dpf.models import (
    DataProduct,
    EnforcementMode,
    LoadedProduct,
    PlatformConfig,
    PolicyWaiver,
    parse_consume_ref,
)
from dpf.plugins import load_policy_rules

PolicySeverity = Literal["warn", "error"]
BASELINE_FILENAME = ".dpf-baseline.json"
BASELINE_VERSION = 1
EXPIRED_WAIVER_RULE_ID = "expired_waiver"

_CAMEL_TO_SNAKE_RE = re.compile(r"(?<!^)(?=[A-Z])")


@dataclass(frozen=True)
class PolicyViolation:
    """Single validation or policy finding."""

    scope: str
    message: str
    rule_id: str = ""
    severity: PolicySeverity = "error"
    baselined: bool = False

    @property
    def is_blocking(self) -> bool:
        """Return True when this finding must fail validation/CI."""
        return self.severity == "error" and not self.baselined

    def to_dict(self) -> dict[str, Any]:
        """Serialize finding for JSON CLI and diagnostics payloads."""
        return {
            "rule_id": self.rule_id,
            "scope": self.scope,
            "severity": self.severity,
            "baselined": self.baselined,
            "message": self.message,
        }


@dataclass(frozen=True)
class BaselineEntry:
    """Single grandfathered ratchet-mode violation stored in `.dpf-baseline.json`."""

    rule_id: str
    scope: str
    message: str


@dataclass(frozen=True)
class PolicyBaseline:
    """Collection of grandfathered ratchet-mode violations."""

    entries: frozenset[BaselineEntry] = frozenset()

    def contains(self, violation: PolicyViolation) -> bool:
        """Return True when `violation` matches a grandfathered baseline entry."""
        return BaselineEntry(violation.rule_id, violation.scope, violation.message) in self.entries

    @classmethod
    def from_violations(cls, violations: Iterable[PolicyViolation]) -> PolicyBaseline:
        """Construct a baseline from an iterable of violations."""
        return cls(
            frozenset(BaselineEntry(v.rule_id, v.scope, v.message) for v in violations)
        )


def load_baseline(root: Path) -> PolicyBaseline:
    """Load `.dpf-baseline.json` from `root`, returning an empty baseline if absent."""
    baseline_path = root / BASELINE_FILENAME
    if not baseline_path.is_file():
        return PolicyBaseline()

    try:
        raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {baseline_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {baseline_path}")
    if raw.get("version") != BASELINE_VERSION:
        raise ValueError(
            f"Unsupported baseline version {raw.get('version')!r} in {baseline_path}; "
            f"expected {BASELINE_VERSION}"
        )
    raw_entries = raw.get("violations")
    if not isinstance(raw_entries, list):
        raise ValueError(f"Expected 'violations' list in {baseline_path}")

    entries: set[BaselineEntry] = set()
    for idx, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise ValueError(f"Invalid baseline entry #{idx} in {baseline_path}: expected object")
        rule_id = item.get("rule_id")
        scope = item.get("scope")
        message = item.get("message")
        if (
            not isinstance(rule_id, str)
            or not rule_id
            or not isinstance(scope, str)
            or not scope
            or not isinstance(message, str)
            or not message
        ):
            raise ValueError(
                f"Invalid baseline entry #{idx} in {baseline_path}: "
                "'rule_id', 'scope', and 'message' must be non-empty strings"
            )
        entries.add(BaselineEntry(rule_id=rule_id, scope=scope, message=message))

    return PolicyBaseline(frozenset(entries))


def write_baseline(root: Path, violations: Iterable[PolicyViolation]) -> Path:
    """Write deduplicated, sorted ratchet violations to `.dpf-baseline.json`."""
    baseline = PolicyBaseline.from_violations(violations)
    ordered = sorted(baseline.entries, key=lambda e: (e.rule_id, e.scope, e.message))
    payload = {
        "version": BASELINE_VERSION,
        "violations": [
            {"rule_id": e.rule_id, "scope": e.scope, "message": e.message} for e in ordered
        ],
    }
    baseline_path = root / BASELINE_FILENAME
    baseline_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return baseline_path


def blocking_violations(violations: Iterable[PolicyViolation]) -> list[PolicyViolation]:
    """Return only violations that block validation/CI."""
    return [v for v in violations if v.is_blocking]


def warning_violations(violations: Iterable[PolicyViolation]) -> list[PolicyViolation]:
    """Return non-blocking violations (warn mode or baselined ratchet)."""
    return [v for v in violations if not v.is_blocking]


class PolicyRule(Protocol):
    """Pluggable governance or fitness rule evaluated across the workspace."""

    name: str

    def check(
        self,
        platform: PlatformConfig,
        products: list[LoadedProduct],
    ) -> list[PolicyViolation]:
        """Evaluate policy/fitness checks across platform + discovered products."""


def _has_primary_key(pk: str | list[str] | None) -> bool:
    if isinstance(pk, str):
        return bool(pk.strip())
    if isinstance(pk, list):
        return bool(pk) and all(isinstance(col, str) and bool(col.strip()) for col in pk)
    return False


class CapabilityFitnessPolicyRule:
    """Manifest-level capability fitness checks (ingestion PK, custom sources, separation)."""

    name = "capability_fitness"

    def check(
        self,
        platform: PlatformConfig,
        products: list[LoadedProduct],
    ) -> list[PolicyViolation]:
        violations: list[PolicyViolation] = []
        policies = platform.policies
        for item in products:
            dp = item.manifest
            scope = dp.qualified_id
            caps = dp.capabilities

            if caps.ingestion is not None:
                for src in caps.ingestion.all_sources:
                    if (
                        policies.require_merge_primary_key
                        and src.write_disposition == "merge"
                        and not _has_primary_key(src.primary_key)
                    ):
                        violations.append(
                            PolicyViolation(
                                scope,
                                f"Ingestion source '{src.name}' uses writeDisposition 'merge' "
                                "and requires a non-empty primaryKey",
                                rule_id="require_merge_primary_key",
                            )
                        )
                    if not policies.allow_custom_ingestion and src.type == "custom":
                        violations.append(
                            PolicyViolation(
                                scope,
                                f"Custom ingestion source '{src.name}' is disallowed by platform "
                                "(allowCustomIngestion=false)",
                                rule_id="allow_custom_ingestion",
                            )
                        )

            if policies.enforce_consumer_separation and caps.ingestion is not None:
                consumer_caps = [
                    cap_name
                    for cap_name, cap in (("bi", caps.bi), ("api", caps.api))
                    if cap is not None
                ]
                if consumer_caps:
                    violations.append(
                        PolicyViolation(
                            scope,
                            f"Product combines 'ingestion' with consumer capability "
                            f"({', '.join(consumer_caps)}); platform enforces consumer separation "
                            "(split BI/API into a consumer product)",
                            rule_id="enforce_consumer_separation",
                        )
                    )

        return violations


def _build_consume_edges(products_by_id: dict[str, DataProduct]) -> dict[str, list[str]]:
    edges: dict[str, list[str]] = {}
    for scope, dp in products_by_id.items():
        deps: list[str] = []
        for ref in dp.consumes:
            upstream_id, _ = parse_consume_ref(ref)
            if (
                upstream_id in products_by_id
                and upstream_id != scope
                and upstream_id not in deps
            ):
                deps.append(upstream_id)
        edges[scope] = deps
    return edges


def _consume_depths(edges: dict[str, list[str]]) -> dict[str, int]:
    """Measure consumes chains over edges outside multi-node cycles."""
    # Tarjan's algorithm finishes strongly connected components upstream first.
    # Intra-component edges are ignored so depths are order-independent, and
    # multi-product cycle members are omitted from the returned map.
    indices: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    depths: dict[str, int] = {}
    cyclic_nodes: set[str] = set()

    def _visit(node: str) -> int:
        indices[node] = low = len(indices)
        stack.append(node)
        on_stack.add(node)
        for upstream in edges[node]:
            if upstream not in indices:
                low = min(low, _visit(upstream))
            elif upstream in on_stack:
                low = min(low, indices[upstream])

        if low == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            component_set = set(component)
            for member in component:
                depths[member] = max(
                    (depths[u] + 1 for u in edges[member] if u not in component_set),
                    default=0,
                )
            if len(component) > 1:
                cyclic_nodes.update(component)
        return low

    for scope in edges:
        if scope not in indices:
            _visit(scope)
    return {scope: depth for scope, depth in depths.items() if scope not in cyclic_nodes}


class MeshFitnessPolicyRule:
    """Workspace-level mesh topology fitness checks (e.g., max consumes chain depth)."""

    name = "mesh_fitness"

    def check(
        self,
        platform: PlatformConfig,
        products: list[LoadedProduct],
    ) -> list[PolicyViolation]:
        max_depth = platform.policies.max_consumes_depth
        if max_depth is None:
            return []

        products_by_id = {item.manifest.qualified_id: item.manifest for item in products}
        depths = _consume_depths(_build_consume_edges(products_by_id))

        violations: list[PolicyViolation] = []
        for item in products:
            scope = item.manifest.qualified_id
            depth = depths.get(scope)
            if depth is not None and depth > max_depth:
                violations.append(
                    PolicyViolation(
                        scope,
                        f"Consumes chain depth {depth} exceeds platform limit "
                        f"maxConsumesDepth={max_depth}",
                        rule_id="max_consumes_depth",
                    )
                )
        return violations


def _normalize_rule_id(rule: str) -> str:
    """Normalize camelCase/snake_case rule names into canonical lowercase snake_case."""
    return _CAMEL_TO_SNAKE_RE.sub("_", rule.strip()).lower()


def resolve_enforcement_mode(
    platform: PlatformConfig,
    rule_id: str,
    *,
    plugin_name: str | None = None,
) -> EnforcementMode | None:
    """Resolve explicit enforcement mode for `rule_id` (or fallback `plugin_name`)."""
    enforcement = platform.policies.enforcement
    if not enforcement:
        return None
    normalized_map = {_normalize_rule_id(k): v for k, v in enforcement.items()}
    for candidate in (rule_id, plugin_name):
        if not candidate:
            continue
        if candidate in enforcement:
            return enforcement[candidate]
        norm = _normalize_rule_id(candidate)
        if norm in normalized_map:
            return normalized_map[norm]
    return None


def _partition_waivers(
    platform: PlatformConfig,
    products: list[LoadedProduct],
    eval_date: date,
) -> tuple[list[tuple[str | None, PolicyWaiver]], list[PolicyViolation]]:
    """Split configured waivers into active `(scope, waiver)` pairs and expired-waiver errors."""
    active: list[tuple[str | None, PolicyWaiver]] = []
    expired_errors: list[PolicyViolation] = []

    def _record(waiver: PolicyWaiver, effective_scope: str | None, display_scope: str) -> None:
        if waiver.expires < eval_date:
            expired_errors.append(
                PolicyViolation(
                    display_scope,
                    f"Waiver for rule '{waiver.rule}' expired on {waiver.expires.isoformat()} "
                    f"(reason: {waiver.reason}); remove or renew the waiver",
                    rule_id=EXPIRED_WAIVER_RULE_ID,
                    severity="error",
                )
            )
            return
        active.append((effective_scope, waiver))

    for waiver in platform.waivers:
        eff_scope = None if waiver.scope in (None, "*") else waiver.scope
        _record(waiver, eff_scope, eff_scope or "platform")

    for item in products:
        dp_scope = item.manifest.qualified_id
        for waiver in item.manifest.waivers:
            _record(waiver, dp_scope, dp_scope)

    return active, expired_errors


def _is_waived(
    violation: PolicyViolation,
    plugin_name: str | None,
    active_waivers: list[tuple[str | None, PolicyWaiver]],
) -> bool:
    norm_rule = _normalize_rule_id(violation.rule_id)
    norm_plugin = _normalize_rule_id(plugin_name) if plugin_name else None
    for waiver_scope, waiver in active_waivers:
        if waiver_scope is not None and waiver_scope != violation.scope:
            continue
        norm_waiver = _normalize_rule_id(waiver.rule)
        if norm_waiver == norm_rule or (norm_plugin is not None and norm_waiver == norm_plugin):
            return True
    return False


def _collect_raw_violations(
    platform: PlatformConfig,
    products: list[LoadedProduct],
    *,
    policy_rules: list[PolicyRule] | None = None,
) -> list[tuple[PolicyViolation, str | None]]:
    """Collect raw `(violation, plugin_name)` pairs before waivers/enforcement tiers."""
    raw: list[tuple[PolicyViolation, str | None]] = []
    seen_ids: set[str] = set()
    products_by_id: dict[str, DataProduct] = {}
    for item in products:
        products_by_id.setdefault(item.manifest.qualified_id, item.manifest)

    for item in products:
        dp = item.manifest
        scope = dp.qualified_id

        if scope in seen_ids:
            raw.append(
                (
                    PolicyViolation(
                        scope, f"Duplicate product '{scope}'", rule_id="duplicate_product"
                    ),
                    None,
                )
            )
        seen_ids.add(scope)

        if platform.policies.require_owner and not dp.metadata.owner.strip():
            raw.append(
                (
                    PolicyViolation(
                        scope, "metadata.owner is required by platform", rule_id="require_owner"
                    ),
                    None,
                )
            )

        if platform.policies.require_domain_tag and not dp.metadata.tags:
            raw.append(
                (
                    PolicyViolation(
                        scope,
                        "At least one metadata.tags entry is required by platform",
                        rule_id="require_domain_tag",
                    ),
                    None,
                )
            )

        caps = dp.capabilities
        if caps.ingestion and caps.ingestion.provider not in platform.providers.ingestion.allowed:
            raw.append(
                (
                    PolicyViolation(
                        scope,
                        f"Ingestion provider '{caps.ingestion.provider}' not in allowed list "
                        f"{platform.providers.ingestion.allowed}",
                        rule_id="provider_allowlist",
                    ),
                    None,
                )
            )

        if (
            caps.transformation
            and caps.transformation.provider not in platform.providers.transformation.allowed
        ):
            raw.append(
                (
                    PolicyViolation(
                        scope,
                        f"Transformation provider '{caps.transformation.provider}' "
                        f"not in allowed list {platform.providers.transformation.allowed}",
                        rule_id="provider_allowlist",
                    ),
                    None,
                )
            )

        if caps.export and caps.export.provider not in platform.providers.export.allowed:
            raw.append(
                (
                    PolicyViolation(
                        scope,
                        f"Export provider '{caps.export.provider}' not in allowed list "
                        f"{platform.providers.export.allowed}",
                        rule_id="provider_allowlist",
                    ),
                    None,
                )
            )

        if caps.bi:
            if caps.bi.provider not in platform.providers.bi.allowed:
                raw.append(
                    (
                        PolicyViolation(
                            scope,
                            f"BI provider '{caps.bi.provider}' not in allowed list "
                            f"{platform.providers.bi.allowed}",
                            rule_id="provider_allowlist",
                        ),
                        None,
                    )
                )
            has_local_marts = caps.transformation is not None and bool(caps.transformation.marts)
            if not dp.consumes and not has_local_marts:
                raw.append(
                    (
                        PolicyViolation(
                            scope,
                            "BI capability requires at least one consumed mart in consumes or "
                            "local transformation.marts",
                            rule_id="bi_requires_mart",
                        ),
                        None,
                    )
                )

        if caps.api:
            if caps.api.provider not in platform.providers.api.allowed:
                raw.append(
                    (
                        PolicyViolation(
                            scope,
                            f"API provider '{caps.api.provider}' not in allowed list "
                            f"{platform.providers.api.allowed}",
                            rule_id="provider_allowlist",
                        ),
                        None,
                    )
                )
            has_local_marts = caps.transformation is not None and bool(caps.transformation.marts)
            if not dp.consumes and not has_local_marts:
                raw.append(
                    (
                        PolicyViolation(
                            scope,
                            "API capability requires at least one consumed mart in consumes or "
                            "local transformation.marts",
                            rule_id="api_requires_mart",
                        ),
                        None,
                    )
                )

        if caps.transformation and platform.policies.require_mart_contracts:
            if not caps.transformation.marts:
                raw.append(
                    (
                        PolicyViolation(
                            scope,
                            "At least one mart with a contract is required",
                            rule_id="require_mart_contracts",
                        ),
                        None,
                    )
                )
            for mart in caps.transformation.marts:
                if not mart.contract.unique_key and not mart.contract.not_null:
                    raw.append(
                        (
                            PolicyViolation(
                                scope,
                                f"Mart '{mart.name}' must declare uniqueKey or notNull in contract",
                                rule_id="require_mart_contracts",
                            ),
                            None,
                        )
                    )

        if caps.export:
            declared_marts = (
                {m.name for m in caps.transformation.marts} if caps.transformation else set()
            )
            allowed_dests = platform.policies.allowed_export_destinations
            for target in caps.export.targets:
                if caps.transformation and target.from_mart not in declared_marts:
                    raw.append(
                        (
                            PolicyViolation(
                                scope,
                                f"Export target '{target.name}' references unknown mart "
                                f"'{target.from_mart}'",
                                rule_id="export_mart_exists",
                            ),
                            None,
                        )
                    )
                if allowed_dests is not None and target.destination not in allowed_dests:
                    raw.append(
                        (
                            PolicyViolation(
                                scope,
                                f"Export destination '{target.destination}' not in allowed "
                                f"destinations {allowed_dests}",
                                rule_id="allowed_export_destinations",
                            ),
                            None,
                        )
                    )

        for ref in dp.consumes:
            upstream_id, mart_name = parse_consume_ref(ref)
            if upstream_id == scope:
                raw.append(
                    (
                        PolicyViolation(
                            scope,
                            f"Product cannot consume itself ('{ref}')",
                            rule_id="consumes_self",
                        ),
                        None,
                    )
                )
                continue
            upstream = products_by_id.get(upstream_id)
            if upstream is None:
                raw.append(
                    (
                        PolicyViolation(
                            scope,
                            f"Consumed product '{upstream_id}' in '{ref}' does not exist",
                            rule_id="consumes_target_exists",
                        ),
                        None,
                    )
                )
                continue
            upstream_marts = (
                {m.name for m in upstream.capabilities.transformation.marts}
                if upstream.capabilities.transformation
                else set()
            )
            if mart_name not in upstream_marts:
                raw.append(
                    (
                        PolicyViolation(
                            scope,
                            f"Consumed mart '{ref}' not found in '{upstream_id}'",
                            rule_id="consumes_mart_exists",
                        ),
                        None,
                    )
                )

    for cycle_violation in _detect_consume_cycles(products_by_id):
        raw.append((cycle_violation, None))

    rules = policy_rules if policy_rules is not None else load_policy_rules()
    for rule in rules:
        for plugin_violation in rule.check(platform, products):
            resolved_violation = (
                plugin_violation
                if plugin_violation.rule_id
                else replace(plugin_violation, rule_id=rule.name)
            )
            raw.append((resolved_violation, rule.name))
    return raw


def _evaluate_non_waived(
    platform: PlatformConfig,
    products: list[LoadedProduct],
    *,
    policy_rules: list[PolicyRule] | None = None,
    today: date | None = None,
) -> tuple[list[tuple[PolicyViolation, str | None]], list[PolicyViolation]]:
    eval_date = today or date.today()
    raw_items = _collect_raw_violations(platform, products, policy_rules=policy_rules)
    active_waivers, expired_waiver_violations = _partition_waivers(
        platform, products, eval_date
    )
    non_waived = [
        (violation, plugin_name)
        for violation, plugin_name in raw_items
        if not _is_waived(violation, plugin_name, active_waivers)
    ]
    return non_waived, expired_waiver_violations


def collect_ratchet_violations(
    platform: PlatformConfig,
    products: list[LoadedProduct],
    *,
    policy_rules: list[PolicyRule] | None = None,
    today: date | None = None,
) -> list[PolicyViolation]:
    """Return active (non-waived) violations configured with `ratchet` enforcement mode."""
    non_waived, _ = _evaluate_non_waived(
        platform, products, policy_rules=policy_rules, today=today
    )
    return [
        PolicyViolation(
            v.scope,
            v.message,
            rule_id=v.rule_id,
            severity="error",
            baselined=False,
        )
        for v, plugin_name in non_waived
        if resolve_enforcement_mode(platform, v.rule_id, plugin_name=plugin_name) == "ratchet"
    ]


def validate_workspace(
    platform: PlatformConfig,
    products: list[LoadedProduct],
    *,
    policy_rules: list[PolicyRule] | None = None,
    root: Path | None = None,
    baseline: PolicyBaseline | None = None,
    today: date | None = None,
) -> list[PolicyViolation]:
    """Validate platform policies, provider allow-lists, and cross-capability contracts."""
    non_waived, expired_waiver_violations = _evaluate_non_waived(
        platform, products, policy_rules=policy_rules, today=today
    )
    active_baseline = (
        baseline
        if baseline is not None
        else (load_baseline(root) if root is not None else PolicyBaseline())
    )

    violations: list[PolicyViolation] = []
    for violation, plugin_name in non_waived:
        mode = resolve_enforcement_mode(platform, violation.rule_id, plugin_name=plugin_name)
        if mode == "warn":
            violations.append(
                PolicyViolation(
                    violation.scope,
                    violation.message,
                    rule_id=violation.rule_id,
                    severity="warn",
                    baselined=False,
                )
            )
        elif mode == "ratchet":
            is_baselined = active_baseline.contains(violation)
            violations.append(
                PolicyViolation(
                    violation.scope,
                    violation.message,
                    rule_id=violation.rule_id,
                    severity="warn" if is_baselined else "error",
                    baselined=is_baselined,
                )
            )
        elif mode == "error":
            violations.append(
                PolicyViolation(
                    violation.scope,
                    violation.message,
                    rule_id=violation.rule_id,
                    severity="error",
                    baselined=False,
                )
            )
        else:
            violations.append(
                PolicyViolation(
                    violation.scope,
                    violation.message,
                    rule_id=violation.rule_id,
                    severity=violation.severity,
                    baselined=False,
                )
            )

    violations.extend(expired_waiver_violations)
    return violations


def _detect_consume_cycles(products_by_id: dict[str, DataProduct]) -> list[PolicyViolation]:
    """Detect circular consumes dependencies between products."""
    edges = _build_consume_edges(products_by_id)

    state: dict[str, int] = {}
    stack: list[str] = []
    reported_cycles: set[frozenset[str]] = set()
    violations: list[PolicyViolation] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in edges.get(node, []):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 0:
                _dfs(nxt)
            elif nxt_state == 1:
                idx = stack.index(nxt)
                cycle = [*stack[idx:], nxt]
                key = frozenset(cycle)
                if key not in reported_cycles:
                    reported_cycles.add(key)
                    violations.append(
                        PolicyViolation(
                            cycle[0],
                            f"Circular consumes dependency detected: {' -> '.join(cycle)}",
                            rule_id="consumes_cycle",
                        )
                    )
        stack.pop()
        state[node] = 2

    for scope in sorted(products_by_id):
        if state.get(scope, 0) == 0:
            _dfs(scope)

    return violations
