# Plugins, Policy & Synthesizer API Reference

Entry-point plugin discovery (`dpf.plugins`), governance validation (`dpf.policy`), and SHA-256 synthesis/drift detection (`dpf.synthesizer`).

---

## Plugin Discovery (`dpf.plugins`)

::: dpf.plugins.DiscoveredPlugin
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.plugins.load_product_providers
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.plugins.load_workspace_providers
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.plugins.list_registered_providers
    options:
      show_root_heading: true
      heading_level: 2

---

## Policy Validation (`dpf.policy`)

::: dpf.policy.PolicyViolation
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.policy.validate_workspace
    options:
      show_root_heading: true
      show_source: true
      heading_level: 2

---

## Synthesizer & Drift Detection (`dpf.synthesizer`)

::: dpf.synthesizer.SyncActionKind
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.synthesizer.SyncAction
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.synthesizer.DriftIssue
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.synthesizer.OrphanedFile
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.synthesizer.render_file_content
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.synthesizer.compute_sync_plan
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.synthesizer.apply_sync_plan
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.synthesizer.check_managed_drift
    options:
      show_root_heading: true
      heading_level: 2

::: dpf.synthesizer.find_orphaned_managed_files
    options:
      show_root_heading: true
      heading_level: 2
