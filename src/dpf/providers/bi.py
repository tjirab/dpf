"""BI / consumption capability providers (dpf.providers.bi)."""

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

_BI_DEPS = ["streamlit>=1.40.0", "duckdb>=1.3.2,<2.0"]


class StreamlitBiProvider:
    """Resolves `capabilities.bi` using Streamlit pre-wired to consumed/local marts."""

    name = "streamlit"

    def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
        bi = product_ir.manifest.capabilities.bi
        if bi is None or bi.provider != self.name:
            return []

        dp = product_ir.manifest
        base = product_ir.product_path
        for dep in _BI_DEPS:
            if dep not in product_ir.dependencies:
                product_ir.dependencies.append(dep)
        for secret_dep in secret_provider_dependencies(platform.defaults.secret_provider):
            if secret_dep not in product_ir.prod_dependencies:
                product_ir.prod_dependencies.append(secret_dep)

        marts = collect_serving_marts(product_ir)
        mart_entries = build_mart_registry_entries(marts, base)
        app_title = bi.title or f"{dp.qualified_id} Dashboard"

        return [
            FileSpec(
                relative_path=base / "bi" / "dpf_marts.py",
                content=render_template(
                    "bi/dpf_marts.py.j2",
                    qualified_id=dp.qualified_id,
                    prod_engine=platform.defaults.prod_engine,
                    prod_auth=platform.defaults.prod_auth,
                    secret_provider=platform.defaults.secret_provider,
                    marts=mart_entries,
                    port=bi.port,
                ),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / "bi" / "app.py",
                content=render_template(
                    "bi/streamlit_app.py.j2",
                    app_title=app_title,
                    qualified_id=dp.qualified_id,
                ),
                ownership=FileOwnership.SCAFFOLD,
            ),
        ]
