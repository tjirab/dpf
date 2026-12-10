"""BI / consumption capability providers (dpf.providers.bi)."""

from __future__ import annotations

from dpf.ir import ExposedMart, FileOwnership, FileSpec, ProductIR
from dpf.models import PlatformConfig
from dpf.templates import render_template

_BI_DEPS = ["streamlit>=1.40.0", "duckdb>=1.3.2,<2.0"]


def _collect_bi_marts(product_ir: ProductIR) -> list[ExposedMart]:
    marts: list[ExposedMart] = []
    seen: set[tuple[str, str]] = set()
    for mart in [*product_ir.consumed_marts, *product_ir.exposed_marts]:
        key = (mart.schema_name, mart.name)
        if key not in seen:
            seen.add(key)
            marts.append(mart)
    return marts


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

        marts = _collect_bi_marts(product_ir)
        mart_entries = [
            (
                f"{mart.schema_name}.{mart.name}",
                repr(
                    {
                        "id": f"{mart.schema_name}.{mart.name}",
                        "schema": mart.schema_name,
                        "name": mart.name,
                        "columns": list(mart.columns.keys()),
                        "unique_key": mart.unique_key,
                        "not_null": mart.not_null,
                        "local_duckdb": (
                            f"{mart.product_path}/local_data/warehouse.duckdb"
                            if mart.product_path
                            else f"{base.as_posix()}/local_data/warehouse.duckdb"
                        ),
                    }
                ),
            )
            for mart in marts
        ]
        app_title = bi.title or f"{dp.qualified_id} Dashboard"

        return [
            FileSpec(
                relative_path=base / "bi" / "dpf_marts.py",
                content=render_template(
                    "bi/dpf_marts.py.j2",
                    qualified_id=dp.qualified_id,
                    prod_engine=platform.defaults.prod_engine,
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
