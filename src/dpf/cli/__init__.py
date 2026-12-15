"""Modular Click CLI package for Data Product Factory (`dpf`)."""

from __future__ import annotations

from typing import Any

import click

from dpf import __version__
from dpf.cli.core import (
    affected,
    check,
    completion,
    explore,
    init,
    lineage,
    plugins,
    sync,
    upgrade,
)
from dpf.cli.dev import dev
from dpf.cli.inspect import doctor, status
from dpf.cli.product import product
from dpf.cli.shared import GroupedCommandGroup, _install_workspace_deps


def __getattr__(name: str) -> Any:
    if name in ("UpgradeError", "perform_upgrade"):
        from dpf import upgrade as dpf_upgrade

        attr = getattr(dpf_upgrade, name)
        globals()[name] = attr
        return attr
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@click.group(cls=GroupedCommandGroup)
@click.version_option(__version__)
def main() -> None:
    """Data Product Factory (dpf) CLI."""


for _cmd in (
    init,
    sync,
    check,
    affected,
    product,
    dev,
    status,
    doctor,
    lineage,
    explore,
    plugins,
    upgrade,
    completion,
):
    main.add_command(_cmd)

__all__ = ["_install_workspace_deps", "main"]
