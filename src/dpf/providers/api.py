"""API serving capability providers (dpf.providers.api)."""

from __future__ import annotations

from dpf.ir import (
    FileOwnership,
    FileSpec,
    ProductIR,
    build_mart_registry_entries,
    collect_serving_marts,
)
from dpf.models import PlatformConfig
from dpf.providers.dlt import secret_provider_dependencies
from dpf.templates import render_template

_API_DEPS = ["fastapi>=0.115.0", "uvicorn>=0.32.0", "duckdb>=1.3.2,<2.0"]


class FastApiProvider:
    """Resolves `capabilities.api` using FastAPI pre-wired to consumed/local marts."""

    name = "fastapi"

    def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
        api = product_ir.manifest.capabilities.api
        if api is None or api.provider != self.name:
            return []

        dp = product_ir.manifest
        base = product_ir.product_path
        for dep in _API_DEPS:
            if dep not in product_ir.dependencies:
                product_ir.dependencies.append(dep)
        for secret_dep in secret_provider_dependencies(platform.defaults.secret_provider):
            if secret_dep not in product_ir.prod_dependencies:
                product_ir.prod_dependencies.append(secret_dep)

        marts = collect_serving_marts(product_ir)
        mart_entries = build_mart_registry_entries(marts, base)
        app_title = api.title or f"{dp.qualified_id} API"

        return [
            FileSpec(
                relative_path=base / "api" / "dpf_marts.py",
                content=render_template(
                    "api/dpf_marts.py.j2",
                    qualified_id=dp.qualified_id,
                    prod_engine=platform.defaults.prod_engine,
                    prod_auth=platform.defaults.prod_auth,
                    secret_provider=platform.defaults.secret_provider,
                    marts=mart_entries,
                    port=api.port,
                ),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / "api" / "main.py",
                content=render_template(
                    "api/main.py.j2",
                    app_title=app_title,
                    qualified_id=dp.qualified_id,
                ),
                ownership=FileOwnership.SCAFFOLD,
            ),
        ]
