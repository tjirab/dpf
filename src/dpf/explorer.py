"""Deterministic catalog builder, lineage graph queries, and HTML explorer."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from dpf.ir import FileOwnership, FileSpec, WorkspaceIR
from dpf.models import (
    discover_products,
    load_platform_config,
    parse_consume_ref,
    resolve_products_root,
)
from dpf.synthesizer import render_file_content
from dpf.templates import render_template


def build_catalog_payload(workspace_ir: WorkspaceIR) -> dict[str, Any]:
    """Build deterministic catalog & lineage payload from WorkspaceIR."""
    products_payload: list[dict[str, Any]] = []
    lineage_edges: list[dict[str, str]] = []

    for product in workspace_ir.products:
        dp = product.manifest
        caps = dp.capabilities
        cap_names = [
            name
            for name, enabled in (
                ("ingestion", caps.ingestion is not None),
                ("transformation", caps.transformation is not None),
                ("export", caps.export is not None),
                ("bi", caps.bi is not None),
                ("api", caps.api is not None),
            )
            if enabled
        ]
        datasets = [
            {
                "schema": ds.schema_name,
                "tables": list(ds.table_names),
                "columns": {t: dict(ds.table_columns.get(t, {})) for t in ds.table_names},
            }
            for ds in product.exposed_datasets
        ]
        marts = [
            {
                "schema": m.schema_name,
                "name": m.name,
                "unique_key": list(m.unique_key),
                "not_null": list(m.not_null),
            }
            for m in product.exposed_marts
        ]
        export_targets = (
            [
                {
                    "name": t.name,
                    "from_mart": t.from_mart,
                    "destination": t.destination,
                    "format": t.format,
                }
                for t in caps.export.targets
            ]
            if caps.export is not None
            else []
        )
        products_payload.append(
            {
                "id": dp.qualified_id,
                "domain": dp.metadata.domain,
                "name": dp.metadata.name,
                "path": product.product_path.as_posix(),
                "owner": dp.metadata.owner,
                "tags": list(dp.metadata.tags),
                "managed": dp.managed,
                "capabilities": cap_names,
                "consumes": list(dp.consumes),
                "datasets": datasets,
                "marts": marts,
                "export_targets": export_targets,
                "bi_port": caps.bi.port if caps.bi is not None else None,
                "api_port": caps.api.port if caps.api is not None else None,
            }
        )
        for ref in dp.consumes:
            upstream_id, mart_name = parse_consume_ref(ref)
            lineage_edges.append(
                {
                    "from": upstream_id,
                    "to": dp.qualified_id,
                    "mart": mart_name,
                }
            )

    return {
        "platform": {
            "name": workspace_ir.platform.metadata.name,
            "prod_engine": workspace_ir.platform.defaults.prod_engine,
        },
        "products": products_payload,
        "lineage": lineage_edges,
    }


def render_catalog_html_from_payload(payload: dict[str, Any]) -> str:
    """Render deterministic self-contained interactive catalog HTML from payload."""
    catalog_json = json.dumps(payload, sort_keys=False).replace("</", "<\\/")
    return render_template(
        "workspace/catalog_index.html.j2",
        platform_name=payload["platform"]["name"],
        prod_engine=payload["platform"]["prod_engine"],
        catalog_json=catalog_json,
    )


def _collect_reachable_edges(
    edges: list[dict[str, str]],
    start_id: str,
    *,
    direction: str,
) -> tuple[list[str], list[dict[str, str]]]:
    visited_nodes: set[str] = {start_id}
    collected_nodes: set[str] = set()
    collected_edges: list[dict[str, str]] = []
    queue: deque[str] = deque([start_id])

    while queue:
        current = queue.popleft()
        for edge in edges:
            match_key = edge["to"] if direction == "upstream" else edge["from"]
            next_key = edge["from"] if direction == "upstream" else edge["to"]
            if match_key != current:
                continue
            collected_edges.append(edge)
            if next_key not in visited_nodes:
                visited_nodes.add(next_key)
                collected_nodes.add(next_key)
                queue.append(next_key)

    return sorted(collected_nodes), collected_edges


def build_lineage_view(root: Path, product_id: str | None = None) -> dict[str, Any]:
    """Compute workspace-wide or single-product lineage & blast-radius view."""
    from dpf.engine import resolve_workspace

    platform = load_platform_config(root)
    products = discover_products(root)
    wir, _ = resolve_workspace(platform, products, root=root)
    payload = build_catalog_payload(wir)

    if product_id is None:
        return {
            "platform": payload["platform"],
            "product": None,
            "products": payload["products"],
            "edges": payload["lineage"],
        }

    target = next((p for p in payload["products"] if p["id"] == product_id), None)
    if target is None:
        raise FileNotFoundError(
            f"Data product '{product_id}' not found under "
            f"{resolve_products_root(root, platform.defaults.products_dir)}"
        )

    up_nodes, up_edges = _collect_reachable_edges(
        payload["lineage"], product_id, direction="upstream"
    )
    down_nodes, down_edges = _collect_reachable_edges(
        payload["lineage"], product_id, direction="downstream"
    )
    return {
        "platform": payload["platform"],
        "product": target,
        "upstream_products": up_nodes,
        "upstream_edges": up_edges,
        "downstream_products": down_nodes,
        "downstream_edges": down_edges,
    }


def generate_explorer_html(root: Path, out_path: Path | None = None) -> Path:
    """Write deterministic interactive HTML explorer and return its path."""
    from dpf.engine import resolve_workspace

    platform = load_platform_config(root)
    products = discover_products(root)
    wir, _ = resolve_workspace(platform, products, root=root)
    payload = build_catalog_payload(wir)
    html_body = render_catalog_html_from_payload(payload)

    catalog_default = root / "catalog" / "index.html"
    fallback_default = root / ".dpf" / "explorer.html"
    target = (
        out_path
        if out_path is not None
        else (catalog_default if platform.policies.generate_catalog else fallback_default)
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    if platform.policies.generate_catalog and target.resolve() == catalog_default.resolve():
        content = render_file_content(
            FileSpec(Path("catalog/index.html"), html_body, FileOwnership.MANAGED)
        )
    else:
        content = html_body
    target.write_text(content, encoding="utf-8")
    return target


def serve_explorer_directory(
    directory: Path,
    *,
    port: int = 8765,
    on_ready: Callable[[str], None] | None = None,
) -> None:
    """Serve the generated explorer HTML directory over localhost HTTP."""
    handler = partial(SimpleHTTPRequestHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    if on_ready is not None:
        on_ready(url)
    try:
        server.serve_forever()
    finally:
        server.server_close()
