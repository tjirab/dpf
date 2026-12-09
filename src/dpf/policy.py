"""Platform policy and cross-capability contract validation."""

from __future__ import annotations

from dataclasses import dataclass

from dpf.models import LoadedProduct, PlatformConfig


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

    return violations
