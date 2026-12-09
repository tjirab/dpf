"""Idempotent file synthesizer and SHA-256 managed-file drift detector."""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from dpf.ir import FileOwnership, FileSpec

_HEADER_RE = re.compile(r"^(?:#|--)\s+DO NOT EDIT - Managed by dpf \(sha256:([0-9a-f]{64})\)\n")


class SyncActionKind(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    UNCHANGED = "unchanged"


@dataclass(frozen=True)
class SyncAction:
    relative_path: Path
    ownership: FileOwnership
    kind: SyncActionKind
    rendered_content: str


@dataclass(frozen=True)
class DriftIssue:
    relative_path: Path
    reason: str
    expected_content: str = ""


def compute_unified_diff(root: Path, relative_path: Path, expected_content: str) -> str:
    """Compute unified diff between existing file on disk and expected content."""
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
    prefix = _comment_prefix(spec.relative_path)
    return f"{prefix} DO NOT EDIT - Managed by dpf (sha256:{digest})\n{body}"


def compute_sync_plan(root: Path, specs: list[FileSpec]) -> list[SyncAction]:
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
        kind = SyncActionKind.UNCHANGED if existing == rendered else SyncActionKind.UPDATE
        actions.append(SyncAction(rel_path, spec.ownership, kind, rendered))

    return actions


def apply_sync_plan(
    root: Path, actions: list[SyncAction], *, dry_run: bool = False
) -> dict[SyncActionKind, int]:
    """Apply sync actions to disk unless dry_run=True; return counts per action kind."""
    counts = {
        SyncActionKind.CREATE: 0,
        SyncActionKind.UPDATE: 0,
        SyncActionKind.UNCHANGED: 0,
    }
    for action in actions:
        counts[action.kind] += 1
        if dry_run or action.kind == SyncActionKind.UNCHANGED:
            continue
        target = root / action.relative_path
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
        match = _HEADER_RE.match(actual)
        if not match:
            issues.append(
                DriftIssue(
                    spec.relative_path,
                    "Missing dpf managed header (file was modified or overwritten)",
                    expected,
                )
            )
            continue

        recorded_hash = match.group(1)
        actual_body = actual[match.end() :]
        if _compute_sha256(actual_body) != recorded_hash:
            issues.append(
                DriftIssue(
                    spec.relative_path,
                    "Managed file was manually edited (checksum mismatch; run `dpf sync`)",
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
