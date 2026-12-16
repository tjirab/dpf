"""Affected-product detection for monorepo PR CI."""

from __future__ import annotations

import subprocess
from collections import deque
from pathlib import Path

from dpf.models import discover_products, parse_consume_ref

_GLOBAL_TRIGGER_FILES = {"platform.yaml"}
_ROOT_DEP_TRIGGER_FILES = {"pyproject.toml", "uv.lock"}


def _git_changed_files(root: Path, base_ref: str) -> list[str]:
    for diff_args in (
        ["git", "-C", str(root), "diff", "--name-only", f"{base_ref}...HEAD"],
        ["git", "-C", str(root), "diff", "--name-only", "HEAD"],
    ):
        proc = subprocess.run(diff_args, capture_output=True, text=True)
        if proc.returncode == 0:
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return []


def compute_affected_products(
    root: Path,
    *,
    changed_files: list[str] | None = None,
    base_ref: str = "origin/main",
) -> list[str]:
    """Return sorted '<domain>/<name>' IDs impacted by changed files."""
    products = discover_products(root)
    all_ids = sorted(p.manifest.qualified_id for p in products)
    files = changed_files if changed_files is not None else _git_changed_files(root, base_ref)

    normalized = [Path(f).as_posix().lstrip("./") for f in files]
    if any(f in _GLOBAL_TRIGGER_FILES for f in normalized):
        return all_ids

    root_deps_changed = any(f in _ROOT_DEP_TRIGGER_FILES for f in normalized)
    affected: set[str] = set()
    consumers_of: dict[str, set[str]] = {}
    for item in products:
        qid = item.manifest.qualified_id
        rel_posix = item.path.as_posix()
        has_isolated_env = rel_posix != "." and (root / item.path / "pyproject.toml").is_file()
        is_direct_hit = (
            bool(normalized)
            if rel_posix == "."
            else any(f.startswith(f"{rel_posix}/") for f in normalized)
        )
        if is_direct_hit or (root_deps_changed and not has_isolated_env):
            affected.add(qid)
        for ref in item.manifest.consumes:
            upstream_id, _ = parse_consume_ref(ref)
            consumers_of.setdefault(upstream_id, set()).add(qid)

    queue = deque(affected)
    while queue:
        current = queue.popleft()
        for consumer in consumers_of.get(current, ()):
            if consumer not in affected:
                affected.add(consumer)
                queue.append(consumer)

    return sorted(affected)
