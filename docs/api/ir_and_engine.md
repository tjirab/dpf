# IR & Compilation Engine API Reference

Intermediate representation dataclasses, provider protocols, and two-pass compilation orchestrator in `dpf.ir` and `dpf.engine`.

---

## Intermediate Representation (`dpf.ir`)

::: dpf.ir.FileOwnership
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.ir.FileSpec
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.ir.ExposedDataset
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.ir.ExposedMart
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.ir.ProductIR
    options:
      show_root_heading: true
      show_source: true
      heading_level: 2

::: dpf.ir.WorkspaceIR
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.ir.ProductCapabilityProvider
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.ir.WorkspaceCapabilityProvider
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.ir.mart_contract_columns
    options:
      show_root_heading: true
      heading_level: 2

---

## Compilation Engine (`dpf.engine`)

::: dpf.engine.resolve_workspace
    options:
      show_root_heading: true
      show_source: true
      heading_level: 2

::: dpf.engine.default_product_providers
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.engine.default_workspace_providers
    options:
      show_root_heading: true
      heading_level: 2
