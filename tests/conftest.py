from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner, Result

from dpf.cli import main


@dataclass
class DpfCli:
    """Ergonomic CLI and workspace helper for tests."""

    runner: CliRunner
    repo: Path

    def run(self, *args: str, expect: int | None = 0) -> Result:
        """Invoke `dpf` against `self.repo`, asserting exit code when `expect` is set."""
        cli_args = list(args)
        if "--path" not in cli_args:
            cli_args.extend(["--path", str(self.repo)])
        result = self.runner.invoke(main, cli_args)
        if expect is not None:
            assert result.exit_code == expect, result.output
        return result

    def run_json(self, *args: str, expect: int | None = 0) -> Any:
        """Invoke `dpf` with `--json` and return the parsed JSON payload."""
        cli_args = list(args)
        if "--json" not in cli_args:
            cli_args.append("--json")
        result = self.run(*cli_args, expect=expect)
        return json.loads(result.output)

    def add(self, product: str = "billing/invoices", *args: str) -> Path:
        """Add a data product via `dpf product add` and return its product directory."""
        self.run("product", "add", product, *args)
        domain, name = product.split("/", 1)
        return self.repo / "products" / domain / name

    def edit_yaml(
        self, rel_path: str | Path, mutator: Callable[[dict[str, Any]], None]
    ) -> dict[str, Any]:
        """Load a YAML mapping under `self.repo`, apply `mutator`, write it back, and return it."""
        target = self.repo / rel_path
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
        mutator(data)
        target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        return data


@pytest.fixture()
def cli_runner() -> CliRunner:
    """Return an isolated Click `CliRunner`."""
    return CliRunner()


@pytest.fixture()
def dpf_repo(tmp_path: Path, cli_runner: CliRunner) -> DpfCli:
    """Return a `DpfCli` bound to a freshly initialized `acme` monorepo."""
    cli = DpfCli(runner=cli_runner, repo=tmp_path / "monorepo")
    cli.run("init", "acme")
    return cli


@pytest.fixture()
def dpf_product_repo(dpf_repo: DpfCli) -> tuple[DpfCli, Path]:
    """Return `(dpf_repo, product_dir)` with `billing/invoices` already added."""
    product_dir = dpf_repo.add("billing/invoices")
    return dpf_repo, product_dir
