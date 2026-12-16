"""Unit and CLI tests for tiered policy enforcement (warn/ratchet/error) and expiring waivers."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest
from conftest import DpfCli
from pydantic import ValidationError

from dpf.diagnostics import collect_doctor_report
from dpf.models import (
    DataProduct,
    LoadedProduct,
    PlatformConfig,
    PlatformPolicies,
    PolicyWaiver,
)
from dpf.policy import (
    BASELINE_FILENAME,
    EXPIRED_WAIVER_RULE_ID,
    BaselineEntry,
    CapabilityFitnessPolicyRule,
    MeshFitnessPolicyRule,
    PolicyBaseline,
    PolicyViolation,
    blocking_violations,
    collect_ratchet_violations,
    load_baseline,
    resolve_enforcement_mode,
    validate_workspace,
    warning_violations,
    write_baseline,
)


def _product(
    domain: str,
    name: str,
    *,
    owner: str = "@team",
    tags: list[str] | None = None,
    consumes: list[str] | None = None,
    waivers: list[dict] | None = None,
    capabilities: dict | None = None,
) -> LoadedProduct:
    manifest = DataProduct.model_validate(
        {
            "metadata": {
                "name": name,
                "domain": domain,
                "owner": owner,
                "tags": ["core"] if tags is None else tags,
            },
            "consumes": consumes or [],
            "waivers": waivers or [],
            "capabilities": capabilities
            or {
                "transformation": {
                    "marts": [{"name": "mart_main", "contract": {"uniqueKey": ["id"]}}]
                }
            },
        }
    )
    return LoadedProduct(manifest=manifest, path=Path("products") / domain / name)


def test_waiver_and_enforcement_schema_validation() -> None:
    waiver = PolicyWaiver.model_validate(
        {
            "rule": " require_owner ",
            "reason": " Legacy onboarding ",
            "expires": "2026-12-31",
            "scope": " billing/invoices ",
        }
    )
    assert waiver.rule == "require_owner"
    assert waiver.reason == "Legacy onboarding"
    assert waiver.expires == date(2026, 12, 31)
    assert waiver.scope == "billing/invoices"

    waiver_no_scope = PolicyWaiver(
        rule="require_owner", reason="ok", expires=date(2026, 12, 31), scope=None
    )
    assert waiver_no_scope.scope is None

    for bad_payload in (
        {"rule": "   ", "reason": "ok", "expires": "2026-12-31"},
        {"rule": "require_owner", "reason": "  ", "expires": "2026-12-31"},
        {"rule": "require_owner", "reason": "ok", "expires": datetime(2026, 12, 31, 12, 0)},
        {"rule": "require_owner", "reason": "ok", "expires": 20261231},
        {"rule": "require_owner", "reason": "ok", "expires": True},
        {"rule": "require_owner", "reason": "ok", "expires": "2026-12-31", "scope": "   "},
    ):
        with pytest.raises(ValidationError):
            PolicyWaiver.model_validate(bad_payload)

    pol = PlatformPolicies.model_validate(
        {
            "enforcement": {
                " require_owner ": "warn",
                "require_mart_contracts": "ratchet",
                "allow_custom_ingestion": "error",
            }
        }
    )
    assert pol.enforcement == {
        "require_owner": "warn",
        "require_mart_contracts": "ratchet",
        "allow_custom_ingestion": "error",
    }

    with pytest.raises(ValidationError, match="enforcement rule keys cannot be empty"):
        PlatformPolicies.model_validate({"enforcement": {"  ": "warn"}})

    with pytest.raises(ValidationError):
        PlatformPolicies.model_validate({"enforcement": {"require_owner": "ignore"}})

    with pytest.raises(ValidationError, match="does not match product"):
        _product(
            "billing",
            "invoices",
            waivers=[
                {
                    "rule": "require_owner",
                    "reason": "wrong product",
                    "expires": "2026-12-31",
                    "scope": "sales/orders",
                }
            ],
        )

    # Matching scope on DataProduct succeeds
    ok_prod = _product(
        "billing",
        "invoices",
        waivers=[
            {
                "rule": "require_owner",
                "reason": "scoped to self",
                "expires": "2026-12-31",
                "scope": "billing/invoices",
            }
        ],
    )
    assert len(ok_prod.manifest.waivers) == 1


def test_builtin_rule_ids_enforcement_tiers_and_plugins() -> None:
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "policies": {
                "requireOwner": True,
                "requireDomainTag": True,
                "requireMartContracts": True,
                "enforcement": {
                    "requireOwner": "warn",
                    "require_mart_contracts": "ratchet",
                    "capability_fitness": "warn",
                    "require_merge_primary_key": "error",
                },
            },
        }
    )
    prod = _product(
        "billing",
        "invoices",
        owner="",
        tags=[],
        capabilities={
            "ingestion": {
                "provider": "dlt",
                "source": {
                    "type": "custom",
                    "name": "src",
                    "resources": ["inv"],
                    "writeDisposition": "merge",
                    "primaryKey": None,
                },
            },
            "transformation": {
                "provider": "sqlmesh",
                "marts": [{"name": "mart_inv", "contract": {"uniqueKey": [], "notNull": []}}],
            },
        },
    )

    class _CustomRule:
        name = "org_policy"

        def check(
            self, platform: PlatformConfig, products: list[LoadedProduct]
        ) -> list[PolicyViolation]:
            return [
                PolicyViolation(
                    products[0].manifest.qualified_id, "soft custom notice", severity="warn"
                ),
                PolicyViolation(
                    products[0].manifest.qualified_id,
                    "explicit id violation",
                    rule_id="custom_explicit",
                ),
            ]

    assert resolve_enforcement_mode(platform, "") is None
    assert resolve_enforcement_mode(platform, "require_owner") == "warn"
    assert (
        resolve_enforcement_mode(
            platform, "require_merge_primary_key", plugin_name="capability_fitness"
        )
        == "error"
    )
    assert resolve_enforcement_mode(platform, "unknown_rule") is None
    assert (
        resolve_enforcement_mode(
            PlatformConfig.model_validate({"metadata": {"name": "x"}}), "require_owner"
        )
        is None
    )

    # Without baseline: require_owner -> warn, require_mart_contracts -> error (ratchet),
    # require_merge_primary_key -> error (overrides capability_fitness: warn),
    # require_domain_tag -> error (default), _CustomRule -> preserves warn and fills rule_id
    violations = validate_workspace(
        platform,
        [prod],
        policy_rules=[CapabilityFitnessPolicyRule(), MeshFitnessPolicyRule(), _CustomRule()],
    )
    by_rule = {v.rule_id: v for v in violations}

    assert by_rule["require_owner"].severity == "warn"
    assert by_rule["require_owner"].is_blocking is False
    assert by_rule["require_mart_contracts"].severity == "error"
    assert by_rule["require_mart_contracts"].is_blocking is True
    assert by_rule["require_merge_primary_key"].severity == "error"
    assert by_rule["require_domain_tag"].severity == "error"
    assert by_rule["org_policy"].severity == "warn"
    assert by_rule["org_policy"].is_blocking is False
    assert by_rule["custom_explicit"].severity == "error"

    # Explicit PolicyBaseline grandfathers ratchet violation into a non-blocking warning
    baseline = PolicyBaseline.from_violations([by_rule["require_mart_contracts"]])
    assert baseline.contains(by_rule["require_mart_contracts"])
    baselined_violations = validate_workspace(
        platform,
        [prod],
        policy_rules=[CapabilityFitnessPolicyRule(), MeshFitnessPolicyRule(), _CustomRule()],
        baseline=baseline,
    )
    mart_v = next(v for v in baselined_violations if v.rule_id == "require_mart_contracts")
    assert mart_v.baselined is True
    assert mart_v.severity == "warn"
    assert mart_v.is_blocking is False
    assert {v.rule_id for v in blocking_violations(baselined_violations)} == {
        "require_domain_tag",
        "require_merge_primary_key",
        "custom_explicit",
    }
    assert {v.rule_id for v in warning_violations(baselined_violations)} == {
        "require_owner",
        "require_mart_contracts",
        "org_policy",
    }

    # Explicit `error` mode always blocks even if an identical entry sits in the baseline
    evil_baseline = PolicyBaseline(
        frozenset(
            {
                BaselineEntry(
                    rule_id="require_merge_primary_key",
                    scope="billing/invoices",
                    message=by_rule["require_merge_primary_key"].message,
                )
            }
        )
    )
    still_errors = validate_workspace(
        platform,
        [prod],
        policy_rules=[CapabilityFitnessPolicyRule()],
        baseline=evil_baseline,
    )
    pk_v = next(v for v in still_errors if v.rule_id == "require_merge_primary_key")
    assert pk_v.is_blocking is True
    assert pk_v.baselined is False

    # Duplicate product and disallowed export provider emit canonical rule_ids
    dup = _product(
        "billing",
        "dup",
        capabilities={
            "transformation": {
                "provider": "sqlmesh",
                "marts": [{"name": "mart_main", "contract": {"uniqueKey": ["id"]}}],
            },
            "export": {
                "provider": "custom_exporter",
                "targets": [{"name": "t", "fromMart": "mart_main"}],
            },
        },
    )
    extra_violations = validate_workspace(
        PlatformConfig.model_validate({"metadata": {"name": "acme"}}),
        [dup, dup],
        policy_rules=[],
    )
    assert {v.rule_id for v in extra_violations} == {"duplicate_product", "provider_allowlist"}


def test_baseline_roundtrip_and_corrupt_files(tmp_path: Path) -> None:
    assert load_baseline(tmp_path) == PolicyBaseline()

    v1 = PolicyViolation("b/two", "msg two", rule_id="rule_b")
    v2 = PolicyViolation("a/one", "msg one", rule_id="rule_a")
    path = write_baseline(tmp_path, [v1, v2, v1])
    assert path == tmp_path / BASELINE_FILENAME

    loaded = load_baseline(tmp_path)
    assert loaded.contains(v1)
    assert loaded.contains(v2)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert [entry["rule_id"] for entry in raw["violations"]] == ["rule_a", "rule_b"]

    for bad_content, match in (
        ("{not json", "Invalid JSON"),
        ("[]", "Expected JSON object"),
        ('{"version": 99, "violations": []}', "Unsupported baseline version"),
        ('{"version": 1, "violations": {}}', "Expected 'violations' list"),
        ('{"version": 1, "violations": ["bad"]}', "expected object"),
        (
            '{"version": 1, "violations": [{"rule_id": "", "scope": "a/b", "message": "x"}]}',
            "must be non-empty strings",
        ),
    ):
        path.write_text(bad_content, encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            load_baseline(tmp_path)


def test_waivers_suppression_scope_and_expiration() -> None:
    p_a = _product(
        "billing",
        "invoices",
        owner="",
        tags=[],
        waivers=[
            {
                "rule": "requireOwner",
                "reason": "migrating owner",
                "expires": "2026-06-15",
            }
        ],
    )
    p_b = _product("sales", "orders", owner="", tags=[])
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "policies": {"enforcement": {"expired_waiver": "warn"}},
            "waivers": [
                {
                    "rule": "require_domain_tag",
                    "scope": "*",
                    "reason": "global grace period",
                    "expires": "2026-06-20",
                },
                {
                    "rule": "require_owner",
                    "scope": "sales/orders",
                    "reason": "sales migration",
                    "expires": "2026-06-10",
                },
            ],
        }
    )

    # On 2026-06-10: both require_owner waivers (boundary == expires) and global tag waiver active
    active_res = validate_workspace(platform, [p_a, p_b], today=date(2026, 6, 10))
    assert active_res == []

    # On 2026-06-11: sales/orders platform waiver expired; billing/invoices waiver still active
    mid_res = validate_workspace(platform, [p_a, p_b], today=date(2026, 6, 11))
    assert {(v.rule_id, v.scope) for v in mid_res} == {
        ("require_owner", "sales/orders"),
        (EXPIRED_WAIVER_RULE_ID, "sales/orders"),
    }
    assert all(v.is_blocking for v in mid_res)

    # On 2026-06-21: all waivers expired; expired_waiver cannot be downgraded to warn
    late_res = validate_workspace(platform, [p_a, p_b], today=date(2026, 6, 21))
    expired = [v for v in late_res if v.rule_id == EXPIRED_WAIVER_RULE_ID]
    assert len(expired) == 3
    assert all(v.severity == "error" and v.is_blocking for v in expired)
    assert any("2026-06-15" in v.message and "migrating owner" in v.message for v in expired)
    assert any(v.scope == "platform" and "2026-06-20" in v.message for v in expired)

    # Plugin waiver by plugin rule.name also suppresses
    class _PluginRule:
        name = "custom_plugin"

        def check(
            self, platform: PlatformConfig, products: list[LoadedProduct]
        ) -> list[PolicyViolation]:
            return [PolicyViolation("billing/invoices", "plugin issue", rule_id="sub_check")]

    plat_plugin = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "waivers": [
                {
                    "rule": "custom_plugin",
                    "reason": "waive entire plugin",
                    "expires": "2099-01-01",
                }
            ],
        }
    )
    assert (
        validate_workspace(
            plat_plugin,
            [_product("billing", "invoices")],
            policy_rules=[_PluginRule()],
            today=date(2026, 1, 1),
        )
        == []
    )
    assert (
        collect_ratchet_violations(
            PlatformConfig.model_validate(
                {
                    "metadata": {"name": "acme"},
                    "policies": {"enforcement": {"require_owner": "ratchet"}},
                }
            ),
            [_product("billing", "invoices", owner="")],
        )
        != []
    )


def test_cli_warn_ratchet_baseline_and_waiver_workflows(dpf_repo: DpfCli) -> None:
    dpf_repo.add("billing/invoices")
    dpf_repo.add("sales/orders")

    # Configure warn for require_owner and ratchet for require_domain_tag
    dpf_repo.edit_yaml(
        "platform.yaml",
        lambda d: d["policies"].update(
            {
                "generateCodeowners": False,
                "enforcement": {
                    "require_owner": "warn",
                    "require_domain_tag": "ratchet",
                },
            }
        ),
    )
    dpf_repo.run("sync", "--prune")
    # Introduce warn violation and ratchet violation on billing/invoices
    dpf_repo.edit_yaml(
        "products/billing/invoices/data-product.yaml",
        lambda d: d["metadata"].update({"owner": "", "tags": []}),
    )

    # 1) Unbaselined ratchet violation -> check fails with exit code 2 in table, json, txt
    res_tbl_fail = dpf_repo.run("check", expect=2)
    assert "Policy errors (1)" in res_tbl_fail.output
    assert "Policy warnings (1)" in res_tbl_fail.output
    assert "--update-baseline" in res_tbl_fail.output

    res_json_fail = dpf_repo.run_json("check", expect=2)
    assert res_json_fail["ok"] is False
    assert res_json_fail["policy_errors"] == 1
    assert res_json_fail["policy_warnings"] == 1

    res_txt_fail = dpf_repo.run("check", "-o", "txt", expect=2)
    assert "POLICY\trequire_domain_tag\tbilling/invoices\t" in res_txt_fail.output
    assert "POLICY_WARN\trequire_owner\tbilling/invoices\t" in res_txt_fail.output

    # 2) Run `dpf check --update-baseline` -> writes .dpf-baseline.json and exits 0
    upd_json = dpf_repo.run_json("check", "--update-baseline", expect=0)
    assert upd_json["ok"] is True
    assert upd_json["baseline_updated"] is True
    assert upd_json["baseline_file"] == BASELINE_FILENAME
    assert upd_json["baselined_count"] == 1
    assert upd_json["policy_errors"] == 0
    assert upd_json["policy_warnings"] == 2
    assert (dpf_repo.repo / BASELINE_FILENAME).is_file()

    upd_txt = dpf_repo.run("check", "--update-baseline", "-o", "txt", expect=0)
    assert "BASELINE\t.dpf-baseline.json\tentries=1" in upd_txt.output
    assert "OK\tproducts=2" in upd_txt.output
    assert "(baselined)" in upd_txt.output

    upd_tbl = dpf_repo.run("check", "--update-baseline", expect=0)
    assert "Updated baseline" in upd_tbl.output
    assert "Check passed" in upd_tbl.output
    assert "2 warning(s)" in upd_tbl.output

    # 3) Subsequent `dpf check` without flag passes with exit 0; sync & product add also pass
    chk_pass = dpf_repo.run_json("check", expect=0)
    assert chk_pass["ok"] is True
    assert chk_pass["policy_errors"] == 0
    assert chk_pass["policy_warnings"] == 2
    assert any(v["baselined"] is True for v in chk_pass["policy_violations"])

    dpf_repo.run("sync", expect=0)
    dpf_repo.add("finance/ledger")

    # 4) Status and doctor reflect warning vs error states
    status_json = dpf_repo.run_json("status", "--platform", expect=0)
    assert status_json["policies"]["enforcement"] == {
        "require_owner": "warn",
        "require_domain_tag": "ratchet",
    }
    status_tbl = dpf_repo.run("status", "--platform", expect=0)
    assert "enforcement(" in status_tbl.output
    assert "warn(s)" in status_tbl.output

    doc = collect_doctor_report(dpf_repo.repo, scope="workspace")
    pol_check = next(c for c in doc.checks if c.name == "policies")
    assert pol_check.status == "warn"
    assert doc.exit_code == 0

    # 5) Introducing a NEW ratchet violation in sales/orders fails check with exit 2
    dpf_repo.edit_yaml(
        "products/sales/orders/data-product.yaml",
        lambda d: d["metadata"].update({"tags": []}),
    )
    new_fail = dpf_repo.run_json("check", expect=2)
    assert new_fail["ok"] is False
    assert new_fail["policy_errors"] == 1
    assert new_fail["policy_warnings"] == 2

    # 6) Fixing billing/invoices and re-running --update-baseline shrinks baseline to sales/orders
    dpf_repo.edit_yaml(
        "products/billing/invoices/data-product.yaml",
        lambda d: d["metadata"].update({"owner": "@billing", "tags": ["billing"]}),
    )
    shrunk = dpf_repo.run_json("check", "--update-baseline", expect=0)
    assert shrunk["baselined_count"] == 1
    dpf_repo.run("sync", expect=0)

    # 7) Expiring waivers: active waiver suppresses, expired waiver fails check & sync
    dpf_repo.edit_yaml(
        "platform.yaml",
        lambda d: d.update(
            {
                "waivers": [
                    {
                        "rule": "require_domain_tag",
                        "scope": "sales/orders",
                        "reason": "temporary exception",
                        "expires": "2099-12-31",
                    }
                ]
            }
        ),
    )
    waived_chk = dpf_repo.run_json("check", expect=0)
    assert waived_chk["policy_errors"] == 0
    assert waived_chk["policy_warnings"] == 0
    waived_plat = dpf_repo.run("status", "--platform", expect=0)
    assert "Waivers" in waived_plat.output

    # Expire the waiver -> fails even with --update-baseline and blocks sync
    dpf_repo.edit_yaml(
        "platform.yaml",
        lambda d: d.update(
            {
                "waivers": [
                    {
                        "rule": "require_domain_tag",
                        "scope": "sales/orders",
                        "reason": "expired exception",
                        "expires": "2020-01-01",
                    }
                ]
            }
        ),
    )
    exp_tbl = dpf_repo.run("check", "--update-baseline", expect=2)
    assert "expired_waiver" in exp_tbl.output
    assert "2020-01-01" in exp_tbl.output
    assert "expired exception" in exp_tbl.output

    exp_json = dpf_repo.run_json("check", expect=2)
    assert exp_json["ok"] is False
    assert any(v["rule_id"] == EXPIRED_WAIVER_RULE_ID for v in exp_json["policy_violations"])

    sync_fail = dpf_repo.run("sync", "--json", expect=2)
    sync_payload = json.loads(sync_fail.output)
    assert sync_payload["ok"] is False
    assert any(v["rule_id"] == EXPIRED_WAIVER_RULE_ID for v in sync_payload["policy_violations"])

    # Corrupt .dpf-baseline.json fails cleanly with exit code 1
    (dpf_repo.repo / BASELINE_FILENAME).write_text("{corrupt", encoding="utf-8")
    corrupt_check = dpf_repo.run_json("check", expect=1)
    assert corrupt_check["ok"] is False
    assert "Invalid JSON" in corrupt_check["error"]
    corrupt_sync = dpf_repo.run_json("sync", expect=1)
    assert corrupt_sync["ok"] is False
