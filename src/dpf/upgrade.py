"""Self-upgrade helper for installing the latest `dpf` release from GitHub."""

from __future__ import annotations

import importlib.metadata
import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from dpf import __version__

GITHUB_REPO = "tjirab/dpf"
GITHUB_GIT_URL = f"git+https://github.com/{GITHUB_REPO}.git"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_TAGS_API = f"https://api.github.com/repos/{GITHUB_REPO}/tags?per_page=1"
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+].+)?$")


@dataclass(frozen=True)
class UpgradeTarget:
    """Resolved GitHub ref and package specifier for `dpf upgrade`."""

    ref: str
    version_label: str
    source: str

    @property
    def package_spec(self) -> str:
        """Return the `uv tool install` package specifier for this target."""
        if self.ref == "main":
            return GITHUB_GIT_URL
        return f"{GITHUB_GIT_URL}@{self.ref}"


@dataclass(frozen=True)
class UpgradeResult:
    """Outcome of a `dpf upgrade` invocation."""

    current_version: str
    target: UpgradeTarget
    command: list[str]
    upgraded: bool
    already_up_to_date: bool
    output: str = ""


class UpgradeError(RuntimeError):
    """Raised when resolving or installing a `dpf` upgrade fails."""

    def __init__(self, message: str, *, hint: str = "") -> None:
        self.hint = hint
        super().__init__(message)


def _fetch_json(url: str, *, timeout_s: float = 10.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "dpf-cli",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _normalize_tag(version: str) -> tuple[str, str]:
    cleaned = version.strip()
    if not cleaned:
        raise ValueError("Version/ref must not be empty.")
    if _SEMVER_RE.fullmatch(cleaned):
        return f"v{cleaned}", cleaned
    return cleaned, cleaned.lstrip("v") or cleaned


def resolve_upgrade_target(
    *,
    version: str | None = None,
    edge: bool = False,
    timeout_s: float = 10.0,
) -> UpgradeTarget:
    """Resolve the target GitHub release tag or branch to install."""
    if edge and version is not None:
        raise ValueError("Cannot combine --edge and --version.")
    if edge:
        return UpgradeTarget(ref="main", version_label="main", source="branch")
    if version is not None:
        ref, label = _normalize_tag(version)
        return UpgradeTarget(ref=ref, version_label=label, source="explicit")

    try:
        release = _fetch_json(GITHUB_LATEST_RELEASE_API, timeout_s=timeout_s)
        if isinstance(release, dict) and release.get("tag_name"):
            tag = str(release["tag_name"])
            return UpgradeTarget(ref=tag, version_label=tag.lstrip("v") or tag, source="release")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise UpgradeError(
                f"GitHub API request failed ({exc.code}) while checking latest release.",
                hint="Pass --edge to install from main, or --version <tag>.",
            ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        raise UpgradeError(
            f"Failed to query latest GitHub release for {GITHUB_REPO}: {exc}",
            hint="Pass --edge to install from main, or --version <tag>.",
        ) from exc

    # No formal GitHub Release yet: fall back to the newest tag, or `main` if untagged.
    try:
        tags = _fetch_json(GITHUB_TAGS_API, timeout_s=timeout_s)
        if isinstance(tags, list) and tags and isinstance(tags[0], dict) and tags[0].get("name"):
            tag = str(tags[0]["name"])
            return UpgradeTarget(ref=tag, version_label=tag.lstrip("v") or tag, source="tag")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        raise UpgradeError(
            f"Failed to query GitHub tags for {GITHUB_REPO}: {exc}",
            hint="Pass --edge to install from main, or --version <tag>.",
        ) from exc

    return UpgradeTarget(ref="main", version_label="main", source="main-fallback")


def detect_editable_install() -> str | None:
    """Return the local checkout URL if `dpf` is installed in editable mode."""
    try:
        raw = importlib.metadata.distribution("dpf").read_text("direct_url.json")
    except Exception:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if (
        isinstance(data, dict)
        and isinstance(data.get("dir_info"), dict)
        and data["dir_info"].get("editable")
    ):
        return str(data.get("url") or "editable checkout")
    return None


def perform_upgrade(
    *,
    current_version: str = __version__,
    version: str | None = None,
    edge: bool = False,
    check_only: bool = False,
    force: bool = False,
    dry_run: bool = False,
    timeout_s: float = 10.0,
) -> UpgradeResult:
    """Check for or install the latest `dpf` version via `uv tool install`."""
    target = resolve_upgrade_target(version=version, edge=edge, timeout_s=timeout_s)
    command = ["uv", "tool", "install", "--force", "--upgrade", target.package_spec]
    already_up_to_date = target.version_label == current_version and not edge

    if check_only or dry_run or (already_up_to_date and not force):
        return UpgradeResult(
            current_version=current_version,
            target=target,
            command=command,
            upgraded=False,
            already_up_to_date=already_up_to_date,
        )

    editable_url = detect_editable_install()
    if editable_url and not force:
        raise UpgradeError(
            f"dpf is running from an editable local checkout ({editable_url}).",
            hint="Run `git pull` in your checkout, or pass `--force` to update the global uv tool.",
        )

    if shutil.which("uv") is None:
        raise UpgradeError(
            "`uv` executable not found in PATH.",
            hint="Install uv from https://docs.astral.sh/uv/ and retry.",
        )

    proc = subprocess.run(command, check=False, capture_output=True, text=True)
    output = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    if proc.returncode != 0:
        raise UpgradeError(
            f"`uv tool install` failed (exit code {proc.returncode}):\n{output or '(no output)'}",
            hint=f"Try running directly: {' '.join(command)}",
        )

    return UpgradeResult(
        current_version=current_version,
        target=target,
        command=command,
        upgraded=True,
        already_up_to_date=False,
        output=output,
    )
