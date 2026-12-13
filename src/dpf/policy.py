"""Platform policy and cross-capability contract validation."""

from __future__ import annotations

from dataclasses import dataclass

from dpf.models import DataProduct, LoadedProduct, PlatformConfig, parse_consume_ref


@dataclass(frozen=True)
class PolicyViolation:
    """Single validation or policy failure."""

    scope: str
    message: str


def validate_workspace(
    platform: PlatformConfig,
    products: list[LoadedProduct],
) -> list[PolicyViolation]:
    """Validate platform policies, provider allow-lists, and cross-capability contracts."""
    violations: list[PolicyViolation] = []
    seen_ids: set[str] = set()
    products_by_id: dict[str, DataProduct] = {}
    for item in products:
        products_by_id.setdefault(item.manifest.qualified_id, item.manifest)

    for item in products:
        dp = item.manifest
        scope = dp.qualified_id

        if scope in seen_ids:
            violations.append(PolicyViolation(scope, f"Duplicate product '{scope}'"))
        seen_ids.add(scope)

        if platform.policies.require_owner and not dp.metadata.owner.strip():
            violations.append(PolicyViolation(scope, "metadata.owner is required by platform"))

        if platform.policies.require_domain_tag and not dp.metadata.tags:
            violations.append(
                PolicyViolation(scope, "At least one metadata.tags entry is required by platform")
            )

        caps = dp.capabilities
        if caps.ingestion and caps.ingestion.provider not in platform.providers.ingestion.allowed:
            violations.append(
                PolicyViolation(
                    scope,
                    f"Ingestion provider '{caps.ingestion.provider}' not in allowed list "
                    f"{platform.providers.ingestion.allowed}",
                )
            )

        if (
            caps.transformation
            and caps.transformation.provider not in platform.providers.transformation.allowed
        ):
            violations.append(
                PolicyViolation(
                    scope,
                    f"Transformation provider '{caps.transformation.provider}' not in allowed list "
                    f"{platform.providers.transformation.allowed}",
                )
            )

        if caps.export and caps.export.provider not in platform.providers.export.allowed:
            violations.append(
                PolicyViolation(
                    scope,
                    f"Export provider '{caps.export.provider}' not in allowed list "
                    f"{platform.providers.export.allowed}",
                )
            )

        if caps.bi:
            if caps.bi.provider not in platform.providers.bi.allowed:
                violations.append(
                    PolicyViolation(
                        scope,
                        f"BI provider '{caps.bi.provider}' not in allowed list "
                        f"{platform.providers.bi.allowed}",
                    )
                )
            has_local_marts = caps.transformation is not None and bool(caps.transformation.marts)
            if not dp.consumes and not has_local_marts:
                violations.append(
                    PolicyViolation(
                        scope,
                        "BI capability requires at least one consumed mart in consumes or "
                        "local transformation.marts",
                    )
                )

        if caps.api:
            if caps.api.provider not in platform.providers.api.allowed:
                violations.append(
                    PolicyViolation(
                        scope,
                        f"API provider '{caps.api.provider}' not in allowed list "
                        f"{platform.providers.api.allowed}",
                    )
                )
            has_local_marts = caps.transformation is not None and bool(caps.transformation.marts)
            if not dp.consumes and not has_local_marts:
                violations.append(
                    PolicyViolation(
                        scope,
                        "API capability requires at least one consumed mart in consumes or "
                        "local transformation.marts",
                    )
                )

        if caps.transformation and platform.policies.require_mart_contracts:
            if not caps.transformation.marts:
                violations.append(
                    PolicyViolation(scope, "At least one mart with a contract is required")
                )
            for mart in caps.transformation.marts:
                if not mart.contract.unique_key and not mart.contract.not_null:
                    violations.append(
                        PolicyViolation(
                            scope,
                            f"Mart '{mart.name}' must declare uniqueKey or notNull in contract",
                        )
                    )

        if caps.export:
            declared_marts = (
                {m.name for m in caps.transformation.marts} if caps.transformation else set()
            )
            allowed_dests = platform.policies.allowed_export_destinations
            for target in caps.export.targets:
                if caps.transformation and target.from_mart not in declared_marts:
                    violations.append(
                        PolicyViolation(
                            scope,
                            f"Export target '{target.name}' references unknown mart "
                            f"'{target.from_mart}'",
                        )
                    )
                if allowed_dests is not None and target.destination not in allowed_dests:
                    violations.append(
                        PolicyViolation(
                            scope,
                            f"Export destination '{target.destination}' not in allowed "
                            f"destinations {allowed_dests}",
                        )
                    )

        for ref in dp.consumes:
            upstream_id, mart_name = parse_consume_ref(ref)
            if upstream_id == scope:
                violations.append(
                    PolicyViolation(scope, f"Product cannot consume itself ('{ref}')")
                )
                continue
            upstream = products_by_id.get(upstream_id)
            if upstream is None:
                violations.append(
                    PolicyViolation(
                        scope, f"Consumed product '{upstream_id}' in '{ref}' does not exist"
                    )
                )
                continue
            upstream_marts = (
                {m.name for m in upstream.capabilities.transformation.marts}
                if upstream.capabilities.transformation
                else set()
            )
            if mart_name not in upstream_marts:
                violations.append(
                    PolicyViolation(
                        scope, f"Consumed mart '{ref}' not found in '{upstream_id}'"
                    )
                )

    violations.extend(_detect_consume_cycles(products_by_id))
    return violations


def _detect_consume_cycles(products_by_id: dict[str, DataProduct]) -> list[PolicyViolation]:
    """Detect circular consumes dependencies between products."""
    edges: dict[str, list[str]] = {}
    for scope, dp in products_by_id.items():
        deps: list[str] = []
        for ref in dp.consumes:
            upstream_id, _ = parse_consume_ref(ref)
            if upstream_id in products_by_id and upstream_id != scope and upstream_id not in deps:
                deps.append(upstream_id)
        edges[scope] = deps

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
                        )
                    )
        stack.pop()
        state[node] = 2

    for scope in sorted(products_by_id):
        if state.get(scope, 0) == 0:
            _dfs(scope)

    return violations
