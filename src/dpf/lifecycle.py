"""Lifecycle manifest mutations with comment-preserving YAML round-tripping."""

from __future__ import annotations

import difflib
import io
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from dpf.models import (
    DataProduct,
    LoadedProduct,
    PlatformConfig,
    discover_products,
    load_platform_config,
    parse_consume_ref,
    resolve_products_root,
)
from dpf.policy import PolicyViolation, blocking_violations, validate_workspace
from dpf.synthesizer import _IGNORED_SCAN_DIRS, _read_managed_header
from dpf.ux import EXIT_RUNTIME_ERROR, EXIT_VALIDATION_ERROR

CAPABILITY_NAMES: tuple[str, ...] = ("ingestion", "transformation", "export", "bi", "api")

_CAPABILITY_DIRS: dict[str, str] = {
    "ingestion": "ingest",
    "transformation": "transform",
    "export": "export",
    "bi": "bi",
    "api": "api",
}


class LifecycleError(Exception):
    """Structured error raised when a product lifecycle mutation cannot proceed."""

    def __init__(
        self,
        message: str,
        *,
        violations: list[PolicyViolation] | None = None,
        hint: str = "",
        exit_code: int = EXIT_VALIDATION_ERROR,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.violations = list(violations or [])
        self.hint = hint
        self.exit_code = exit_code


@dataclass(frozen=True)
class MutationResult:
    """Result of applying (or dry-running) a product lifecycle mutation."""

    product_id: str
    manifest_path: Path
    action: str
    summary: str
    dry_run: bool
    leftover_user_files: list[Path]
    manifest_diff: str
    candidate_products: list[LoadedProduct]
    platform: PlatformConfig
    details: dict[str, Any] = field(default_factory=dict)


def _create_ruamel_yaml() -> Any:
    from ruamel.yaml import YAML

    yml = YAML(typ="rt")
    yml.preserve_quotes = True
    yml.indent(mapping=2, sequence=4, offset=2)
    return yml


def load_manifest_roundtrip(manifest_path: Path) -> Any:
    """Load a YAML mapping while preserving comments and key ordering."""
    from ruamel.yaml import YAMLError

    yml = _create_ruamel_yaml()
    try:
        data = yml.load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, YAMLError) as exc:
        raise LifecycleError(
            f"Failed to parse {manifest_path}: {exc}",
            exit_code=EXIT_RUNTIME_ERROR,
        ) from exc
    if not isinstance(data, dict):
        raise LifecycleError(
            f"Expected YAML mapping in {manifest_path}",
            exit_code=EXIT_RUNTIME_ERROR,
        )
    return data


def dump_manifest_roundtrip(data: Any) -> str:
    """Serialize a round-trip YAML structure back to text, preserving comments."""
    yml = _create_ruamel_yaml()
    buf = io.StringIO()
    yml.dump(data, buf)
    return buf.getvalue()


def discover_available_upstream_marts(
    products: list[LoadedProduct],
    *,
    exclude_product_id: str | None = None,
) -> list[str]:
    """Return sorted '<domain>/<name>.<mart>' references across workspace products."""
    refs: list[str] = []
    for item in products:
        qid = item.manifest.qualified_id
        if exclude_product_id is not None and qid == exclude_product_id:
            continue
        transform = item.manifest.capabilities.transformation
        if transform is None:
            continue
        for mart in transform.marts:
            refs.append(f"{qid}.{mart.name}")
    return sorted(refs)


def build_source_dict(
    name: str,
    *,
    source_type: str = "custom",
    resources: list[str] | None = None,
    write_disposition: str = "merge",
    primary_key: str | list[str] | None = "id",
) -> dict[str, Any]:
    """Build a canonical ingestion source dictionary."""
    return {
        "type": source_type,
        "name": name,
        "resources": list(resources or [name]),
        "writeDisposition": write_disposition,
        "primaryKey": primary_key,
    }


def build_ingestion_dict(
    *,
    provider: str = "dlt",
    source_type: str = "custom",
    source_name: str,
    resources: list[str],
    write_disposition: str = "merge",
    primary_key: str | list[str] | None = "id",
    schedule: str | None = "0 * * * *",
) -> dict[str, Any]:
    """Build a canonical `capabilities.ingestion` dictionary."""
    cfg: dict[str, Any] = {
        "provider": provider,
        "source": build_source_dict(
            source_name,
            source_type=source_type,
            resources=resources,
            write_disposition=write_disposition,
            primary_key=primary_key,
        ),
    }
    if schedule:
        cfg["schedule"] = schedule
    return cfg


def build_mart_dict(
    name: str,
    *,
    unique_key: list[str] | None = None,
    not_null: list[str] | None = None,
) -> dict[str, Any]:
    """Build a canonical transformation mart spec dictionary."""
    u_keys = list(unique_key) if unique_key is not None else []
    n_null = list(not_null) if not_null is not None else []
    if not u_keys and not n_null:
        u_keys = ["id"]
        n_null = ["id"]
    return {
        "name": name,
        "contract": {
            "uniqueKey": u_keys,
            "notNull": n_null,
        },
    }


def build_transformation_dict(
    *,
    provider: str,
    dialect: str = "duckdb",
    marts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a canonical `capabilities.transformation` dictionary."""
    cfg: dict[str, Any] = {"provider": provider}
    if provider == "sqlmesh":
        cfg["dialect"] = dialect
    cfg["marts"] = marts
    return cfg


def build_export_target_dict(
    name: str,
    *,
    from_mart: str,
    destination: str = "filesystem",
    fmt: str = "parquet",
    endpoint_env: str | None = None,
) -> dict[str, Any]:
    """Build a canonical export target dictionary."""
    target: dict[str, Any] = {
        "name": name,
        "fromMart": from_mart,
        "destination": destination,
        "format": fmt,
    }
    if endpoint_env:
        target["endpointEnv"] = endpoint_env
    return target


def build_export_dict(
    *,
    provider: str = "dlt",
    targets: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a canonical `capabilities.export` dictionary."""
    return {
        "provider": provider,
        "targets": targets,
    }


def build_bi_dict(
    *,
    provider: str = "streamlit",
    title: str | None = None,
    port: int = 8501,
) -> dict[str, Any]:
    """Build a canonical `capabilities.bi` dictionary."""
    cfg: dict[str, Any] = {"provider": provider}
    if title:
        cfg["title"] = title
    cfg["port"] = port
    return cfg


def build_api_dict(
    *,
    provider: str = "fastapi",
    title: str | None = None,
    port: int = 8000,
) -> dict[str, Any]:
    """Build a canonical `capabilities.api` dictionary."""
    cfg: dict[str, Any] = {"provider": provider}
    if title:
        cfg["title"] = title
    cfg["port"] = port
    return cfg


def _find_leftover_user_files(root: Path, directory: Path) -> list[Path]:
    """Collect non-managed user-owned files under `directory` without modifying them."""
    if not directory.is_dir():
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(directory, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        rel_dir = current_dir.relative_to(root)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _IGNORED_SCAN_DIRS
            and not (rel_dir.name == ".dlt" and d == "pipelines")
            and not (current_dir / d).is_symlink()
        )
        for filename in sorted(filenames):
            if filename == "data-product.yaml":
                continue
            file_path = current_dir / filename
            if file_path.is_symlink():
                continue
            if _read_managed_header(file_path) is None:
                found.append(file_path.relative_to(root))
    return sorted(found)


def _collect_existing_user_paths(root: Path, candidates: list[Path]) -> list[Path]:
    """Return relative paths for existing regular user-owned files among candidates."""
    out: list[Path] = []
    for file_path in candidates:
        if file_path.is_file() and not file_path.is_symlink():
            if _read_managed_header(file_path) is None:
                out.append(file_path.relative_to(root))
    return sorted(set(out))


def load_workspace_and_product(
    root: Path,
    product_id: str,
    *,
    require_managed: bool = True,
) -> tuple[PlatformConfig, list[LoadedProduct], LoadedProduct, Any]:
    try:
        platform = load_platform_config(root)
        products = discover_products(root)
    except (FileNotFoundError, ValueError) as exc:
        raise LifecycleError(str(exc), exit_code=EXIT_RUNTIME_ERROR) from exc

    item = next((p for p in products if p.manifest.qualified_id == product_id), None)
    if item is None:
        raise LifecycleError(
            f"Data product '{product_id}' not found under "
            f"{resolve_products_root(root, platform.defaults.products_dir)}",
            hint="Run `dpf status` to list available data products.",
            exit_code=EXIT_RUNTIME_ERROR,
        )

    if require_managed and not item.manifest.managed:
        raise LifecycleError(
            f"Data product '{product_id}' is ejected (managed: false) and cannot be modified "
            "via lifecycle CLI commands.",
            hint=(
                "Edit data-product.yaml manually or set managed: true to re-enable dpf management."
            ),
        )

    manifest_file = root / item.path / "data-product.yaml"
    raw = load_manifest_roundtrip(manifest_file)
    return platform, products, item, raw


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"])
        msg = err["msg"]
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)


def _validate_and_commit(
    root: Path,
    platform: PlatformConfig,
    products: list[LoadedProduct],
    item: LoadedProduct,
    raw: Any,
    *,
    action: str,
    summary: str,
    dry_run: bool,
    leftover_files: list[Path] | None = None,
    details: dict[str, Any] | None = None,
) -> MutationResult:
    try:
        new_manifest = DataProduct.model_validate(raw)
    except ValidationError as exc:
        raise LifecycleError(
            f"Manifest validation failed: {_format_validation_error(exc)}",
            hint="Check the capability options or run `dpf check`.",
        ) from exc

    candidate_products = [
        LoadedProduct(manifest=new_manifest, path=item.path)
        if p.manifest.qualified_id == item.manifest.qualified_id
        else p
        for p in products
    ]
    try:
        violations = blocking_violations(
            validate_workspace(platform, candidate_products, root=root)
        )
    except ValueError as exc:
        raise LifecycleError(str(exc), exit_code=EXIT_RUNTIME_ERROR) from exc
    if violations:
        raise LifecycleError(
            "Policy validation failed",
            violations=violations,
            hint="Adjust the requested change or platform.yaml policies.",
        )

    manifest_rel = item.path / "data-product.yaml"
    manifest_abs = root / manifest_rel
    existing_text = manifest_abs.read_text(encoding="utf-8")
    rendered = dump_manifest_roundtrip(raw)
    diff_text = "".join(
        difflib.unified_diff(
            existing_text.splitlines(keepends=True),
            rendered.splitlines(keepends=True),
            fromfile=f"a/{manifest_rel.as_posix()}",
            tofile=f"b/{manifest_rel.as_posix()}",
        )
    )

    if not dry_run:
        manifest_abs.write_text(rendered, encoding="utf-8")

    return MutationResult(
        product_id=item.manifest.qualified_id,
        manifest_path=manifest_rel,
        action=action,
        summary=summary,
        dry_run=dry_run,
        leftover_user_files=sorted(set(leftover_files or [])),
        manifest_diff=diff_text,
        candidate_products=candidate_products,
        platform=platform,
        details=dict(details or {}),
    )


def _ensure_valid_capability(capability: str) -> None:
    if capability not in CAPABILITY_NAMES:
        raise LifecycleError(
            f"Unknown capability '{capability}'. Expected one of: {', '.join(CAPABILITY_NAMES)}"
        )


def _list_ingestion_sources(ing: dict[str, Any]) -> list[dict[str, Any]]:
    if "source" in ing and ing["source"] is not None:
        return [ing["source"]]
    return list(ing.get("sources") or [])


def _resolve_target_source(
    sources: list[dict[str, Any]],
    *,
    source_name: str | None,
    product_id: str,
) -> dict[str, Any]:
    if source_name is not None:
        matched = next((s for s in sources if s.get("name") == source_name), None)
        if matched is None:
            available = ", ".join(str(s.get("name")) for s in sources)
            raise LifecycleError(
                f"Ingestion source '{source_name}' not found in '{product_id}'.",
                hint=f"Available source(s): {available}",
            )
        return matched
    if len(sources) == 1:
        return sources[0]
    available = ", ".join(str(s.get("name")) for s in sources)
    raise LifecycleError(
        f"Product '{product_id}' has multiple ingestion sources; specify --source.",
        hint=f"Available source(s): {available}",
    )


def add_capability(
    root: Path,
    product_id: str,
    capability: str,
    config_dict: dict[str, Any],
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Add a new capability block to an existing managed data product."""
    _ensure_valid_capability(capability)
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    caps = raw["capabilities"]
    if caps.get(capability) is not None:
        raise LifecycleError(
            f"Capability '{capability}' is already enabled on '{product_id}'.",
            hint=f"Use `dpf product update {product_id}` or a sub-resource command to modify it.",
        )

    caps[capability] = config_dict
    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="capability.add",
        summary=f"Added capability '{capability}' to {product_id}",
        dry_run=dry_run,
        details={"capability": capability},
    )


def remove_capability(
    root: Path,
    product_id: str,
    capability: str,
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Remove an existing capability block from a managed data product."""
    _ensure_valid_capability(capability)
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    caps = raw["capabilities"]
    if capability not in caps or caps.get(capability) is None:
        raise LifecycleError(
            f"Capability '{capability}' is not enabled on '{product_id}'."
        )

    del caps[capability]
    leftover = _find_leftover_user_files(
        root, root / item.path / _CAPABILITY_DIRS[capability]
    )
    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="capability.remove",
        summary=f"Removed capability '{capability}' from {product_id}",
        dry_run=dry_run,
        leftover_files=leftover,
        details={"capability": capability},
    )


def add_mart(
    root: Path,
    product_id: str,
    mart_name: str,
    *,
    unique_key: list[str] | None = None,
    not_null: list[str] | None = None,
    dry_run: bool = False,
) -> MutationResult:
    """Add a contracted mart to an existing transformation capability."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    transform = raw["capabilities"].get("transformation")
    if transform is None:
        raise LifecycleError(
            f"Product '{product_id}' does not have a transformation capability.",
            hint=f"Run `dpf product capability add {product_id} transformation` first.",
        )

    marts = transform.setdefault("marts", [])
    if any(m.get("name") == mart_name for m in marts):
        raise LifecycleError(
            f"Mart '{mart_name}' already exists on '{product_id}'."
        )

    marts.append(build_mart_dict(mart_name, unique_key=unique_key, not_null=not_null))
    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="mart.add",
        summary=f"Added mart '{mart_name}' to {product_id}",
        dry_run=dry_run,
        details={"mart": mart_name},
    )


def remove_mart(
    root: Path,
    product_id: str,
    mart_name: str,
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Remove a mart from an existing transformation capability."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    transform = raw["capabilities"].get("transformation")
    if transform is None:
        raise LifecycleError(
            f"Product '{product_id}' does not have a transformation capability."
        )

    marts = transform.get("marts") or []
    idx = next((i for i, m in enumerate(marts) if m.get("name") == mart_name), None)
    if idx is None:
        raise LifecycleError(
            f"Mart '{mart_name}' not found on '{product_id}'."
        )

    del marts[idx]
    product_dir = root / item.path
    leftover = _collect_existing_user_paths(
        root,
        [
            product_dir / "transform" / "models" / "marts" / f"{mart_name}.sql",
            product_dir / "transform" / "tests" / f"test_{mart_name}.yaml",
        ],
    )
    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="mart.remove",
        summary=f"Removed mart '{mart_name}' from {product_id}",
        dry_run=dry_run,
        leftover_files=leftover,
        details={"mart": mart_name},
    )


def add_consume(
    root: Path,
    product_id: str,
    ref: str,
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Add an upstream `<domain>/<name>.<mart>` reference to `consumes`."""
    try:
        upstream_id, mart_name = parse_consume_ref(ref)
    except ValueError as exc:
        raise LifecycleError(str(exc)) from exc
    normalized = f"{upstream_id}.{mart_name}"

    platform, products, item, raw = load_workspace_and_product(root, product_id)
    consumes = raw.get("consumes")
    if consumes is None:
        raw["consumes"] = [normalized]
    else:
        if normalized in consumes:
            raise LifecycleError(
                f"Product '{product_id}' already consumes '{normalized}'."
            )
        consumes.append(normalized)

    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="consume.add",
        summary=f"Added consume '{normalized}' to {product_id}",
        dry_run=dry_run,
        details={"ref": normalized},
    )


def remove_consume(
    root: Path,
    product_id: str,
    ref: str,
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Remove an upstream `<domain>/<name>.<mart>` reference from `consumes`."""
    try:
        upstream_id, mart_name = parse_consume_ref(ref)
    except ValueError as exc:
        raise LifecycleError(str(exc)) from exc
    normalized = f"{upstream_id}.{mart_name}"

    platform, products, item, raw = load_workspace_and_product(root, product_id)
    consumes = raw.get("consumes")
    if not consumes or normalized not in consumes:
        raise LifecycleError(
            f"Product '{product_id}' does not consume '{normalized}'."
        )

    consumes.remove(normalized)
    if not consumes:
        del raw["consumes"]

    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="consume.remove",
        summary=f"Removed consume '{normalized}' from {product_id}",
        dry_run=dry_run,
        details={"ref": normalized},
    )


def add_ingestion_source(
    root: Path,
    product_id: str,
    source_dict: dict[str, Any],
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Add an ingestion source (promoting single `source` to `sources` if needed)."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    ing = raw["capabilities"].get("ingestion")
    if ing is None:
        raise LifecycleError(
            f"Product '{product_id}' does not have an ingestion capability.",
            hint=f"Run `dpf product capability add {product_id} ingestion` first.",
        )

    existing = _list_ingestion_sources(ing)
    src_name = source_dict["name"]
    if any(s.get("name") == src_name for s in existing):
        raise LifecycleError(
            f"Ingestion source '{src_name}' already exists on '{product_id}'."
        )

    if "source" in ing and ing["source"] is not None:
        first = ing["source"]
        del ing["source"]
        ing["sources"] = [first, source_dict]
    else:
        ing.setdefault("sources", []).append(source_dict)

    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="source.add",
        summary=f"Added ingestion source '{src_name}' to {product_id}",
        dry_run=dry_run,
        details={"source": src_name},
    )


def remove_ingestion_source(
    root: Path,
    product_id: str,
    source_name: str,
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Remove an ingestion source by name when multiple sources exist."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    ing = raw["capabilities"].get("ingestion")
    if ing is None:
        raise LifecycleError(
            f"Product '{product_id}' does not have an ingestion capability."
        )

    existing = _list_ingestion_sources(ing)
    matched = next((s for s in existing if s.get("name") == source_name), None)
    if matched is None:
        raise LifecycleError(
            f"Ingestion source '{source_name}' not found on '{product_id}'."
        )
    if len(existing) <= 1:
        raise LifecycleError(
            f"Cannot remove the last ingestion source '{source_name}'.",
            hint=f"Use `dpf product capability remove {product_id} ingestion` to remove ingestion.",
        )

    sources_seq = ing["sources"]
    idx = next(i for i, s in enumerate(sources_seq) if s.get("name") == source_name)
    del sources_seq[idx]

    product_dir = root / item.path
    candidates: list[Path] = []
    if matched.get("type") == "custom":
        for res in matched.get("resources") or []:
            candidates.append(product_dir / "ingest" / "resources" / f"{res}.py")
        if not any(s.get("type") == "custom" for s in sources_seq):
            candidates.append(product_dir / "ingest" / "source.py")
    leftover = _collect_existing_user_paths(root, candidates)

    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="source.remove",
        summary=f"Removed ingestion source '{source_name}' from {product_id}",
        dry_run=dry_run,
        leftover_files=leftover,
        details={"source": source_name},
    )


def add_ingestion_resource(
    root: Path,
    product_id: str,
    resource_name: str,
    *,
    source_name: str | None = None,
    dry_run: bool = False,
) -> MutationResult:
    """Add a resource table to an ingestion source."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    ing = raw["capabilities"].get("ingestion")
    if ing is None:
        raise LifecycleError(
            f"Product '{product_id}' does not have an ingestion capability.",
            hint=f"Run `dpf product capability add {product_id} ingestion` first.",
        )

    sources = _list_ingestion_sources(ing)
    target = _resolve_target_source(sources, source_name=source_name, product_id=product_id)
    all_res = [r for s in sources for r in (s.get("resources") or [])]
    if resource_name in all_res:
        raise LifecycleError(
            f"Ingestion resource '{resource_name}' already exists on '{product_id}'."
        )

    target["resources"].append(resource_name)
    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="source.add-resource",
        summary=(
            f"Added resource '{resource_name}' to source '{target['name']}' in {product_id}"
        ),
        dry_run=dry_run,
        details={"source": target["name"], "resource": resource_name},
    )


def remove_ingestion_resource(
    root: Path,
    product_id: str,
    resource_name: str,
    *,
    source_name: str | None = None,
    dry_run: bool = False,
) -> MutationResult:
    """Remove a resource table from an ingestion source."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    ing = raw["capabilities"].get("ingestion")
    if ing is None:
        raise LifecycleError(
            f"Product '{product_id}' does not have an ingestion capability."
        )

    sources = _list_ingestion_sources(ing)
    if source_name is not None:
        target = _resolve_target_source(sources, source_name=source_name, product_id=product_id)
    else:
        target_match = next(
            (s for s in sources if resource_name in (s.get("resources") or [])),
            None,
        )
        if target_match is None:
            raise LifecycleError(
                f"Ingestion resource '{resource_name}' not found on '{product_id}'."
            )
        target = target_match

    res_list = target.get("resources") or []
    if resource_name not in res_list:
        raise LifecycleError(
            f"Resource '{resource_name}' not found in source '{target['name']}'."
        )
    if len(res_list) <= 1:
        raise LifecycleError(
            f"Cannot remove the last resource '{resource_name}' from source '{target['name']}'.",
            hint=(
                f"Remove the source (`dpf product source remove {product_id} {target['name']}`) "
                "or "
                "the ingestion capability instead."
            ),
        )

    res_list.remove(resource_name)
    leftover: list[Path] = []
    if target.get("type") == "custom":
        leftover = _collect_existing_user_paths(
            root, [root / item.path / "ingest" / "resources" / f"{resource_name}.py"]
        )

    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="source.remove-resource",
        summary=(
            f"Removed resource '{resource_name}' from source '{target['name']}' in {product_id}"
        ),
        dry_run=dry_run,
        leftover_files=leftover,
        details={"source": target["name"], "resource": resource_name},
    )


def add_export_target(
    root: Path,
    product_id: str,
    target_dict: dict[str, Any],
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Add an export target to an existing export capability."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    export = raw["capabilities"].get("export")
    if export is None:
        raise LifecycleError(
            f"Product '{product_id}' does not have an export capability.",
            hint=f"Run `dpf product capability add {product_id} export` first.",
        )

    targets = export.setdefault("targets", [])
    target_name = target_dict["name"]
    if any(t.get("name") == target_name for t in targets):
        raise LifecycleError(
            f"Export target '{target_name}' already exists on '{product_id}'."
        )

    targets.append(target_dict)
    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="export-target.add",
        summary=f"Added export target '{target_name}' to {product_id}",
        dry_run=dry_run,
        details={"target": target_name},
    )


def remove_export_target(
    root: Path,
    product_id: str,
    target_name: str,
    *,
    dry_run: bool = False,
) -> MutationResult:
    """Remove an export target from an existing export capability."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    export = raw["capabilities"].get("export")
    if export is None:
        raise LifecycleError(
            f"Product '{product_id}' does not have an export capability."
        )

    targets = export.get("targets") or []
    idx = next((i for i, t in enumerate(targets) if t.get("name") == target_name), None)
    if idx is None:
        raise LifecycleError(
            f"Export target '{target_name}' not found on '{product_id}'."
        )
    if len(targets) <= 1:
        raise LifecycleError(
            f"Cannot remove the last export target '{target_name}'.",
            hint=f"Use `dpf product capability remove {product_id} export` to remove export.",
        )

    del targets[idx]
    leftover: list[Path] = []
    if not any(t.get("destination") in ("webhook", "custom") for t in targets):
        leftover = _collect_existing_user_paths(root, [root / item.path / "export" / "sink.py"])

    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="export-target.remove",
        summary=f"Removed export target '{target_name}' from {product_id}",
        dry_run=dry_run,
        leftover_files=leftover,
        details={"target": target_name},
    )


def _apply_tag_updates(
    metadata: Any,
    *,
    set_tags: list[str] | None,
    add_tags: list[str] | None,
    remove_tags: list[str] | None,
) -> None:
    if set_tags is not None:
        metadata["tags"] = list(dict.fromkeys(set_tags))
        return
    tags = metadata.get("tags")
    if tags is None:
        tags = []
        metadata["tags"] = tags
    for tag in add_tags or []:
        if tag not in tags:
            tags.append(tag)
    for tag in remove_tags or []:
        if tag not in tags:
            raise LifecycleError(f"Tag '{tag}' is not set on product metadata.")
        tags.remove(tag)


def _apply_consume_updates(
    raw: Any,
    *,
    set_consumes: list[str] | None,
    add_consumes: list[str] | None,
    remove_consumes: list[str] | None,
) -> None:
    def _norm(ref: str) -> str:
        try:
            uid, mart = parse_consume_ref(ref)
        except ValueError as exc:
            raise LifecycleError(str(exc)) from exc
        return f"{uid}.{mart}"

    if set_consumes is not None:
        normalized = list(dict.fromkeys(_norm(r) for r in set_consumes))
        if normalized:
            raw["consumes"] = normalized
        elif "consumes" in raw:
            del raw["consumes"]
        return

    for ref in add_consumes or []:
        norm = _norm(ref)
        consumes = raw.get("consumes")
        if consumes is None:
            raw["consumes"] = [norm]
        elif norm not in consumes:
            consumes.append(norm)

    for ref in remove_consumes or []:
        norm = _norm(ref)
        consumes = raw.get("consumes")
        if not consumes or norm not in consumes:
            raise LifecycleError(f"Product does not consume '{norm}'.")
        consumes.remove(norm)
        if not consumes:
            del raw["consumes"]


def update_product(
    root: Path,
    product_id: str,
    *,
    owner: str | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    set_tags: list[str] | None = None,
    add_consumes: list[str] | None = None,
    remove_consumes: list[str] | None = None,
    set_consumes: list[str] | None = None,
    add_capabilities: dict[str, dict[str, Any]] | None = None,
    remove_capabilities: list[str] | None = None,
    capability_updates: dict[str, dict[str, Any]] | None = None,
    dry_run: bool = False,
) -> MutationResult:
    """Apply atomic metadata, consumes, and capability updates to an existing product."""
    platform, products, item, raw = load_workspace_and_product(root, product_id)
    metadata = raw["metadata"]
    caps = raw["capabilities"]

    if owner is not None:
        metadata["owner"] = owner
    if set_tags is not None or add_tags or remove_tags:
        _apply_tag_updates(
            metadata, set_tags=set_tags, add_tags=add_tags, remove_tags=remove_tags
        )

    _apply_consume_updates(
        raw,
        set_consumes=set_consumes,
        add_consumes=add_consumes,
        remove_consumes=remove_consumes,
    )

    leftover: list[Path] = []
    for cap in remove_capabilities or []:
        _ensure_valid_capability(cap)
        if cap not in caps or caps.get(cap) is None:
            raise LifecycleError(f"Capability '{cap}' is not enabled on '{product_id}'.")
        del caps[cap]
        leftover.extend(
            _find_leftover_user_files(root, root / item.path / _CAPABILITY_DIRS[cap])
        )

    for cap, cfg in (add_capabilities or {}).items():
        _ensure_valid_capability(cap)
        if caps.get(cap) is not None:
            raise LifecycleError(f"Capability '{cap}' is already enabled on '{product_id}'.")
        caps[cap] = cfg

    for cap, patch in (capability_updates or {}).items():
        _ensure_valid_capability(cap)
        existing_cap = caps.get(cap)
        if existing_cap is None:
            raise LifecycleError(
                f"Cannot update '{cap}' settings because '{cap}' is not enabled on '{product_id}'."
            )
        for key, value in patch.items():
            if value is None and key in existing_cap:
                del existing_cap[key]
            elif value is not None:
                existing_cap[key] = value

    return _validate_and_commit(
        root,
        platform,
        products,
        item,
        raw,
        action="product.update",
        summary=f"Updated {product_id}",
        dry_run=dry_run,
        leftover_files=leftover,
    )


def remove_product(
    root: Path,
    product_id: str,
    *,
    delete_files: bool = False,
    dry_run: bool = False,
) -> MutationResult:
    """Remove a data product after verifying no downstream products depend on its marts."""
    platform, products, item, _ = load_workspace_and_product(
        root, product_id, require_managed=False
    )
    remaining = [p for p in products if p.manifest.qualified_id != product_id]
    try:
        violations = blocking_violations(validate_workspace(platform, remaining, root=root))
    except ValueError as exc:
        raise LifecycleError(str(exc), exit_code=EXIT_RUNTIME_ERROR) from exc
    if violations:
        raise LifecycleError(
            f"Cannot remove '{product_id}' because downstream products depend on it",
            violations=violations,
            hint="Remove downstream `consumes` references first.",
        )

    product_dir = root / item.path
    resolved_root = root.resolve()
    resolved_product_dir = product_dir.resolve()
    if delete_files and resolved_root not in resolved_product_dir.parents:
        raise LifecycleError(
            f"Cannot delete files for '{product_id}' because it resides at the repository root",
            hint=(
                "Re-run `dpf product remove` without `--delete-files` "
                "to remove only `data-product.yaml`."
            ),
        )

    manifest_rel = item.path / "data-product.yaml"
    manifest_abs = root / manifest_rel
    existing_text = manifest_abs.read_text(encoding="utf-8")
    diff_text = "".join(
        difflib.unified_diff(
            existing_text.splitlines(keepends=True),
            [],
            fromfile=f"a/{manifest_rel.as_posix()}",
            tofile="/dev/null",
        )
    )
    leftover = [] if delete_files else _find_leftover_user_files(root, product_dir)

    if not dry_run:
        if delete_files:
            shutil.rmtree(product_dir)
            domain_dir = resolved_product_dir.parent
            products_root = resolve_products_root(root, platform.defaults.products_dir).resolve()
            if (
                products_root in domain_dir.parents
                and domain_dir.is_dir()
                and not any(domain_dir.iterdir())
            ):
                domain_dir.rmdir()
        else:
            manifest_abs.unlink()

    return MutationResult(
        product_id=product_id,
        manifest_path=manifest_rel,
        action="product.remove",
        summary=(
            f"Removed '{product_id}' and deleted all product files"
            if delete_files
            else f"Removed '{product_id}' manifest (preserved domain files)"
        ),
        dry_run=dry_run,
        leftover_user_files=leftover,
        manifest_diff=diff_text,
        candidate_products=remaining,
        platform=platform,
        details={"delete_files": delete_files},
    )
