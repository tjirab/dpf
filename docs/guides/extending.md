# Extending `dpf` (Plugins)

`dpf` discovers external Pass 1 and Pass 2 providers dynamically using Python `importlib.metadata.entry_points`.

---

## Entry-Point Groups

| Entry-Point Group | Pass | Protocol | Built-in Providers |
| :--- | :--- | :--- | :--- |
| `dpf.providers.ingestion` | Pass 1 | `ProductCapabilityProvider` | `dlt` |
| `dpf.providers.transformation` | Pass 1 | `ProductCapabilityProvider` | `sqlmesh`, `dbt` |
| `dpf.providers.export` | Pass 1 | `ProductCapabilityProvider` | `dlt` |
| `dpf.providers.bi` | Pass 1 | `ProductCapabilityProvider` | `streamlit` |
| `dpf.providers.api` | Pass 1 | `ProductCapabilityProvider` | `fastapi` |
| `dpf.workspace.providers` | Pass 2 | `WorkspaceCapabilityProvider` | `core_workspace`, `github_actions`, `codeowners`, `dagster`, `catalog` |

Providers are indexed by `provider.name` inside each group:

- Registering a **new `name`** adds a new capability or horizontal workspace provider (for Pass 1, allow-list it in `platform.yaml`).
- Registering an **existing `name`** (such as `"dlt"` or `"core_workspace"`) cleanly overrides the built-in implementation.

---

## Example: Custom Horizontal Workspace Provider

Implement the `WorkspaceCapabilityProvider` protocol (`name` attribute + `resolve(workspace_ir)`):

```python
from pathlib import Path
from dpf.ir import FileOwnership, FileSpec, WorkspaceIR


class DataHubCatalogProvider:
    name = "datahub"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        lines = [
            f"- {p.manifest.qualified_id} ({p.manifest.metadata.owner})"
            for p in workspace_ir.products
        ]
        return [
            FileSpec(
                relative_path=Path("catalog/datahub_manifest.txt"),
                content="\n".join(lines),
                ownership=FileOwnership.MANAGED,
            )
        ]
```

Register it in your plugin package's `pyproject.toml`:

```toml
[project.entry-points."dpf.workspace.providers"]
datahub = "my_dpf_plugin:DataHubCatalogProvider"
```

Install the plugin alongside `dpf` and verify registration with:

```bash
dpf plugins
```
