"""Idempotent file synthesizer and SHA-256 managed-file drift detector."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from dpf.ir import FileOwnership, FileSpec

_HEADER_RE = re.compile(
    r"^(?:(?:#|--)\s+DO NOT EDIT - Managed by dpf \(sha256:([0-9a-f]{64})\)"
    r"|<!-- DO NOT EDIT - Managed by dpf \(sha256:([0-9a-f]{64})\) -->)\n"
)
_JSON_HEADER_RE = re.compile(
    r'^\{\n  "\$comment": "DO NOT EDIT - Managed by dpf \(sha256:([0-9a-f]{64})\)"(,?)\n'
)


def _header_digest(match: re.Match[str]) -> str:
    return match.group(1) or match.group(2)


def _parse_managed_content(text: str) -> tuple[str, str] | None:
    """Return `(recorded_sha256, normalized_body)` if text has a managed header."""
    match = _HEADER_RE.match(text)
    if match:
        return _header_digest(match), text[match.end() :]
    json_match = _JSON_HEADER_RE.match(text)
    if json_match:
        digest = json_match.group(1)
        rest = text[json_match.end() :]
        body = "{\n" + rest if json_match.group(2) else "{}\n"
        return digest, body
    return None
_IGNORED_SCAN_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".sqlmesh",
        ".cache",
        "target",
        "dbt_packages",
        "local_data",
        "logs",
    }
)


class SyncActionKind(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    UNCHANGED = "unchanged"
    DELETE = "delete"


@dataclass(frozen=True)
class SyncAction:
    relative_path: Path
    ownership: FileOwnership
    kind: SyncActionKind
    rendered_content: str
    conflict: bool = False
    conflict_reason: str = ""


class SyncConflictError(RuntimeError):
    """Raised when sync would overwrite locally modified managed files without force=True."""

    def __init__(self, conflicts: list[SyncAction]) -> None:
        self.conflicts = list(conflicts)
        paths = ", ".join(c.relative_path.as_posix() for c in self.conflicts)
        super().__init__(
            f"Refusing to overwrite {len(self.conflicts)} locally modified managed file(s) "
            f"({paths}). Pass `--force` to overwrite or "
            "`dpf product eject <domain>/<name> --file <relpath>` to keep local edits."
        )


@dataclass(frozen=True)
class DriftIssue:
    relative_path: Path
    reason: str
    expected_content: str = ""


@dataclass(frozen=True)
class OrphanedFile:
    relative_path: Path
    reason: str


def compute_unified_diff(root: Path, relative_path: Path, expected_content: str) -> str:
    """Compute unified diff between existing file on disk and expected content."""
    import difflib

    target = root / relative_path
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    diff_lines = difflib.unified_diff(
        existing.splitlines(keepends=True),
        expected_content.splitlines(keepends=True),
        fromfile=f"a/{relative_path.as_posix()}",
        tofile=f"b/{relative_path.as_posix()}",
    )
    return "".join(diff_lines)


def _comment_prefix(path: Path) -> str:
    return "--" if path.suffix == ".sql" else "#"


def _normalize_body(content: str) -> str:
    return content.rstrip("\n") + "\n"


def _compute_sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def render_file_content(spec: FileSpec) -> str:
    """Render final file text, prepending the managed SHA-256 header when owned by dpf."""
    body = _normalize_body(spec.content)
    if spec.ownership == FileOwnership.SCAFFOLD:
        return body
    digest = _compute_sha256(body)
    if spec.relative_path.suffix == ".html":
        return f"<!-- DO NOT EDIT - Managed by dpf (sha256:{digest}) -->\n{body}"
    if spec.relative_path.suffix == ".json":
        comment_prop = f'  "$comment": "DO NOT EDIT - Managed by dpf (sha256:{digest})"'
        if body == "{}\n":
            return f"{{\n{comment_prop}\n}}\n"
        if body.startswith("{\n"):
            return f"{{\n{comment_prop},\n{body[2:]}"
    prefix = _comment_prefix(spec.relative_path)
    return f"{prefix} DO NOT EDIT - Managed by dpf (sha256:{digest})\n{body}"


def strip_managed_header(text: str) -> tuple[str, int]:
    """Strip the leading dpf managed header if present and return (new_text, count)."""
    parsed = _parse_managed_content(text)
    if parsed is not None:
        return parsed[1], 1
    return text, 0


def _read_managed_header(file_path: Path) -> re.Match[str] | None:
    try:
        with file_path.open("rb") as fh:
            first_line = fh.readline(512).decode("utf-8")
            match = _HEADER_RE.match(first_line)
            if match is not None:
                return match
            if first_line == "{\n":
                second_line = fh.readline(512).decode("utf-8")
                return _JSON_HEADER_RE.match(first_line + second_line)
    except (OSError, UnicodeDecodeError):
        return None
    return None


def _local_edit_reason(content: str) -> str | None:
    """Return a conflict reason when an existing managed file was locally modified."""
    parsed = _parse_managed_content(content)
    if not parsed:
        return "Missing dpf managed header (file was modified or overwritten)"
    recorded_hash, actual_body = parsed
    if _compute_sha256(actual_body) != recorded_hash:
        return "Managed file was manually edited (checksum mismatch)"
    return None


def find_orphaned_managed_files(
    root: Path,
    specs: list[FileSpec],
    *,
    unmanaged_paths: set[Path] | None = None,
) -> list[OrphanedFile]:
    """Find files on disk carrying the dpf managed header that are absent from specs."""
    if not root.is_dir():
        return []

    desired_paths = {spec.relative_path for spec in specs}
    if unmanaged_paths:
        desired_paths |= unmanaged_paths
    orphans: list[OrphanedFile] = []

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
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
            file_path = current_dir / filename
            if file_path.is_symlink():
                continue
            rel_path = file_path.relative_to(root)
            if rel_path in desired_paths:
                continue
            match = _read_managed_header(file_path)
            if match is None:
                continue
            try:
                full_text = file_path.read_text(encoding="utf-8")
                parsed = _parse_managed_content(full_text)
                checksum_ok = bool(parsed and _compute_sha256(parsed[1]) == parsed[0])
            except (OSError, UnicodeDecodeError):
                checksum_ok = False
            reason = (
                "Orphaned managed file (run `dpf sync --prune` to remove)"
                if checksum_ok
                else "Orphaned managed file with manual edits (run `dpf sync --prune` to remove)"
            )
            orphans.append(OrphanedFile(rel_path, reason))

    return sorted(orphans, key=lambda o: o.relative_path)


def _prune_empty_parents(directory: Path, *, stop_at: Path) -> None:
    current = directory
    while current != stop_at and current.is_dir():
        try:
            next(current.iterdir())
        except StopIteration:
            current.rmdir()
            current = current.parent
        else:
            break


def compute_sync_plan(
    root: Path,
    specs: list[FileSpec],
    *,
    prune: bool = False,
    force: bool = False,
    unmanaged_paths: set[Path] | None = None,
) -> list[SyncAction]:
    """Compute idempotent file operations comparing desired specs against disk."""
    seen: dict[Path, FileSpec] = {}
    for spec in specs:
        if spec.relative_path in seen:
            raise ValueError(f"Duplicate synthesized target path: {spec.relative_path}")
        seen[spec.relative_path] = spec

    actions: list[SyncAction] = []
    for rel_path in sorted(seen):
        spec = seen[rel_path]
        target = root / rel_path
        rendered = render_file_content(spec)

        if not target.exists():
            actions.append(SyncAction(rel_path, spec.ownership, SyncActionKind.CREATE, rendered))
            continue

        if spec.ownership == FileOwnership.SCAFFOLD:
            actions.append(SyncAction(rel_path, spec.ownership, SyncActionKind.UNCHANGED, rendered))
            continue

        existing = target.read_text(encoding="utf-8")
        if existing == rendered:
            actions.append(SyncAction(rel_path, spec.ownership, SyncActionKind.UNCHANGED, rendered))
            continue

        reason = "" if force else (_local_edit_reason(existing) or "")
        actions.append(
            SyncAction(
                rel_path,
                spec.ownership,
                SyncActionKind.UPDATE,
                rendered,
                conflict=bool(reason),
                conflict_reason=reason,
            )
        )

    if prune:
        for orphan in find_orphaned_managed_files(root, specs, unmanaged_paths=unmanaged_paths):
            actions.append(
                SyncAction(orphan.relative_path, FileOwnership.MANAGED, SyncActionKind.DELETE, "")
            )

    return actions


def apply_sync_plan(
    root: Path, actions: list[SyncAction], *, dry_run: bool = False
) -> dict[SyncActionKind, int]:
    """Apply sync actions to disk unless dry_run=True; return counts per action kind."""
    if not dry_run:
        conflicts = [a for a in actions if a.conflict]
        if conflicts:
            raise SyncConflictError(conflicts)

    counts = {
        SyncActionKind.CREATE: 0,
        SyncActionKind.UPDATE: 0,
        SyncActionKind.UNCHANGED: 0,
        SyncActionKind.DELETE: 0,
    }
    for action in actions:
        counts[action.kind] += 1
        if dry_run or action.kind == SyncActionKind.UNCHANGED:
            continue
        target = root / action.relative_path
        if action.kind == SyncActionKind.DELETE:
            if target.is_file():
                target.unlink()
                _prune_empty_parents(target.parent, stop_at=root)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(action.rendered_content, encoding="utf-8")
    return counts


def check_managed_drift(root: Path, specs: list[FileSpec]) -> list[DriftIssue]:
    """Verify all managed files exist, carry a valid SHA-256 header, and match desired output."""
    issues: list[DriftIssue] = []
    for spec in sorted(specs, key=lambda s: s.relative_path):
        if spec.ownership != FileOwnership.MANAGED:
            continue
        target = root / spec.relative_path
        expected = render_file_content(spec)
        if not target.is_file():
            issues.append(
                DriftIssue(
                    spec.relative_path,
                    "Managed file is missing (run `dpf sync`)",
                    expected,
                )
            )
            continue

        actual = target.read_text(encoding="utf-8")
        parsed = _parse_managed_content(actual)
        if not parsed:
            issues.append(
                DriftIssue(
                    spec.relative_path,
                    "Missing dpf managed header (file was modified or overwritten)",
                    expected,
                )
            )
            continue

        recorded_hash, actual_body = parsed
        if _compute_sha256(actual_body) != recorded_hash:
            issues.append(
                DriftIssue(
                    spec.relative_path,
                    "Managed file was manually edited (checksum mismatch; run `dpf sync --force`)",
                    expected,
                )
            )
            continue

        if actual != expected:
            issues.append(
                DriftIssue(
                    spec.relative_path,
                    "Managed file is out of sync with manifest (run `dpf sync`)",
                    expected,
                )
            )

    return issues
