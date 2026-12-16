from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pydantic import ValidationError

from dpf.cli import main
from dpf.models import (
    DataProduct,
    FitnessFunctionsPolicy,
    LoadedProduct,
    PlatformConfig,
    PlatformPolicies,
)
from dpf.plugins import (
    POLICY_GROUP,
    WORKSPACE_GROUP,
    list_registered_providers,
    load_policy_rules,
)
from dpf.policy import PolicyViolation, validate_workspace


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> None:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def _product(
    domain: str,
    name: str,
    *,
    consumes: list[str] | None = None,
    capabilities: dict,
) -> LoadedProduct:
    manifest = DataProduct.model_validate(
        {
            "metadata": {
                "name": name,
                "domain": domain,
                "owner": f"@{domain}",
                "tags": ["core"],
            },
            "consumes": consumes or [],
            "capabilities": capabilities,
        }
    )
    return LoadedProduct(manifest=manifest, path=Path("products") / domain / name)


def test_models_fitness_functions_and_policy_validation() -> None:
    ff = FitnessFunctionsPolicy(enabled=True, fail_under=80)
    assert ff.enabled is True
    assert ff.fail_under == 80

    with pytest.raises(ValidationError):
        FitnessFunctionsPolicy(enabled=True, fail_under=101)
    with pytest.raises(ValidationError):
        FitnessFunctionsPolicy(enabled=True, fail_under=-1)
    with pytest.raises(ValidationError):
        PlatformPolicies(max_consumes_depth=0)

    pol = PlatformPolicies.model_validate(
        {
            "fitnessFunctions": {"enabled": True, "failUnder": 90},
            "requireMergePrimaryKey": False,
            "allowCustomIngestion": False,
            "maxConsumesDepth": 2,
            "enforceConsumerSeparation": True,
        }
    )
    assert pol.fitness_functions.enabled is True
    assert pol.fitness_functions.fail_under == 90
    assert pol.require_merge_primary_key is False
    assert pol.allow_custom_ingestion is False
    assert pol.max_consumes_depth == 2
    assert pol.enforce_consumer_separation is True


def test_init_tff_flags_and_interactive_onboarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()

    # Non-interactive --tff without --tff-fail-under
    repo_basic = tmp_path / "repo-basic"
    res_basic = runner.invoke(main, ["init", "acme", "--tff", "--path", str(repo_basic)])
    assert res_basic.exit_code == 0, res_basic.output
    plat_basic = yaml.safe_load((repo_basic / "platform.yaml").read_text(encoding="utf-8"))
    assert plat_basic["policies"]["fitnessFunctions"] == {"enabled": True, "failUnder": None}

    # Non-interactive --tff-fail-under implies --tff
    repo_gate = tmp_path / "repo-gate"
    res_gate = runner.invoke(
        main, ["init", "acme", "--tff-fail-under", "85", "--path", str(repo_gate)]
    )
    assert res_gate.exit_code == 0, res_gate.output
    plat_gate = yaml.safe_load((repo_gate / "platform.yaml").read_text(encoding="utf-8"))
    assert plat_gate["policies"]["fitnessFunctions"] == {"enabled": True, "failUnder": 85}

    # Interactive TUI onboarding toggling enable_tff (index 3)
    repo_tui = tmp_path / "repo-tui"
    monkeypatch.setattr("dpf.ux._can_use_tui", lambda: True)
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: "tui-tff")
    menu_scripts = iter(
        [
            iter(["ENTER"]),  # prod engine: snowflake
            iter(["ENTER"]),  # transform engine: sqlmesh
            # features: 0=codeowners, 1=dagster, 2=catalog, 3=enable_tff
            iter(["DOWN", "DOWN", "DOWN", "SPACE", "ENTER"]),
        ]
    )

    @contextmanager
    def _fake_reader():
        script = next(menu_scripts)
        yield lambda: next(script)

    monkeypatch.setattr("dpf.ux._open_key_reader", _fake_reader)
    res_tui = runner.invoke(main, ["init", "--interactive", "--path", str(repo_tui)])
    assert res_tui.exit_code == 0, res_tui.output
    plat_tui = yaml.safe_load((repo_tui / "platform.yaml").read_text(encoding="utf-8"))
    assert plat_tui["policies"]["fitnessFunctions"]["enabled"] is True

    # Interactive fallback (Prompt.ask) enabling enable_tff
    repo_fb = tmp_path / "repo-fb"
    monkeypatch.setattr("dpf.ux._can_use_tui", lambda: False)
    fb_answers = iter(["fb-tff", "snowflake", "sqlmesh", "generate_codeowners,enable_tff"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(fb_answers))
    res_fb = runner.invoke(main, ["init", "--interactive", "--path", str(repo_fb)])
    assert res_fb.exit_code == 0, res_fb.output
    plat_fb = yaml.safe_load((repo_fb / "platform.yaml").read_text(encoding="utf-8"))
    assert plat_fb["policies"]["fitnessFunctions"]["enabled"] is True


def test_tff_workspace_provider_and_ci_wiring_end_to_end(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"

    # Disabled by default -> no fitness_functions.yaml and no tjirab/tff in CI
    assert (
        runner.invoke(
            main,
            ["init", "acme", "--transform-engine", "both", "--path", str(repo)],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            ["product", "add", "sales/orders", "--transform-engine", "dbt", "--path", str(repo)],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "add",
                "raw/events",
                "--no-transform",
                "--no-export",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    # Ejected product with transform should be skipped
    assert (
        runner.invoke(main, ["product", "add", "legacy/model", "--path", str(repo)]).exit_code == 0
    )
    assert (
        runner.invoke(main, ["product", "eject", "legacy/model", "--path", str(repo)]).exit_code
        == 0
    )

    # Custom/unsupported transformation provider should be skipped
    _write_manifest(
        repo,
        "custom",
        "spark_job",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "spark_job", "domain": "custom", "owner": "@de", "tags": ["x"]},
            "capabilities": {
                "transformation": {
                    "provider": "custom_spark",
                    "marts": [{"name": "mart_x", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        },
    )

    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["providers"]["transformation"]["allowed"] = ["sqlmesh", "dbt", "custom_spark"]
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert not (repo / "products/billing/invoices/transform/fitness_functions.yaml").exists()
    wf_disabled = (repo / ".github/workflows/dpf-check.yml").read_text(encoding="utf-8")
    assert "tjirab/tff" not in wf_disabled

    # Enable fitnessFunctions without failUnder -> generates configs and CI step
    plat["policies"]["fitnessFunctions"] = {"enabled": True}
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0

    sqlmesh_ff_path = repo / "products/billing/invoices/transform/fitness_functions.yaml"
    dbt_ff_path = repo / "products/sales/orders/transform/fitness_functions.yaml"
    assert sqlmesh_ff_path.is_file()
    assert dbt_ff_path.is_file()
    assert not (repo / "products/raw/events/transform/fitness_functions.yaml").exists()
    assert not (repo / "products/legacy/model/transform/fitness_functions.yaml").exists()
    assert not (repo / "products/custom/spark_job/transform/fitness_functions.yaml").exists()

    sqlmesh_ff = yaml.safe_load(sqlmesh_ff_path.read_text(encoding="utf-8"))
    assert sqlmesh_ff == {
        "provider": "sqlmesh",
        "layers": {"order": ["staging", "intermediate", "marts"]},
        "checks": {"layer_integrity": {"enabled": True}},
    }

    dbt_ff = yaml.safe_load(dbt_ff_path.read_text(encoding="utf-8"))
    assert dbt_ff == {
        "provider": "dbt",
        "layers": {"order": ["staging", "intermediate", "marts"]},
        "checks": {"layer_integrity": {"enabled": True}},
    }

    wf_no_gate = yaml.safe_load(
        (repo / ".github/workflows/dpf-check.yml").read_text(encoding="utf-8")
    )
    tff_step = next(
        s
        for s in wf_no_gate["jobs"]["test-affected"]["steps"]
        if s.get("uses") == "tjirab/tff@v1"
    )
    assert tff_step["with"] == {
        "project": "products/${{ matrix.product }}/transform",
        "config": "fitness_functions.yaml",
    }

    # Set failUnder=80 -> rendered in workflow
    plat["policies"]["fitnessFunctions"] = {"enabled": True, "failUnder": 80}
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    wf_gated = yaml.safe_load(
        (repo / ".github/workflows/dpf-check.yml").read_text(encoding="utf-8")
    )
    tff_step_gated = next(
        s
        for s in wf_gated["jobs"]["test-affected"]["steps"]
        if s.get("uses") == "tjirab/tff@v1"
    )
    assert tff_step_gated["with"] == {
        "project": "products/${{ matrix.product }}/transform",
        "config": "fitness_functions.yaml",
        "fail-under": 80,
    }

    # Disable fitnessFunctions + sync --prune removes managed fitness_functions.yaml files
    plat["policies"]["fitnessFunctions"] = {"enabled": False}
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    prune_res = runner.invoke(main, ["sync", "--prune", "--path", str(repo)])
    assert prune_res.exit_code == 0, prune_res.output
    assert not sqlmesh_ff_path.exists()
    assert not dbt_ff_path.exists()
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0


def test_capability_fitness_policy_rules() -> None:
    # 1. requireMergePrimaryKey across single-source and multi-source ingestion
    platform_default = PlatformConfig.model_validate({"metadata": {"name": "acme"}})
    bad_pks = [
        _product(
            "raw",
            "none_pk",
            capabilities={
                "ingestion": {
                    "source": {
                        "name": "s1",
                        "resources": ["r1"],
                        "writeDisposition": "merge",
                        "primaryKey": None,
                    }
                }
            },
        ),
        _product(
            "raw",
            "empty_str_pk",
            capabilities={
                "ingestion": {
                    "source": {
                        "name": "s2",
                        "resources": ["r2"],
                        "writeDisposition": "merge",
                        "primaryKey": "   ",
                    }
                }
            },
        ),
        _product(
            "raw",
            "empty_list_pk",
            capabilities={
                "ingestion": {
                    "source": {
                        "name": "s3",
                        "resources": ["r3"],
                        "writeDisposition": "merge",
                        "primaryKey": [],
                    }
                }
            },
        ),
        _product(
            "raw",
            "blank_col_pk",
            capabilities={
                "ingestion": {
                    "sources": [
                        {
                            "name": "s4_ok",
                            "resources": ["r4a"],
                            "writeDisposition": "merge",
                            "primaryKey": ["id"],
                        },
                        {
                            "name": "s4_bad",
                            "resources": ["r4b"],
                            "writeDisposition": "merge",
                            "primaryKey": ["id", " "],
                        },
                    ]
                }
            },
        ),
    ]
    violations = validate_workspace(platform_default, bad_pks)
    assert len(violations) == 4
    assert all("requires a non-empty primaryKey" in v.message for v in violations)

    # Valid merge PKs + append/replace without PK pass
    valid_ing = [
        _product(
            "raw",
            "ok_str",
            capabilities={
                "ingestion": {
                    "source": {
                        "name": "s1",
                        "resources": ["r1"],
                        "writeDisposition": "merge",
                        "primaryKey": "id",
                    }
                }
            },
        ),
        _product(
            "raw",
            "ok_append",
            capabilities={
                "ingestion": {
                    "source": {
                        "name": "s2",
                        "resources": ["r2"],
                        "writeDisposition": "append",
                        "primaryKey": None,
                    }
                }
            },
        ),
    ]
    assert validate_workspace(platform_default, valid_ing) == []

    # Disabling requireMergePrimaryKey allows merge with empty primaryKey
    platform_relaxed = PlatformConfig.model_validate(
        {"metadata": {"name": "acme"}, "policies": {"requireMergePrimaryKey": False}}
    )
    assert validate_workspace(platform_relaxed, bad_pks) == []

    # 2. allowCustomIngestion=False blocks custom sources (single & multi-source), allows verified
    platform_no_custom = PlatformConfig.model_validate(
        {"metadata": {"name": "acme"}, "policies": {"allowCustomIngestion": False}}
    )
    custom_and_verified = [
        _product(
            "raw",
            "mix",
            capabilities={
                "ingestion": {
                    "sources": [
                        {"type": "verified", "name": "stripe", "resources": ["invoices"]},
                        {"type": "custom", "name": "scraper", "resources": ["pages"]},
                    ]
                }
            },
        ),
        _product(
            "raw",
            "verified_only",
            capabilities={
                "ingestion": {
                    "source": {"type": "verified", "name": "github", "resources": ["issues"]}
                }
            },
        ),
    ]
    custom_violations = validate_workspace(platform_no_custom, custom_and_verified)
    assert len(custom_violations) == 1
    assert custom_violations[0].scope == "raw/mix"
    assert "allowCustomIngestion=false" in custom_violations[0].message

    # 3. enforceConsumerSeparation=True blocks ingestion + bi/api, allows split consumer products
    platform_sep = PlatformConfig.model_validate(
        {"metadata": {"name": "acme"}, "policies": {"enforceConsumerSeparation": True}}
    )
    upstream = _product(
        "billing",
        "invoices",
        capabilities={
            "ingestion": {"source": {"name": "stripe", "resources": ["invoices"]}},
            "transformation": {
                "marts": [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}]
            },
        },
    )
    mixed_bi = _product(
        "raw",
        "with_bi",
        capabilities={
            "ingestion": {"source": {"name": "s1", "resources": ["r1"]}},
            "transformation": {"marts": [{"name": "m1", "contract": {"uniqueKey": ["id"]}}]},
            "bi": {"provider": "streamlit"},
        },
    )
    mixed_api = _product(
        "raw",
        "with_api",
        capabilities={
            "ingestion": {"source": {"name": "s2", "resources": ["r2"]}},
            "transformation": {"marts": [{"name": "m2", "contract": {"uniqueKey": ["id"]}}]},
            "api": {"provider": "fastapi"},
        },
    )
    mixed_both = _product(
        "raw",
        "with_both",
        capabilities={
            "ingestion": {"source": {"name": "s3", "resources": ["r3"]}},
            "transformation": {"marts": [{"name": "m3", "contract": {"uniqueKey": ["id"]}}]},
            "bi": {"provider": "streamlit"},
            "api": {"provider": "fastapi"},
        },
    )
    split_bi = _product(
        "analytics",
        "dash",
        consumes=["billing/invoices.mart_invoices"],
        capabilities={"bi": {"provider": "streamlit"}},
    )
    split_api = _product(
        "serving",
        "rest",
        consumes=["billing/invoices.mart_invoices"],
        capabilities={"api": {"provider": "fastapi"}},
    )
    sep_violations = validate_workspace(
        platform_sep, [upstream, mixed_bi, mixed_api, mixed_both, split_bi, split_api]
    )
    by_scope = {v.scope: v.message for v in sep_violations}
    assert set(by_scope) == {"raw/with_bi", "raw/with_api", "raw/with_both"}
    assert "(bi)" in by_scope["raw/with_bi"]
    assert "(api)" in by_scope["raw/with_api"]
    assert "(bi, api)" in by_scope["raw/with_both"]


def test_mesh_fitness_max_consumes_depth_and_cycles() -> None:
    platform = PlatformConfig.model_validate(
        {"metadata": {"name": "acme"}, "policies": {"maxConsumesDepth": 1}}
    )
    p0 = _product(
        "core",
        "base",
        capabilities={
            "transformation": {"marts": [{"name": "mart_base", "contract": {"uniqueKey": ["id"]}}]}
        },
    )
    p1 = _product(
        "mid",
        "stage",
        consumes=["core/base.mart_base"],
        capabilities={
            "transformation": {"marts": [{"name": "mart_stage", "contract": {"uniqueKey": ["id"]}}]}
        },
    )
    p2 = _product(
        "top",
        "app",
        consumes=["mid/stage.mart_stage", "core/base.mart_base"],
        capabilities={"bi": {"provider": "streamlit"}},
    )
    violations = validate_workspace(platform, [p0, p1, p2])
    assert len(violations) == 1
    assert violations[0].scope == "top/app"
    assert (
        "Consumes chain depth 2 exceeds platform limit maxConsumesDepth=1"
        in violations[0].message
    )

    # Cycle + missing upstream should not recurse infinitely in MeshFitnessPolicyRule
    c1 = _product(
        "cyc",
        "one",
        consumes=["cyc/two.mart_two", "missing/prod.mart_x"],
        capabilities={
            "transformation": {"marts": [{"name": "mart_one", "contract": {"uniqueKey": ["id"]}}]}
        },
    )
    c2 = _product(
        "cyc",
        "two",
        consumes=["cyc/one.mart_one"],
        capabilities={
            "transformation": {"marts": [{"name": "mart_two", "contract": {"uniqueKey": ["id"]}}]}
        },
    )
    cyc_violations = validate_workspace(platform, [c1, c2])
    assert any("Circular consumes dependency" in v.message for v in cyc_violations)
    assert any("does not exist" in v.message for v in cyc_violations)


@pytest.mark.parametrize("order", ["abc", "bca", "cab"])
def test_mesh_fitness_ignores_cyclic_paths_when_measuring_depth(order: str) -> None:
    platform = PlatformConfig.model_validate(
        {"metadata": {"name": "acme"}, "policies": {"maxConsumesDepth": 1}}
    )
    upstreams = {
        "a": ["b"],
        "b": ["c"],
        "c": ["a"],
        "base": [],
        "stage": ["base"],
        "app": ["a", "stage"],
    }
    products = [
        _product(
            "core",
            name,
            consumes=[f"core/{upstream}.mart" for upstream in upstreams[name]],
            capabilities={
                "transformation": {"marts": [{"name": "mart", "contract": {"uniqueKey": ["id"]}}]}
            },
        )
        for name in [*order, "base", "stage", "app"]
    ]

    violations = validate_workspace(platform, products)

    assert any("Circular consumes dependency" in v.message for v in violations)
    # The app still has a valid two-hop path through stage, regardless of the cycle.
    assert [v for v in violations if "maxConsumesDepth" in v.message] == [
        PolicyViolation(
            "core/app",
            "Consumes chain depth 2 exceeds platform limit maxConsumesDepth=1",
            rule_id="max_consumes_depth",
        )
    ]


@pytest.mark.parametrize("order", ["abcd", "badc", "dcba"])
def test_mesh_fitness_counts_downstream_hops_into_cycle(order: str) -> None:
    platform = PlatformConfig.model_validate(
        {"metadata": {"name": "acme"}, "policies": {"maxConsumesDepth": 1}}
    )
    upstreams = {
        "a": ["b"],
        "b": ["a"],
        "c": ["a"],
        "d": ["c"],
    }
    products = [
        _product(
            "core",
            name,
            consumes=[f"core/{upstream}.mart" for upstream in upstreams[name]],
            capabilities={
                "transformation": {"marts": [{"name": "mart", "contract": {"uniqueKey": ["id"]}}]}
            },
        )
        for name in order
    ]

    violations = validate_workspace(platform, products)

    assert any("Circular consumes dependency" in v.message for v in violations)
    assert [v for v in violations if "maxConsumesDepth" in v.message] == [
        PolicyViolation(
            "core/d",
            "Consumes chain depth 2 exceeds platform limit maxConsumesDepth=1",
            rule_id="max_consumes_depth",
        )
    ]


def test_policy_entry_points_and_plugins_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    res_tbl = runner.invoke(main, ["plugins"])
    assert res_tbl.exit_code == 0, res_tbl.output
    assert "dpf.policies" in res_tbl.output
    assert "capability_fitness" in res_tbl.output
    assert "mesh_fitness" in res_tbl.output
    assert "tff" in res_tbl.output

    res_json = runner.invoke(main, ["plugins", "--json"])
    assert res_json.exit_code == 0, res_json.output
    items = json.loads(res_json.output)["plugins"]
    assert any(i["group"] == WORKSPACE_GROUP and i["name"] == "tff" for i in items)
    assert any(i["group"] == POLICY_GROUP and i["name"] == "capability_fitness" for i in items)
    assert any(i["group"] == POLICY_GROUP and i["name"] == "mesh_fitness" for i in items)

    # External dpf.policies plugin adding custom rule + overriding built-in rule
    class _RequireTagRule:
        name = "org_tags"

        def check(
            self, platform: PlatformConfig, products: list[LoadedProduct]
        ) -> list[PolicyViolation]:
            return [
                PolicyViolation(p.manifest.qualified_id, "missing tier tag")
                for p in products
                if "tier-1" not in p.manifest.metadata.tags
            ]

    class _OverrideCapabilityRule:
        name = "capability_fitness"

        def check(
            self, platform: PlatformConfig, products: list[LoadedProduct]
        ) -> list[PolicyViolation]:
            return []

    class _FakeDist:
        name = "acme-dpf-policies"

    class _FakeEP:
        dist = _FakeDist()

        def __init__(self, target):
            self._target = target

        def load(self):
            return self._target

    def _fake_entry_points(*, group: str):
        if group == POLICY_GROUP:
            return [_FakeEP(_RequireTagRule), _FakeEP(_OverrideCapabilityRule)]
        return []

    monkeypatch.setattr("dpf.plugins.metadata.entry_points", _fake_entry_points)
    rules = load_policy_rules()
    assert [r.name for r in rules] == ["capability_fitness", "mesh_fitness", "org_tags"]
    assert isinstance(rules[0], _OverrideCapabilityRule)

    listed = list_registered_providers()
    assert any(
        p.group == POLICY_GROUP
        and p.name == "org_tags"
        and p.source == "entry_point:acme-dpf-policies"
        for p in listed
    )

    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    _write_manifest(
        repo,
        "raw",
        "events",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "events",
                "domain": "raw",
                "owner": "@acme",
                "tags": ["core"],
            },
            "capabilities": {
                "ingestion": {
                    "source": {
                        "name": "events",
                        "resources": ["events"],
                        "writeDisposition": "merge",
                        "primaryKey": None,  # bypassed by overridden capability_fitness
                    }
                }
            },
        },
    )
    check_res = runner.invoke(main, ["check", "--path", str(repo)])
    assert check_res.exit_code == 2
    assert "missing tier tag" in check_res.output
    assert "primaryKey" not in check_res.output
