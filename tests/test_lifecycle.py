from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.lifecycle import (
    LifecycleError,
    add_capability,
    load_manifest_roundtrip,
    remove_capability,
)
from dpf.ux import EXIT_RUNTIME_ERROR, EXIT_VALIDATION_ERROR


def _init_workspace(
    runner: CliRunner,
    repo: Path,
    *,
    transform_engine: str = "sqlmesh",
) -> None:
    res = runner.invoke(
        main,
        [
            "init",
            "acme",
            "--path",
            str(repo),
            "--transform-engine",
            transform_engine,
        ],
    )
    assert res.exit_code == 0, res.output


def _add_product(
    runner: CliRunner,
    repo: Path,
    product: str = "billing/invoices",
    *extra: str,
) -> None:
    res = runner.invoke(
        main,
        ["product", "add", product, "--no-install", "--path", str(repo), *extra],
    )
    assert res.exit_code == 0, res.output


def test_comment_preservation_across_lifecycle_and_eject(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    _init_workspace(runner, repo)
    _add_product(runner, repo, "billing/invoices")

    manifest_path = repo / "products" / "billing" / "invoices" / "data-product.yaml"
    original = manifest_path.read_text(encoding="utf-8")
    commented = (
        "# Product-level comment\n"
        + original.replace(
            "owner: data-team@example.com",
            "owner: data-team@example.com # team contact",
        )
    )
    manifest_path.write_text(commented, encoding="utf-8")

    # Add BI, add mart, update owner, remove BI, eject — comments must survive every step
    assert (
        runner.invoke(
            main, ["product", "capability", "add", "billing/invoices", "bi", "--path", str(repo)]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "mart",
                "add",
                "billing/invoices",
                "mart_payments",
                "--unique-key",
                "payment_id",
                "--not-null",
                "payment_id",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "update",
                "billing/invoices",
                "--owner",
                "@billing/data",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            ["product", "capability", "remove", "billing/invoices", "bi", "--path", str(repo)],
        ).exit_code
        == 0
    )

    text_after = manifest_path.read_text(encoding="utf-8")
    assert "# Product-level comment" in text_after
    assert "# team contact" in text_after
    assert "@billing/data" in text_after

    assert (
        runner.invoke(main, ["product", "eject", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    text_ejected = manifest_path.read_text(encoding="utf-8")
    assert "# Product-level comment" in text_ejected
    assert "# team contact" in text_ejected


def test_load_manifest_roundtrip_errors(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("capabilities: [unclosed\n", encoding="utf-8")
    with pytest.raises(LifecycleError) as exc_parse:
        load_manifest_roundtrip(bad_yaml)
    assert exc_parse.value.exit_code == EXIT_RUNTIME_ERROR

    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- item1\n- item2\n", encoding="utf-8")
    with pytest.raises(LifecycleError) as exc_map:
        load_manifest_roundtrip(list_yaml)
    assert "Expected YAML mapping" in exc_map.value.message


def test_dpf_add_bi_api_consume_parity_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    _init_workspace(runner, repo)
    _add_product(runner, repo, "billing/invoices")

    # Non-interactive add with --bi, --api, and --consume (no ingest/transform/export)
    res = runner.invoke(
        main,
        [
            "product",
            "add",
            "analytics/dashboard",
            "--no-ingest",
            "--no-transform",
            "--no-export",
            "--bi",
            "--bi-title",
            "Billing UI",
            "--bi-port",
            "8510",
            "--api",
            "--api-title",
            "Billing API",
            "--api-port",
            "8010",
            "--consume",
            "billing/invoices.mart_invoices",
            "--no-install",
            "--path",
            str(repo),
        ],
    )
    assert res.exit_code == 0, res.output
    assert (repo / "products" / "analytics" / "dashboard" / "bi" / "app.py").is_file()
    assert (repo / "products" / "analytics" / "dashboard" / "api" / "main.py").is_file()
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    # No capabilities selected -> ClickException
    res_none = runner.invoke(
        main,
        [
            "product",
            "add",
            "sales/empty",
            "--no-ingest",
            "--no-transform",
            "--no-export",
            "--path",
            str(repo),
        ],
    )
    assert res_none.exit_code != 0
    assert "Select at least one capability" in res_none.output

    # Policy validation failure (BI without consumes or marts) fails without writing file
    res_pol = runner.invoke(
        main,
        [
            "product",
            "add",
            "sales/broken",
            "--no-ingest",
            "--no-transform",
            "--no-export",
            "--bi",
            "--path",
            str(repo),
        ],
    )
    assert res_pol.exit_code == EXIT_VALIDATION_ERROR
    assert not (repo / "products" / "sales" / "broken" / "data-product.yaml").exists()

    # Invalid consume ref -> ClickException without writing file
    res_bad_ref = runner.invoke(
        main,
        [
            "product",
            "add",
            "sales/badref",
            "--no-ingest",
            "--no-transform",
            "--no-export",
            "--bi",
            "--consume",
            "not-a-valid-ref",
            "--path",
            str(repo),
        ],
    )
    assert res_bad_ref.exit_code != 0
    assert not (repo / "products" / "sales" / "badref" / "data-product.yaml").exists()

    # Interactive add with available upstream marts
    prompts = iter(
        [
            "finance/reporting",
            "@finance/team",
            "fin",
            "billing/invoices.mart_invoices",
        ]
    )
    confirms = iter([False, False, False, True, False, False])  # bi=True, install=False
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(prompts))
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: next(confirms))
    res_int = runner.invoke(main, ["product", "add", "--interactive", "--path", str(repo)])
    assert res_int.exit_code == 0, res_int.output
    fin_dp = yaml.safe_load(
        (repo / "products" / "finance" / "reporting" / "data-product.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert fin_dp["consumes"] == ["billing/invoices.mart_invoices"]
    assert fin_dp["capabilities"]["bi"]["provider"] == "streamlit"


def test_capability_add_remove_all_capabilities_and_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    _init_workspace(runner, repo)
    _add_product(runner, repo, "billing/invoices", "--no-ingest", "--no-export")

    # Dry-run with diff does not mutate disk
    res_dry = runner.invoke(
        main,
        [
            "product",
            "capability",
            "add",
            "billing/invoices",
            "bi",
            "--dry-run",
            "--diff",
            "--path",
            str(repo),
        ],
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert "(dry-run)" in res_dry.output
    assert "bi:" in res_dry.output
    assert not (repo / "products" / "billing" / "invoices" / "bi" / "app.py").exists()

    # Add ingestion with --no-primary-key via JSON output + mocked --install
    installed_roots: list[Path] = []
    monkeypatch.setattr("dpf.cli._install_workspace_deps", lambda r: installed_roots.append(r))
    res_ing = runner.invoke(
        main,
        [
            "product",
            "capability",
            "add",
            "billing/invoices",
            "ingestion",
            "--write-disposition",
            "append",
            "--no-primary-key",
            "--install",
            "--json",
            "--path",
            str(repo),
        ],
    )
    assert res_ing.exit_code == 0, res_ing.output
    payload_ing = json.loads(res_ing.output)
    assert payload_ing["ok"] is True
    assert payload_ing["action"] == "capability.add"
    assert payload_ing["sync"]["deps_synced"] is True
    assert installed_roots == [repo]

    # Add export + api + bi (interactive Confirm.ask for uv sync on bi)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: False)
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "export",
                "-o",
                "txt",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "api",
                "--api-port",
                "8088",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            ["product", "capability", "add", "billing/invoices", "bi", "--path", str(repo)],
        ).exit_code
        == 0
    )

    # All 5 capabilities enabled -> interactive `product capability add` reports clean error
    res_all = runner.invoke(
        main,
        ["product", "capability", "add", "billing/invoices", "--interactive", "--path", str(repo)],
    )
    assert res_all.exit_code == EXIT_VALIDATION_ERROR
    assert "already enabled" in res_all.output

    # Adding already-enabled capability explicitly fails cleanly
    res_dup = runner.invoke(
        main,
        ["product", "capability", "add", "billing/invoices", "bi", "--json", "--path", str(repo)],
    )
    assert res_dup.exit_code == EXIT_VALIDATION_ERROR
    assert json.loads(res_dup.output)["ok"] is False

    # Removing transformation while export/bi/api still need its marts fails atomically
    res_blocked = runner.invoke(
        main,
        [
            "product",
            "capability",
            "remove",
            "billing/invoices",
            "transformation",
            "-o",
            "txt",
            "--path",
            str(repo),
        ],
    )
    assert res_blocked.exit_code == EXIT_VALIDATION_ERROR
    assert "POLICY\t" in res_blocked.output

    # Remove bi: managed file bi/dpf_marts.py is pruned, user file bi/app.py is preserved & warned
    res_rm_bi = runner.invoke(
        main,
        ["product", "capability", "remove", "billing/invoices", "bi", "--path", str(repo)],
    )
    assert res_rm_bi.exit_code == 0, res_rm_bi.output
    assert "Preserved user-owned files" in res_rm_bi.output
    assert not (repo / "products" / "billing" / "invoices" / "bi" / "dpf_marts.py").exists()
    assert (repo / "products" / "billing" / "invoices" / "bi" / "app.py").is_file()

    # Remove with --no-prune warns about orphaned managed file
    res_rm_api = runner.invoke(
        main,
        [
            "product",
            "capability",
            "remove",
            "billing/invoices",
            "api",
            "--no-prune",
            "-o",
            "txt",
            "--path",
            str(repo),
        ],
    )
    assert res_rm_api.exit_code == 0, res_rm_api.output
    assert "ORPHAN\tmanaged\tproducts/billing/invoices/api/dpf_marts.py" in res_rm_api.output

    # Interactive confirm=True triggers uv sync when --install omitted
    readd_prompts = iter(["Re-added API", "8089"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(readd_prompts))
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: True)
    res_readd = runner.invoke(
        main,
        [
            "product",
            "capability",
            "add",
            "billing/invoices",
            "api",
            "--interactive",
            "--path",
            str(repo),
        ],
    )
    assert res_readd.exit_code == 0, res_readd.output
    assert len(installed_roots) == 2

    # Unknown capability via lifecycle API
    with pytest.raises(LifecycleError):
        add_capability(repo, "billing/invoices", "unknown_cap", {})
    with pytest.raises(LifecycleError):
        remove_capability(repo, "billing/invoices", "unknown_cap")

    # Removing non-enabled capability fails
    res_not_enabled = runner.invoke(
        main,
        ["product", "capability", "remove", "billing/invoices", "bi", "--path", str(repo)],
    )
    assert res_not_enabled.exit_code == EXIT_VALIDATION_ERROR

    # Cannot remove last capability
    _add_product(runner, repo, "sales/only_ing", "--no-transform", "--no-export")
    res_last = runner.invoke(
        main,
        ["product", "capability", "remove", "sales/only_ing", "ingestion", "--path", str(repo)],
    )
    assert res_last.exit_code == EXIT_VALIDATION_ERROR
    assert "at least one capability" in res_last.output.lower()


def test_capability_interactive_prompts_for_all_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    _init_workspace(runner, repo, transform_engine="both")
    _add_product(runner, repo, "core/seed")
    _add_product(
        runner,
        repo,
        "billing/invoices",
        "--no-ingest",
        "--no-transform",
        "--no-export",
        "--bi",
        "--consume",
        "core/seed.mart_seed",
    )

    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: False)

    # Interactive ingestion
    ing_prompts = iter(["ingestion", "custom", "custom_inv", "inv_rows", "append", "", ""])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(ing_prompts))
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "--interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Interactive transformation on multi-engine platform
    tr_prompts = iter(["transformation", "dbt", "mart_inv_one"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(tr_prompts))
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "--interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Add a second mart so export prompt uses select_one across multiple marts
    assert (
        runner.invoke(
            main,
            ["product", "mart", "add", "billing/invoices", "mart_inv_two", "--path", str(repo)],
        ).exit_code
        == 0
    )

    # Interactive export with webhook destination -> prompts endpointEnv
    exp_prompts = iter(
        ["export", "mart_inv_two", "inv-webhook", "webhook", "jsonl", "MY_WEBHOOK_ENV"]
    )
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(exp_prompts))
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "--interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Interactive api
    api_prompts = iter(["api", "Inv API", "8090"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(api_prompts))
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "--interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Interactive capability remove (remove api)
    rm_prompts = iter(["api"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(rm_prompts))
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "remove",
                "billing/invoices",
                "--interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Non-interactive missing capability argument fails cleanly
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "--non-interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        != 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "remove",
                "billing/invoices",
                "--non-interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        != 0
    )


def test_update_command_flags_and_interactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    _init_workspace(runner, repo)
    _add_product(runner, repo, "core/users")
    _add_product(runner, repo, "billing/invoices")

    # Add bi, api, and consume via canonical subcommands; update metadata + schedule
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "bi",
                "--bi-title",
                "Invoices BI",
                "--bi-port",
                "8505",
                "--no-install",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "billing/invoices",
                "api",
                "--api-port",
                "8005",
                "--no-install",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "add",
                "billing/invoices",
                "core/users.mart_users",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    res = runner.invoke(
        main,
        [
            "product",
            "update",
            "billing/invoices",
            "--owner",
            "@billing/owners",
            "--add-tag",
            "tier-1",
            "--remove-tag",
            "core",
            "--schedule",
            "*/15 * * * *",
            "--path",
            str(repo),
        ],
    )
    assert res.exit_code == 0, res.output

    # Update settings of existing bi/api/ingestion
    res_patch = runner.invoke(
        main,
        [
            "product",
            "update",
            "billing/invoices",
            "--bi-port",
            "8506",
            "--bi-title",
            "",
            "--api-port",
            "8006",
            "--api-title",
            "New API",
            "--schedule",
            "",
            "--no-sync",
            "--path",
            str(repo),
        ],
    )
    assert res_patch.exit_code == 0, res_patch.output
    dp = yaml.safe_load(
        (repo / "products" / "billing" / "invoices" / "data-product.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert dp["metadata"]["owner"] == "@billing/owners"
    assert dp["metadata"]["tags"] == ["tier-1"]
    assert dp["capabilities"]["bi"]["port"] == 8506
    assert "title" not in dp["capabilities"]["bi"]
    assert dp["capabilities"]["api"]["title"] == "New API"
    assert "schedule" not in dp["capabilities"]["ingestion"]

    # Error cases: non-interactive without flags, missing product, unknown tag
    assert (
        runner.invoke(
            main,
            ["product", "update", "billing/invoices", "--non-interactive", "--path", str(repo)],
        ).exit_code
        != 0
    )
    assert (
        runner.invoke(
            main, ["product", "update", "--non-interactive", "--path", str(repo)]
        ).exit_code
        != 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "update",
                "billing/invoices",
                "--remove-tag",
                "missing",
                "--path",
                str(repo),
            ],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )

    # Interactive update with omitted PRODUCT (prompts select_one -> slim prompt_update_options)
    upd_prompts = iter(
        [
            "billing/invoices",
            "@billing/v2",
            "tier-1,finance",
            "0 * * * *",
            "Invoices BI v2",
            "8512",
            "Invoices API v2",
            "8012",
        ]
    )
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(upd_prompts))
    res_int = runner.invoke(main, ["product", "update", "--interactive", "--path", str(repo)])
    assert res_int.exit_code == 0, res_int.output
    dp_after = yaml.safe_load(
        (repo / "products" / "billing" / "invoices" / "data-product.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert dp_after["metadata"]["owner"] == "@billing/v2"
    assert dp_after["metadata"]["tags"] == ["tier-1", "finance"]
    assert dp_after["capabilities"]["ingestion"]["schedule"] == "0 * * * *"
    assert dp_after["capabilities"]["bi"]["port"] == 8512
    assert dp_after["capabilities"]["api"]["port"] == 8012

    # Interactive update on BI-only product skips ingestion/api prompts cleanly
    _add_product(
        runner,
        repo,
        "analytics/bi_only",
        "--no-ingest",
        "--no-transform",
        "--no-export",
        "--bi",
        "--consume",
        "core/users.mart_users",
    )
    upd_bi_prompts = iter(
        [
            "@analytics/team",
            "core,bi",
            "BI Only Title",
            "8515",
        ]
    )
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(upd_bi_prompts))
    res_bi_only = runner.invoke(
        main, ["product", "update", "analytics/bi_only", "--interactive", "--path", str(repo)]
    )
    assert res_bi_only.exit_code == 0, res_bi_only.output


def test_mart_consume_source_and_export_target_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    _init_workspace(runner, repo)
    _add_product(runner, repo, "core/upstream")
    _add_product(runner, repo, "billing/invoices")

    # 1. Mart lifecycle
    assert (
        runner.invoke(
            main,
            ["product", "mart", "add", "billing/invoices", "mart_summary", "--path", str(repo)],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            ["product", "mart", "add", "billing/invoices", "mart_summary", "--path", str(repo)],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )
    assert (
        runner.invoke(
            main,
            ["product", "mart", "remove", "billing/invoices", "mart_summary", "--path", str(repo)],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            ["product", "mart", "remove", "billing/invoices", "mart_summary", "--path", str(repo)],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )
    # Cannot remove mart_invoices because export target references it
    assert (
        runner.invoke(
            main,
            ["product", "mart", "remove", "billing/invoices", "mart_invoices", "--path", str(repo)],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )

    # 2. Consume lifecycle (flags + interactive)
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "add",
                "billing/invoices",
                "core/upstream.mart_upstream",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "add",
                "billing/invoices",
                "core/upstream.mart_upstream",
                "--path",
                str(repo),
            ],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "remove",
                "billing/invoices",
                "core/upstream.mart_upstream",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "remove",
                "billing/invoices",
                "core/upstream.mart_upstream",
                "--path",
                str(repo),
            ],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )

    # Interactive consume add & remove
    c_prompts = iter(["core/upstream.mart_upstream", "core/upstream.mart_upstream"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(c_prompts))
    assert (
        runner.invoke(
            main,
            ["product", "consume", "add", "billing/invoices", "--interactive", "--path", str(repo)],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "remove",
                "billing/invoices",
                "--interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "remove",
                "billing/invoices",
                "--interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )
    assert (
        runner.invoke(
            main,
            ["product", "consume", "add", "billing/invoices", "bad_ref", "--path", str(repo)],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )

    # 3. Source & resource lifecycle (single source -> multi-source promotion & removal)
    assert (
        runner.invoke(
            main,
            [
                "product",
                "source",
                "add-resource",
                "billing/invoices",
                "credit_notes",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        repo / "products" / "billing" / "invoices" / "ingest" / "resources" / "credit_notes.py"
    ).is_file()
    assert (
        runner.invoke(
            main,
            [
                "product",
                "source",
                "add-resource",
                "billing/invoices",
                "credit_notes",
                "--path",
                str(repo),
            ],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "source",
                "add",
                "billing/invoices",
                "stripe",
                "--type",
                "verified",
                "--resource",
                "payments",
                "--write-disposition",
                "append",
                "--no-primary-key",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    # Multi-source disambiguation error when --source omitted on add-resource
    res_ambig = runner.invoke(
        main,
        ["product", "source", "add-resource", "billing/invoices", "refunds", "--path", str(repo)],
    )
    assert res_ambig.exit_code == EXIT_VALIDATION_ERROR
    assert "multiple ingestion sources" in res_ambig.output

    assert (
        runner.invoke(
            main,
            [
                "product",
                "source",
                "add-resource",
                "billing/invoices",
                "refunds",
                "--source",
                "stripe",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "source",
                "remove-resource",
                "billing/invoices",
                "credit_notes",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    # Remove original custom source -> preserves ingest/source.py & ingest/resources/invoices.py
    res_rm_src = runner.invoke(
        main,
        [
            "product",
            "source",
            "remove",
            "billing/invoices",
            "billing_invoices_source",
            "--path",
            str(repo),
        ],
    )
    assert res_rm_src.exit_code == 0, res_rm_src.output
    assert "Preserved user-owned files" in res_rm_src.output
    # Cannot remove last source
    assert (
        runner.invoke(
            main,
            ["product", "source", "remove", "billing/invoices", "stripe", "--path", str(repo)],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )

    # 4. Export target lifecycle
    assert (
        runner.invoke(
            main,
            [
                "product",
                "export-target",
                "add",
                "billing/invoices",
                "crm-webhook",
                "--from-mart",
                "mart_invoices",
                "--destination",
                "webhook",
                "--format",
                "jsonl",
                "--endpoint-env",
                "CRM_WEBHOOK_URL",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (repo / "products" / "billing" / "invoices" / "export" / "sink.py").is_file()
    assert (
        runner.invoke(
            main,
            [
                "product",
                "export-target",
                "add",
                "billing/invoices",
                "crm-webhook",
                "--from-mart",
                "mart_invoices",
                "--path",
                str(repo),
            ],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "export-target",
                "remove",
                "billing/invoices",
                "crm-webhook",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    # Cannot remove last target
    assert (
        runner.invoke(
            main,
            [
                "product",
                "export-target",
                "remove",
                "billing/invoices",
                "billing-invoices-export",
                "--path",
                str(repo),
            ],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )


def test_remove_product_and_error_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    _init_workspace(runner, repo)
    _add_product(runner, repo, "core/users")
    _add_product(
        runner,
        repo,
        "analytics/retention",
        "--no-ingest",
        "--consume",
        "core/users.mart_users",
    )

    # Cannot remove core/users while analytics/retention consumes its mart
    res_dep = runner.invoke(
        main, ["product", "remove", "core/users", "--yes", "--json", "--path", str(repo)]
    )
    assert res_dep.exit_code == EXIT_VALIDATION_ERROR
    assert json.loads(res_dep.output)["policy_violations"]

    # Remove analytics/retention dry-run leaves everything intact
    res_dry = runner.invoke(
        main,
        ["product", "remove", "analytics/retention", "--dry-run", "--diff", "--path", str(repo)],
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert (repo / "products" / "analytics" / "retention" / "data-product.yaml").is_file()

    # Interactive cancel on remove
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: False)
    res_cancel = runner.invoke(
        main, ["product", "remove", "analytics/retention", "--interactive", "--path", str(repo)]
    )
    assert res_cancel.exit_code == 0
    assert "Cancelled" in res_cancel.output
    assert (repo / "products" / "analytics" / "retention" / "data-product.yaml").is_file()

    # Remove analytics/retention safely (default preserves user files, prunes managed + workflow)
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: True)
    res_rm_safe = runner.invoke(
        main, ["product", "remove", "analytics/retention", "--interactive", "--path", str(repo)]
    )
    assert res_rm_safe.exit_code == 0, res_rm_safe.output
    assert not (repo / "products" / "analytics" / "retention" / "data-product.yaml").exists()
    assert not (repo / ".github" / "workflows" / "product-analytics-retention.yml").exists()
    assert (
        repo
        / "products"
        / "analytics"
        / "retention"
        / "transform"
        / "models"
        / "marts"
        / "mart_retention.sql"
    ).is_file()

    # Now core/users can be removed completely with --delete-files
    res_rm_all = runner.invoke(
        main,
        [
            "product",
            "remove",
            "core/users",
            "--delete-files",
            "--yes",
            "--json",
            "--path",
            str(repo),
        ],
    )
    assert res_rm_all.exit_code == 0, res_rm_all.output
    assert not (repo / "products" / "core" / "users").exists()
    assert not (repo / "products" / "core").exists()
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    # Ejected product guard: blocks mutations, allows remove
    _add_product(runner, repo, "sales/ejected_prod")
    assert (
        runner.invoke(
            main, ["product", "eject", "sales/ejected_prod", "--path", str(repo)]
        ).exit_code
        == 0
    )
    res_ej = runner.invoke(
        main,
        ["product", "capability", "add", "sales/ejected_prod", "bi", "--path", str(repo)],
    )
    assert res_ej.exit_code == EXIT_VALIDATION_ERROR
    assert "ejected" in res_ej.output.lower()
    assert (
        runner.invoke(
            main,
            [
                "product",
                "remove",
                "sales/ejected_prod",
                "--delete-files",
                "--yes",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Missing product / missing workspace errors across outputs
    res_missing = runner.invoke(
        main, ["product", "capability", "add", "missing/prod", "bi", "--path", str(repo)]
    )
    assert res_missing.exit_code == EXIT_RUNTIME_ERROR
    res_no_ws = runner.invoke(
        main,
        [
            "product",
            "remove",
            "missing/prod",
            "--yes",
            "--json",
            "--path",
            str(tmp_path / "nowhere"),
        ],
    )
    assert res_no_ws.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(res_no_ws.output)["ok"] is False


def test_lifecycle_edge_cases_and_full_branch_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpf.lifecycle import (
        add_export_target,
        add_ingestion_resource,
        add_ingestion_source,
        add_mart,
        build_api_dict,
        build_bi_dict,
        build_export_target_dict,
        build_source_dict,
        remove_export_target,
        remove_ingestion_resource,
        remove_ingestion_source,
        remove_mart,
        update_product,
    )

    runner = CliRunner()
    empty_repo = tmp_path / "empty_repo"
    _init_workspace(runner, empty_repo)

    # Interactive update on repo with no products & missing repo
    assert (
        runner.invoke(
            main, ["product", "update", "--interactive", "--path", str(empty_repo)]
        ).exit_code
        != 0
    )
    assert (
        runner.invoke(
            main, ["product", "update", "--interactive", "--path", str(tmp_path / "no_plat")]
        ).exit_code
        != 0
    )

    repo = tmp_path / "monorepo"
    _init_workspace(runner, repo, transform_engine="both")
    _add_product(runner, repo, "core/base", "--no-ingest", "--no-export")
    _add_product(
        runner,
        repo,
        "sales/orders",
        "--no-ingest",
        "--no-transform",
        "--no-export",
        "--api",
        "--consume",
        "core/base.mart_base",
    )

    # Interactive BI capability add (covers prompt_capability_config bi branch)
    bi_prompts = iter(["bi", "Orders BI", "8509"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(bi_prompts))
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: False)
    assert (
        runner.invoke(
            main,
            ["product", "capability", "add", "sales/orders", "--interactive", "--path", str(repo)],
        ).exit_code
        == 0
    )

    # Table-mode orphan warning when removing capability with --no-prune
    res_no_prune_tbl = runner.invoke(
        main,
        [
            "product",
            "capability",
            "remove",
            "sales/orders",
            "bi",
            "--no-prune",
            "--path",
            str(repo),
        ],
    )
    assert res_no_prune_tbl.exit_code == 0, res_no_prune_tbl.output
    assert "Orphaned managed files" in res_no_prune_tbl.output
    assert runner.invoke(main, ["sync", "--prune", "--path", str(repo)]).exit_code == 0

    # Non-interactive transformation add with --transform-engine dbt + --no-sync
    res_tr = runner.invoke(
        main,
        [
            "product",
            "capability",
            "add",
            "sales/orders",
            "transformation",
            "--transform-engine",
            "dbt",
            "--no-sync",
            "--path",
            str(repo),
        ],
    )
    assert res_tr.exit_code == 0, res_tr.output

    # Removing capability whose directory was never synthesized hits missing-dir branch
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "remove",
                "sales/orders",
                "transformation",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Consume missing args (non-interactive) + no additional upstreams (interactive)
    assert (
        runner.invoke(
            main,
            ["product", "consume", "add", "sales/orders", "--non-interactive", "--path", str(repo)],
        ).exit_code
        != 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "remove",
                "sales/orders",
                "--non-interactive",
                "--path",
                str(repo),
            ],
        ).exit_code
        != 0
    )
    res_no_more = runner.invoke(
        main, ["product", "consume", "add", "sales/orders", "--interactive", "--path", str(repo)]
    )
    assert res_no_more.exit_code == EXIT_VALIDATION_ERROR
    assert "No additional upstream marts" in res_no_more.output

    # Symlink inside product dir is skipped safely by _find_leftover_user_files
    orders_dir = repo / "products" / "sales" / "orders"
    symlink_file = orders_dir / "link.txt"
    symlink_file.symlink_to(orders_dir / "data-product.yaml")
    assert (
        runner.invoke(
            main, ["product", "remove", "sales/orders", "--dry-run", "--path", str(repo)]
        ).exit_code
        == 0
    )
    symlink_file.unlink()

    # Lifecycle API error & edge branches on products without capabilities
    with pytest.raises(LifecycleError):
        add_capability(repo, "sales/orders", "bi", build_bi_dict(port=99999))
    with pytest.raises(LifecycleError):
        add_mart(repo, "sales/orders", "mart_x")
    with pytest.raises(LifecycleError):
        remove_mart(repo, "sales/orders", "mart_x")
    with pytest.raises(LifecycleError):
        add_ingestion_source(repo, "sales/orders", build_source_dict("s1"))
    with pytest.raises(LifecycleError):
        remove_ingestion_source(repo, "sales/orders", "s1")
    with pytest.raises(LifecycleError):
        add_ingestion_resource(repo, "sales/orders", "r1")
    with pytest.raises(LifecycleError):
        remove_ingestion_resource(repo, "sales/orders", "r1")
    with pytest.raises(LifecycleError):
        add_export_target(
            repo, "sales/orders", build_export_target_dict("t1", from_mart="mart_x")
        )
    with pytest.raises(LifecycleError):
        remove_export_target(repo, "sales/orders", "t1")

    # Add ingestion + export to sales/orders and exercise multi-source / resource / update edges
    assert (
        runner.invoke(
            main,
            ["product", "capability", "add", "sales/orders", "ingestion", "--path", str(repo)],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            ["product", "source", "add", "sales/orders", "src_two", "--path", str(repo)],
        ).exit_code
        == 0
    )
    # 3rd source hits `ing.setdefault("sources", []).append(...)`
    assert (
        runner.invoke(
            main,
            ["product", "source", "add", "sales/orders", "src_three", "--path", str(repo)],
        ).exit_code
        == 0
    )
    # Duplicate source via CLI
    assert (
        runner.invoke(
            main,
            ["product", "source", "add", "sales/orders", "src_two", "--path", str(repo)],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )
    # Missing source / resource / last-resource removal errors
    with pytest.raises(LifecycleError):
        remove_ingestion_source(repo, "sales/orders", "nonexistent")
    with pytest.raises(LifecycleError):
        add_ingestion_resource(repo, "sales/orders", "r_bad", source_name="nonexistent")
    with pytest.raises(LifecycleError):
        remove_ingestion_resource(repo, "sales/orders", "nonexistent")
    with pytest.raises(LifecycleError):
        remove_ingestion_resource(repo, "sales/orders", "src_two", source_name="src_three")
    res_last_res = runner.invoke(
        main,
        [
            "product",
            "source",
            "remove-resource",
            "sales/orders",
            "src_two",
            "--source",
            "src_two",
            "--path",
            str(repo),
        ],
    )
    assert res_last_res.exit_code == EXIT_VALIDATION_ERROR

    # Update product edge cases: tags missing key, invalid consumes, clear consumes, cap errors
    orders_manifest = orders_dir / "data-product.yaml"
    raw_orders = yaml.safe_load(orders_manifest.read_text(encoding="utf-8"))
    del raw_orders["metadata"]["tags"]
    res_add_tag_no_key = update_product(
        repo,
        "sales/orders",
        add_tags=["fresh"],
        set_consumes=["core/base.mart_base"],
        dry_run=True,
    )
    assert res_add_tag_no_key.dry_run
    orders_manifest.write_text(yaml.safe_dump(raw_orders, sort_keys=False), encoding="utf-8")
    # Update with add_tags when metadata.tags was absent (in-memory) & clear consumes
    with pytest.raises(LifecycleError):
        update_product(repo, "sales/orders", add_consumes=["bad-ref"])
    with pytest.raises(LifecycleError):
        update_product(repo, "sales/orders", remove_capabilities=["export"])
    with pytest.raises(LifecycleError):
        update_product(repo, "sales/orders", add_capabilities={"api": build_api_dict()})
    with pytest.raises(LifecycleError):
        update_product(repo, "sales/orders", capability_updates={"bi": {"port": 8555}})

    # Restore tags then clear consumes via set_consumes=[]
    update_product(repo, "sales/orders", add_tags=["sales"])
    # Add transformation first so removing consumes does not violate API mart requirement
    assert (
        runner.invoke(
            main,
            ["product", "capability", "add", "sales/orders", "transformation", "--path", str(repo)],
        ).exit_code
        == 0
    )
    res_clear = update_product(repo, "sales/orders", set_consumes=[])
    assert "consumes" not in yaml.safe_load(orders_manifest.read_text(encoding="utf-8"))
    assert res_clear.product_id == "sales/orders"
    res_readd_consume = update_product(
        repo, "sales/orders", add_consumes=["core/base.mart_base"]
    )
    assert res_readd_consume.product_id == "sales/orders"

    # Remove nonexistent export target error
    assert (
        runner.invoke(
            main, ["product", "capability", "add", "sales/orders", "export", "--path", str(repo)]
        ).exit_code
        == 0
    )
    with pytest.raises(LifecycleError):
        remove_export_target(repo, "sales/orders", "does-not-exist")

    # Append a 2nd consume ref via product consume add and via update_product, plus invalid remove
    _add_product(runner, repo, "core/extra", "--no-ingest", "--no-export")
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "add",
                "sales/orders",
                "core/extra.mart_extra",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            ["product", "consume", "remove", "sales/orders", "bad-ref", "--path", str(repo)],
        ).exit_code
        == EXIT_VALIDATION_ERROR
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "consume",
                "remove",
                "sales/orders",
                "core/extra.mart_extra",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    res_add2 = update_product(repo, "sales/orders", add_consumes=["core/extra.mart_extra"])
    assert res_add2.product_id == "sales/orders"

    # product capability add transformation + export via flags
    _add_product(
        runner,
        repo,
        "analytics/combo",
        "--no-ingest",
        "--no-transform",
        "--no-export",
        "--bi",
        "--consume",
        "core/base.mart_base",
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "analytics/combo",
                "transformation",
                "--mart-name",
                "mart_combo_custom",
                "--no-install",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "capability",
                "add",
                "analytics/combo",
                "export",
                "--no-install",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Corrupt manifest triggers discover_products ValueError inside _resolve_product_arg
    bad_repo = tmp_path / "bad_repo"
    _init_workspace(runner, bad_repo)
    bad_manifest = bad_repo / "products" / "bad" / "item" / "data-product.yaml"
    bad_manifest.parent.mkdir(parents=True)
    bad_manifest.write_text("- not-a-dict\n", encoding="utf-8")
    assert (
        runner.invoke(
            main, ["product", "update", "--interactive", "--path", str(bad_repo)]
        ).exit_code
        != 0
    )


def test_remove_root_and_single_segment_adopted_products_safety(tmp_path: Path) -> None:
    runner = CliRunner()

    # 1. Root-adopted product (data-product.yaml at repo root): --delete-files must be rejected
    root_repo = tmp_path / "root_adopted"
    root_repo.mkdir()
    (root_repo / "platform.yaml").write_text(
        yaml.safe_dump(
            {
                "metadata": {"name": "root-adopted"},
                "defaults": {"productsDir": "."},
                "providers": {"transformation": {"allowed": ["dbt"], "default": "dbt"}},
                "policies": {
                    "manageRootPyproject": False,
                    "manageGitignore": False,
                    "generateCiWorkflow": False,
                    "generateProductWorkflows": False,
                    "generateCodeowners": False,
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root_repo / "dbt_project.yml").write_text(
        yaml.safe_dump({"name": "core_analytics"}), encoding="utf-8"
    )
    (root_repo / "data-product.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "dpf.dev/v1alpha1",
                "kind": "DataProduct",
                "managed": False,
                "metadata": {
                    "name": "core_analytics",
                    "domain": "core",
                    "owner": "@team/dbt",
                    "tags": ["adopted"],
                },
                "capabilities": {
                    "transformation": {
                        "provider": "dbt",
                        "dialect": "duckdb",
                        "marts": [{"name": "mart_core", "contract": {"uniqueKey": ["id"]}}],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    from dpf.lifecycle import remove_product

    with pytest.raises(LifecycleError, match="resides at the repository root"):
        remove_product(root_repo, "core/core_analytics", delete_files=True, dry_run=True)

    res_del = runner.invoke(
        main,
        [
            "product",
            "remove",
            "core/core_analytics",
            "--delete-files",
            "-y",
            "--path",
            str(root_repo),
        ],
    )
    assert res_del.exit_code == EXIT_VALIDATION_ERROR
    assert (root_repo / "platform.yaml").is_file()
    assert (root_repo / "dbt_project.yml").is_file()
    assert (root_repo / "data-product.yaml").is_file()

    # Removing without --delete-files deletes only data-product.yaml and keeps repo files
    res_unlink = runner.invoke(
        main,
        ["product", "remove", "core/core_analytics", "-y", "--no-sync", "--path", str(root_repo)],
    )
    assert res_unlink.exit_code == 0, res_unlink.output
    assert not (root_repo / "data-product.yaml").exists()
    assert (root_repo / "platform.yaml").is_file()
    assert (root_repo / "dbt_project.yml").is_file()

    # 2. Single-segment adopted product under root and under custom productsDir
    for label, products_dir_cfg, rel_subpath in (
        ("under_root", ".", "jaffle_shop"),
        ("under_custom", "data_products", "data_products/jaffle_shop"),
    ):
        sub_repo = tmp_path / label
        prod_dir = sub_repo / rel_subpath
        prod_dir.mkdir(parents=True)
        (sub_repo / "platform.yaml").write_text(
            yaml.safe_dump(
                {
                    "metadata": {"name": label},
                    "defaults": {"productsDir": products_dir_cfg},
                    "providers": {"transformation": {"allowed": ["dbt"], "default": "dbt"}},
                    "policies": {
                        "manageRootPyproject": False,
                        "manageGitignore": False,
                        "generateCiWorkflow": False,
                        "generateProductWorkflows": False,
                        "generateCodeowners": False,
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (prod_dir / "model.sql").write_text("SELECT 1;\n", encoding="utf-8")
        (prod_dir / "data-product.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "dpf.dev/v1alpha1",
                    "kind": "DataProduct",
                    "managed": False,
                    "metadata": {
                        "name": "jaffle_shop",
                        "domain": "core",
                        "owner": "@team/dbt",
                        "tags": ["adopted"],
                    },
                    "capabilities": {
                        "transformation": {
                            "provider": "dbt",
                            "dialect": "duckdb",
                            "marts": [{"name": "mart_jaffle", "contract": {"uniqueKey": ["id"]}}],
                        }
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        res_sub = runner.invoke(
            main,
            [
                "product",
                "remove",
                "core/jaffle_shop",
                "--delete-files",
                "-y",
                "--no-sync",
                "--path",
                str(sub_repo),
            ],
        )
        assert res_sub.exit_code == 0, res_sub.output
        assert not prod_dir.exists()
        assert sub_repo.is_dir()
        assert (sub_repo / "platform.yaml").is_file()
        if products_dir_cfg != ".":
            assert (sub_repo / products_dir_cfg).is_dir()

