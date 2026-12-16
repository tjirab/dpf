"""Brownfield project inspection and `dpf product adopt` manifest scaffolding."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from dpf.models import _DISCOVERY_IGNORED_DIRS, DataProduct

_SQLMESH_MODEL_RE = re.compile(r"\bMODEL\s*\((.*?)\)\s*;", re.IGNORECASE | re.DOTALL)
_SQLMESH_NAME_RE = re.compile(r"\bname\s+(?:[a-zA-Z0-9_]+\.)?([a-zA-Z0-9_]+)", re.IGNORECASE)
_SQLMESH_AUDIT_RE = re.compile(
    r"(unique_values|unique_combination_of_columns|not_null)\s*\(\s*columns\s*:=\s*\(([^)]+)\)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DetectedMart:
    """Inferred transformation mart and optional column contracts."""

    name: str
    unique_key: list[str] = field(default_factory=list)
    not_null: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DetectedProject:
    """Detected existing dbt or SQLMesh project metadata."""

    provider: Literal["dbt", "sqlmesh"]
    dialect: str
    project_root: Path
    project_name: str | None = None
    marts: list[DetectedMart] = field(default_factory=list)


def slugify_identifier(raw: str) -> str:
    """Normalize arbitrary folder or project names into a valid snake_case dpf identifier."""
    cleaned = re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")
    if not cleaned:
        return "product"
    if cleaned[0].isdigit():
        return f"p_{cleaned}"
    return cleaned


def _dedup_preserve(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _walk_files(base_dir: Path, suffixes: tuple[str, ...]) -> list[Path]:
    if not base_dir.is_dir() or base_dir.is_symlink():
        return []
    matched: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base_dir, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _DISCOVERY_IGNORED_DIRS and not (current_dir / d).is_symlink()
        )
        for filename in sorted(filenames):
            if not filename.endswith(suffixes):
                continue
            file_path = current_dir / filename
            if not file_path.is_symlink():
                matched.append(file_path)
    return matched


def _select_mart_sql_files(models_dir: Path) -> list[Path]:
    sql_files = _walk_files(models_dir, (".sql",))
    if not sql_files:
        return []
    marts_files = [p for p in sql_files if "marts" in p.relative_to(models_dir).parts[:-1]]
    if marts_files:
        return marts_files
    non_staging = [
        p
        for p in sql_files
        if "staging" not in p.relative_to(models_dir).parts[:-1] and not p.stem.startswith("stg_")
    ]
    return non_staging or sql_files


def _extract_dbt_contracts(models_dir: Path) -> dict[str, tuple[list[str], list[str]]]:
    yaml_files = _walk_files(models_dir, (".yml", ".yaml"))
    if not yaml_files:
        return {}
    contracts: dict[str, tuple[list[str], list[str]]] = {}
    for yml_path in yaml_files:
        raw = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            continue
        for model_entry in raw.get("models") or []:
            if not isinstance(model_entry, dict) or not model_entry.get("name"):
                continue
            unique_key: list[str] = []
            not_null: list[str] = []
            for col_entry in model_entry.get("columns") or []:
                if not isinstance(col_entry, dict) or not col_entry.get("name"):
                    continue
                col_name = str(col_entry["name"])
                tests = [*(col_entry.get("data_tests") or []), *(col_entry.get("tests") or [])]
                for test in tests:
                    if isinstance(test, str):
                        test_name = test
                    elif isinstance(test, dict) and test:
                        test_name = str(next(iter(test)))
                    else:
                        test_name = ""
                    if test_name == "unique":
                        unique_key.append(col_name)
                    elif test_name == "not_null":
                        not_null.append(col_name)
            contracts[str(model_entry["name"])] = (
                _dedup_preserve(unique_key),
                _dedup_preserve(not_null),
            )
    return contracts


def _detect_dbt_dialect(project_dir: Path) -> str:
    profiles_path = project_dir / "profiles.yml"
    if not profiles_path.is_file():
        return "duckdb"
    raw = yaml.safe_load(profiles_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        for profile in raw.values():
            if not isinstance(profile, dict):
                continue
            outputs = profile.get("outputs")
            if not isinstance(outputs, dict) or not outputs:
                continue
            target_name = profile.get("target")
            chosen = (
                outputs.get(target_name)
                if target_name in outputs
                else next(iter(outputs.values()))
            )
            if isinstance(chosen, dict) and chosen.get("type"):
                return str(chosen["type"])
    return "duckdb"


def _inspect_dbt_project(project_dir: Path) -> DetectedProject:
    raw = yaml.safe_load((project_dir / "dbt_project.yml").read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {project_dir / 'dbt_project.yml'}")

    project_name = str(raw["name"]) if raw.get("name") else None
    resolved_project_root = project_dir.resolve()
    raw_paths = raw.get("model-paths") or raw.get("source-paths") or ["models"]
    path_entries = raw_paths if isinstance(raw_paths, list) else ["models"]
    model_dirs: list[Path] = []
    for entry in path_entries:
        raw_candidate = project_dir / str(entry)
        candidate = raw_candidate.resolve()
        if candidate != resolved_project_root and resolved_project_root not in candidate.parents:
            raise ValueError(
                f"dbt model path '{entry}' escapes project root '{project_dir}'"
            )
        model_dirs.append(raw_candidate)

    contracts: dict[str, tuple[list[str], list[str]]] = {}
    sql_files: list[Path] = []
    for m_dir in model_dirs:
        contracts.update(_extract_dbt_contracts(m_dir))
        sql_files.extend(_select_mart_sql_files(m_dir))

    marts: list[DetectedMart] = []
    for sql_file in sql_files:
        mart_name = slugify_identifier(sql_file.stem)
        uk, nn = contracts.get(sql_file.stem) or contracts.get(mart_name) or ([], [])
        marts.append(DetectedMart(name=mart_name, unique_key=uk, not_null=nn))

    if not marts and contracts:
        for model_name, (uk, nn) in contracts.items():
            marts.append(
                DetectedMart(name=slugify_identifier(model_name), unique_key=uk, not_null=nn)
            )

    return DetectedProject(
        provider="dbt",
        dialect=_detect_dbt_dialect(project_dir),
        project_root=project_dir,
        project_name=project_name,
        marts=marts,
    )


def _inspect_sqlmesh_project(project_dir: Path) -> DetectedProject:
    dialect = "duckdb"
    for cfg_name in ("config.yaml", "config.yml"):
        cfg_path = project_dir / cfg_name
        if cfg_path.is_file():
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                md = raw.get("model_defaults")
                if isinstance(md, dict) and md.get("dialect"):
                    dialect = str(md["dialect"]).split(",", 1)[0].strip().lower() or "duckdb"
            break

    marts: list[DetectedMart] = []
    for sql_file in _select_mart_sql_files(project_dir / "models"):
        content = sql_file.read_text(encoding="utf-8")
        mart_name = slugify_identifier(sql_file.stem)
        unique_key: list[str] = []
        not_null: list[str] = []
        block_match = _SQLMESH_MODEL_RE.search(content)
        if block_match:
            block = block_match.group(1)
            name_match = _SQLMESH_NAME_RE.search(block)
            if name_match:
                mart_name = slugify_identifier(name_match.group(1))
            for audit_name, cols_raw in _SQLMESH_AUDIT_RE.findall(block):
                cols = [c.strip() for c in cols_raw.split(",") if c.strip()]
                if audit_name.lower() == "not_null":
                    not_null.extend(cols)
                else:
                    unique_key.extend(cols)
        marts.append(
            DetectedMart(
                name=mart_name,
                unique_key=_dedup_preserve(unique_key),
                not_null=_dedup_preserve(not_null),
            )
        )

    return DetectedProject(
        provider="sqlmesh",
        dialect=dialect,
        project_root=project_dir,
        project_name=None,
        marts=marts,
    )


def _is_sqlmesh_project_dir(candidate: Path) -> bool:
    if (candidate / "config.py").is_file() and (candidate / "models").is_dir():
        return True
    for cfg_name in ("config.yaml", "config.yml"):
        cfg_path = candidate / cfg_name
        if cfg_path.is_file():
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and (
                "model_defaults" in raw or "gateways" in raw or (candidate / "models").is_dir()
            ):
                return True
    return False


def detect_existing_project(target_dir: Path) -> DetectedProject:
    """Inspect target_dir (or transform/) for an existing dbt or SQLMesh project."""
    for candidate in (target_dir, target_dir / "transform"):
        if (candidate / "dbt_project.yml").is_file():
            return _inspect_dbt_project(candidate)
        if _is_sqlmesh_project_dir(candidate):
            return _inspect_sqlmesh_project(candidate)
    raise ValueError(
        f"No dbt (dbt_project.yml) or SQLMesh (config.yaml + models/) project found in {target_dir}"
    )


def infer_domain_and_name(
    root: Path,
    target_dir: Path,
    *,
    products_dir: Path,
    project_name: str | None,
) -> tuple[str, str]:
    """Infer valid `<domain>` and `<name>` identifiers from project path and metadata."""
    try:
        rel = target_dir.resolve().relative_to(root.resolve())
    except ValueError:
        return "core", slugify_identifier(project_name or target_dir.name)

    parts = list(rel.parts)
    prod_parts = list(products_dir.parts) if products_dir != Path(".") else []
    if prod_parts and parts[: len(prod_parts)] == prod_parts:
        parts = parts[len(prod_parts) :]

    if len(parts) >= 2:
        return slugify_identifier(parts[-2]), slugify_identifier(parts[-1])
    if len(parts) == 1:
        return "core", slugify_identifier(project_name or parts[0])
    return "core", slugify_identifier(project_name or target_dir.name)


def build_adopted_manifest(
    root: Path,
    target_dir: Path,
    *,
    products_dir: Path,
    domain: str | None = None,
    name: str | None = None,
    owner: str = "data-team@example.com",
    tags: list[str] | None = None,
    consumes: list[str] | None = None,
) -> tuple[dict[str, Any], DataProduct, DetectedProject, bool]:
    """Inspect an existing project and build a validated `managed: false` DataProduct manifest."""
    detected = detect_existing_project(target_dir)
    inferred_domain, inferred_name = infer_domain_and_name(
        root,
        target_dir,
        products_dir=products_dir,
        project_name=detected.project_name,
    )
    resolved_domain = slugify_identifier(domain) if domain else inferred_domain
    resolved_name = slugify_identifier(name) if name else inferred_name

    used_default_contracts = False
    marts_payload: list[dict[str, Any]] = []
    seen_marts: set[str] = set()
    for mart in detected.marts:
        if mart.name in seen_marts:
            continue
        seen_marts.add(mart.name)
        uk = list(mart.unique_key)
        nn = list(mart.not_null)
        if not uk and not nn:
            uk = ["id"]
            used_default_contracts = True
        marts_payload.append(
            {
                "name": mart.name,
                "contract": {"uniqueKey": uk, "notNull": nn},
            }
        )

    if not marts_payload:
        used_default_contracts = True
        marts_payload.append(
            {
                "name": f"mart_{resolved_name}",
                "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
            }
        )

    manifest_data: dict[str, Any] = {
        "apiVersion": "dpf.dev/v1alpha1",
        "kind": "DataProduct",
        "managed": False,
        "metadata": {
            "name": resolved_name,
            "domain": resolved_domain,
            "owner": owner,
            "tags": list(tags) if tags else ["adopted"],
        },
        "capabilities": {
            "transformation": {
                "provider": detected.provider,
                "dialect": detected.dialect,
                "marts": marts_payload,
            }
        },
    }
    if consumes:
        manifest_data["consumes"] = list(consumes)

    manifest = DataProduct.model_validate(manifest_data)
    return manifest_data, manifest, detected, used_default_contracts
