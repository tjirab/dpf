from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dpf.models import (
    DataProduct,
    ExportTarget,
    LoadedProduct,
    PlatformConfig,
    PlatformDefaults,
    PlatformMetadata,
    discover_products,
    load_platform_config,
    resolve_products_dir,
    resolve_products_root,
)
from dpf.policy import validate_workspace


def _make_product(
    domain: str = "billing",
    name: str = "invoices",
    *,
    owner: str = "team-billing@acme.com",
    tags: list[str] | None = None,
    marts: list[dict] | None = None,
    export_mart: str = "mart_invoices",
) -> DataProduct:
    return DataProduct.model_validate(
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": name,
                "domain": domain,
                "owner": owner,
                "tags": ["finance"] if tags is None else tags,
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "stripe", "resources": ["invoices"]},
                },
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": (
                        [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}]
                        if marts is None
                        else marts
                    ),
                },
                "export": {
                    "provider": "dlt",
                    "targets": [{"name": "bucket", "fromMart": export_mart}],
                },
            },
        }
    )


def test_discover_products_rejects_mismatched_directory(tmp_path: Path) -> None:
    (tmp_path / "platform.yaml").write_text(
        yaml.safe_dump({"metadata": {"name": "acme"}}), encoding="utf-8"
    )
    wrong_dir = tmp_path / "products" / "sales" / "invoices"
    wrong_dir.mkdir(parents=True)
    (wrong_dir / "data-product.yaml").write_text(
        yaml.safe_dump(_make_product(domain="billing", name="invoices").model_dump(by_alias=True)),
        encoding="utf-8",
    )

    platform = load_platform_config(tmp_path)
    assert platform.metadata.name == "acme"
    with pytest.raises(ValueError, match="does not match metadata"):
        discover_products(tmp_path)


def test_policy_violations_caught() -> None:
    platform = PlatformConfig(metadata=PlatformMetadata(name="acme"))
    bad = _make_product(
        owner="",
        tags=[],
        marts=[{"name": "mart_invoices", "contract": {"uniqueKey": [], "notNull": []}}],
        export_mart="missing_mart",
    )
    violations = validate_workspace(
        platform, [LoadedProduct(manifest=bad, path=Path("products/billing/invoices"))]
    )
    messages = [v.message for v in violations]
    assert any("metadata.owner is required" in m for m in messages)
    assert any("metadata.tags" in m for m in messages)
    assert any("must declare uniqueKey or notNull" in m for m in messages)
    assert any("unknown mart 'missing_mart'" in m for m in messages)


def test_provider_allowlist_violation() -> None:
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "providers": {"ingestion": {"allowed": ["dlt"], "default": "dlt"}},
        }
    )
    bad = DataProduct.model_validate(
        {
            "metadata": {"name": "orders", "domain": "sales", "owner": "a@b.c", "tags": ["core"]},
            "capabilities": {
                "ingestion": {
                    "provider": "airbyte",
                    "source": {"name": "pg", "resources": ["orders"]},
                }
            },
        }
    )
    violations = validate_workspace(
        platform, [LoadedProduct(manifest=bad, path=Path("products/sales/orders"))]
    )
    assert any("not in allowed list" in v.message for v in violations)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("products", "products"),
        ("data_products/", "data_products"),
        (" ./domains/data ", "domains/data"),
        (".", "."),
        ("./", "."),
    ],
)
def test_platform_defaults_products_dir_valid(raw: str, expected: str) -> None:
    assert PlatformDefaults(products_dir=raw).products_dir == expected


@pytest.mark.parametrize(
    "bad_dir",
    [
        "",
        "   ",
        "/",
        "/abs/path",
        "../outside",
        "./../outside",
        "a/../b",
        "a/./b",
        "a//b",
        "..\\outside",
        "products\\sub",
        "products\nfoo",
        "products\r",
        'products", "evil',
        "products/*",
        "$(whoami)",
        "products;id",
        "products sub",
    ],
)
def test_platform_defaults_products_dir_invalid(bad_dir: str) -> None:
    with pytest.raises(ValueError, match="defaults.productsDir"):
        PlatformDefaults(products_dir=bad_dir)


def test_discover_products_custom_root_symlinks_and_ignored_dirs(tmp_path: Path) -> None:
    # Without platform.yaml, resolve_products_dir falls back to "products"
    assert resolve_products_dir(tmp_path) == Path("products")
    assert resolve_products_root(tmp_path) == tmp_path / "products"
    assert discover_products(tmp_path) == []

    (tmp_path / "platform.yaml").write_text(
        yaml.safe_dump(
            {"metadata": {"name": "acme"}, "defaults": {"productsDir": "data_products"}}
        ),
        encoding="utf-8",
    )
    assert resolve_products_dir(tmp_path) == Path("data_products")
    assert resolve_products_root(tmp_path) == tmp_path / "data_products"

    # Ignored dir + symlinked manifest must be skipped
    ignored_dir = tmp_path / "data_products" / ".venv" / "pkg"
    ignored_dir.mkdir(parents=True)
    valid_payload = _make_product(domain="billing", name="invoices").model_dump(by_alias=True)
    (ignored_dir / "data-product.yaml").write_text(
        yaml.safe_dump(valid_payload), encoding="utf-8"
    )

    real_dir = tmp_path / "data_products" / "billing" / "invoices"
    real_dir.mkdir(parents=True)
    real_manifest = real_dir / "data-product.yaml"
    real_manifest.write_text(yaml.safe_dump(valid_payload), encoding="utf-8")

    symlink_dir = tmp_path / "data_products" / "linked"
    symlink_dir.symlink_to(real_dir)
    sym_file_dir = tmp_path / "data_products" / "sym_file"
    sym_file_dir.mkdir(parents=True)
    (sym_file_dir / "data-product.yaml").symlink_to(real_manifest)

    discovered = discover_products(tmp_path)
    assert [p.path for p in discovered] == [Path("data_products/billing/invoices")]

    # find_product error path reports configured productsDir
    from dpf.runner import find_product

    with pytest.raises(FileNotFoundError, match="data_products"):
        find_product(tmp_path, "missing/product")

    # Mismatched managed product under custom productsDir still raises ValueError
    wrong_dir = tmp_path / "data_products" / "sales" / "invoices"
    wrong_dir.mkdir(parents=True)
    (wrong_dir / "data-product.yaml").write_text(yaml.safe_dump(valid_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match metadata"):
        discover_products(tmp_path)


@pytest.mark.parametrize(
    ("prod_engine", "prod_auth", "secret_provider"),
    [
        ("databricks", "oidc", "aws_secrets_manager"),
        ("snowflake", "key_pair", "gcp_secret_manager"),
        ("bigquery", "key_pair", "vault"),
        ("postgres", "password", "env"),
        ("motherduck", "auto", "env"),
    ],
)
def test_platform_defaults_prod_auth_secret_provider_and_contracts(
    prod_engine: str, prod_auth: str, secret_provider: str
) -> None:
    cfg = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "defaults": {
                "prodEngine": prod_engine,
                "prodAuth": prod_auth,
                "secretProvider": secret_provider,
            },
            "policies": {"generateContracts": True},
        }
    )
    assert cfg.defaults.prod_engine == prod_engine
    assert cfg.defaults.prod_auth == prod_auth
    assert cfg.defaults.secret_provider == secret_provider
    assert cfg.policies.generate_contracts is True

    with pytest.raises(ValueError):
        PlatformDefaults(prod_auth="invalid_auth")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        PlatformDefaults(secret_provider="unknown_vault")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw_env", "expected"),
    [
        ("prod", "prod"),
        (" production ", "production"),
        ("prd-us-east", "prd-us-east"),
    ],
)
def test_platform_defaults_prod_environment_valid(raw_env: str, expected: str) -> None:
    assert PlatformDefaults().prod_environment == "prod"
    assert PlatformDefaults(prod_environment=raw_env).prod_environment == expected


@pytest.mark.parametrize(
    "bad_env",
    [
        "",
        "   ",
        "prod\nline",
        "prod\r",
        'prod"env',
        "prod'env",
        "prod\\env",
        "prod\tenv",
        "prod\x00env",
        "prod\x7fenv",
    ],
)
def test_platform_defaults_prod_environment_invalid(bad_env: str) -> None:
    with pytest.raises(ValueError, match="defaults.prodEnvironment"):
        PlatformDefaults(prod_environment=bad_env)


@pytest.mark.parametrize(
    ("raw_endpoint_env", "expected"),
    [
        (None, None),
        ("DPF_EXPORT_WEBHOOK_URL", "DPF_EXPORT_WEBHOOK_URL"),
        (" _HOOK_1 ", "_HOOK_1"),
        ("LEDGER_HOOK_URL", "LEDGER_HOOK_URL"),
    ],
)
def test_export_target_endpoint_env_valid(
    raw_endpoint_env: str | None, expected: str | None
) -> None:
    target = ExportTarget(
        name="hook",
        from_mart="mart_invoices",
        destination="webhook",
        endpoint_env=raw_endpoint_env,
    )
    assert target.endpoint_env == expected


@pytest.mark.parametrize(
    "bad_endpoint_env",
    [
        "",
        "   ",
        "123_HOOK",
        "FOO-BAR",
        "FOO BAR",
        "FOO.BAR",
        "FOO\nBAR",
        "FOO }}\n      run: pwn",
    ],
)
def test_export_target_endpoint_env_invalid(bad_endpoint_env: str) -> None:
    with pytest.raises(ValueError, match="Invalid endpointEnv"):
        ExportTarget(
            name="hook",
            from_mart="mart_invoices",
            destination="webhook",
            endpoint_env=bad_endpoint_env,
        )


@pytest.mark.parametrize("backend", ["auto", "postgres", "engine"])
def test_platform_defaults_sqlmesh_state_backend_and_schema_valid(backend: str) -> None:
    defaults = PlatformDefaults(
        sqlmesh_state_backend=backend,  # type: ignore[arg-type]
        sqlmesh_state_schema=" custom_state_1 ",
    )
    assert defaults.sqlmesh_state_backend == backend
    assert defaults.sqlmesh_state_schema == "custom_state_1"
    assert PlatformDefaults().sqlmesh_state_backend == "auto"
    assert PlatformDefaults().sqlmesh_state_schema is None


@pytest.mark.parametrize(
    "bad_schema",
    ["", "   ", "123_state", "bad-schema", "bad.schema", "bad schema", "bad\nschema"],
)
def test_platform_defaults_sqlmesh_state_schema_invalid(bad_schema: str) -> None:
    with pytest.raises(ValueError, match="defaults.sqlmeshStateSchema"):
        PlatformDefaults(sqlmesh_state_schema=bad_schema)


def test_platform_defaults_sqlmesh_state_backend_invalid_and_databricks_guard() -> None:
    with pytest.raises(ValueError):
        PlatformDefaults(sqlmesh_state_backend="sqlite")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="sqlmeshStateBackend='engine'.*databricks"):
        PlatformDefaults(prod_engine="databricks", sqlmesh_state_backend="engine")
    assert (
        PlatformDefaults(prod_engine="databricks", sqlmesh_state_backend="auto").prod_engine
        == "databricks"
    )
    assert (
        PlatformDefaults(prod_engine="databricks", sqlmesh_state_backend="postgres").prod_engine
        == "databricks"
    )
