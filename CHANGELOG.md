# Changelog

## [0.7.0](https://github.com/tjirab/dpf/compare/v0.6.0...v0.7.0) (2026-12-25)


### Features

* **ci:** support prod execution in synthesized product workflows ([#88](https://github.com/tjirab/dpf/issues/88)) ([cd7772f](https://github.com/tjirab/dpf/commit/cd7772f8f83d228e0ce3cda0cc933015fdfced29))
* **prod:** Databricks support, secret-provider hooks, streaming exports, and contract exporters ([#80](https://github.com/tjirab/dpf/issues/80)) ([c558e60](https://github.com/tjirab/dpf/commit/c558e6090c2f0719d20199c897f8e946310df6f8))
* **sqlmesh:** add prod state_connection and workspace prod dependency group ([#94](https://github.com/tjirab/dpf/issues/94)) ([067e105](https://github.com/tjirab/dpf/commit/067e105517ffd1b1b13b336fd342018a9ab5ba11))


### Bug Fixes

* **plugins:** ensure external entry_point plugins deterministically override built-ins ([#86](https://github.com/tjirab/dpf/issues/86)) ([69b9686](https://github.com/tjirab/dpf/commit/69b968691122242693476de48576a97318e2f3b0))


### Documentation

* add product direction, security policy, and refresh architecture and agent guides ([#100](https://github.com/tjirab/dpf/issues/100)) ([0ce3515](https://github.com/tjirab/dpf/commit/0ce3515b26d9e29d7fe61dd837c9b062cc3393b9))

## [0.6.0](https://github.com/tjirab/dpf/compare/v0.5.0...v0.6.0) (2026-12-17)


### Features

* **dlt:** support prodEngine reads, secrets fallback, and provider prod extras ([#79](https://github.com/tjirab/dpf/issues/79)) ([301bb24](https://github.com/tjirab/dpf/commit/301bb24523c8ebdde643efb4d2e63c161fa007ec))
* **policy:** tiered enforcement (warn/ratchet/error) and expiring waivers ([#68](https://github.com/tjirab/dpf/issues/68)) ([4db575a](https://github.com/tjirab/dpf/commit/4db575a389160c2dab73e1d660c67b8e72e516bf))
* **workspace:** isolate per-product runtime environments and narrow affected triggers ([#74](https://github.com/tjirab/dpf/issues/74)) ([c6bf83c](https://github.com/tjirab/dpf/commit/c6bf83c316ef7aa3fccf232e8aedf7c139f62cf3))

## [0.5.0](https://github.com/tjirab/dpf/compare/v0.4.0...v0.5.0) (2026-12-16)


### ⚠ BREAKING CHANGES

* **cli:** streamline CLI into check/doctor/status, dpf product group, and design guardrails ([#60](https://github.com/tjirab/dpf/issues/60))

### Features

* **cli:** streamline CLI into check/doctor/status, dpf product group, and design guardrails ([#60](https://github.com/tjirab/dpf/issues/60)) ([6bd362a](https://github.com/tjirab/dpf/commit/6bd362ad2b080b4b5c20145c193516d3b95e6e36))


### Bug Fixes

* **policy:** exclude cyclic products from consumes depth checks ([#59](https://github.com/tjirab/dpf/issues/59)) ([5fff003](https://github.com/tjirab/dpf/commit/5fff00329272529b6ebd1c39aeef56ee27e71d1d))

## [0.4.0](https://github.com/tjirab/dpf/compare/v0.3.0...v0.4.0) (2026-12-14)


### Features

* **sync:** safe managed-file sync, per-file eject, and custom product dependencies ([#45](https://github.com/tjirab/dpf/issues/45)) ([906bfe9](https://github.com/tjirab/dpf/commit/906bfe9ec514e85092ee07c8688aa983a8b7fc4b))
* **workspace:** opt-in horizontal providers and adopt-in-place brownfield mode ([#54](https://github.com/tjirab/dpf/issues/54)) ([d3547b0](https://github.com/tjirab/dpf/commit/d3547b05361483c214b1759b156cd3da2056f2e8))

## [0.3.0](https://github.com/tjirab/dpf/compare/v0.2.0...v0.3.0) (2026-12-14)


### Features

* add opt-in tff provider, dpf.policies plugins, and manifest fitness rules ([#32](https://github.com/tjirab/dpf/issues/32)) ([1b853d8](https://github.com/tjirab/dpf/commit/1b853d882e45030cc6e66647db93ca6992753b20))
* **cli:** full product lifecycle commands with comment-preserving YAML edits ([#37](https://github.com/tjirab/dpf/issues/37)) ([3d8f7f5](https://github.com/tjirab/dpf/commit/3d8f7f5bd94e396c57bc24a6f1d62cb61a5334a0))
* implement API capability, multi-source ingestion, rETL sinks, local ATTACH, and explorer ([#30](https://github.com/tjirab/dpf/issues/30)) ([8f8732f](https://github.com/tjirab/dpf/commit/8f8732f31efd6d67dffb6e2c46f00578bb2f443c))


### Documentation

* **readthedocs:** add Read the Docs site, Playfair Display logo, and custom theme ([#36](https://github.com/tjirab/dpf/issues/36)) ([931acca](https://github.com/tjirab/dpf/commit/931acca1255caa2bda01f43f9377814f29da2341))

## [0.2.0](https://github.com/tjirab/dpf/compare/v0.1.0...v0.2.0) (2026-12-13)


### Features

* **cli:** add cursor and checkbox onboarding menus to dpf init ([#20](https://github.com/tjirab/dpf/issues/20)) ([07fa0c0](https://github.com/tjirab/dpf/commit/07fa0c07cb92c67c904622188652fa651dae3c59))
* **cli:** add dpf info and dpf debug diagnostic commands ([#26](https://github.com/tjirab/dpf/issues/26)) ([88e67ec](https://github.com/tjirab/dpf/commit/88e67ec4db4109caf1f49065043af51f3ffeae09))
* **cli:** auto-sync and validate workspace dependencies in dev, add, and sync ([#21](https://github.com/tjirab/dpf/issues/21)) ([b21ce3e](https://github.com/tjirab/dpf/commit/b21ce3e662bf8cb172d9f2e251c5f18eefc362a6))
* **cli:** unify Rich table layouts and add --output table|json|txt ([#8](https://github.com/tjirab/dpf/issues/8)) ([60611e5](https://github.com/tjirab/dpf/commit/60611e5e95c8d4bc9b7ce874ff609a44c39426ad))
* **cli:** upgrade CLI UX (interactive prompts, diffs, status, doctor, JSON output) ([53470e8](https://github.com/tjirab/dpf/commit/53470e866dffe4207aa8badfe1f6ca90c313d729))
* **cli:** upgrade CLI UX with prompts, diffs, status, doctor, and JSON output (closes [#2](https://github.com/tjirab/dpf/issues/2)) ([d1b490d](https://github.com/tjirab/dpf/commit/d1b490d356b0887b18108a19c40c402a5a2b9407))
* **contracts:** support cross-product consumes dependencies (closes [#4](https://github.com/tjirab/dpf/issues/4)) ([#15](https://github.com/tjirab/dpf/issues/15)) ([9e6b617](https://github.com/tjirab/dpf/commit/9e6b6172e1220545689b4bed4b31ab35dc93f7c5))
* **core:** initialize Data Product Factory (dpf) CLI and two-pass synthesizer ([b36f08b](https://github.com/tjirab/dpf/commit/b36f08b07350f2f793dd5fe3360e7fb5713d1dd8))
* **plugins:** add Streamlit BI, Dagster, and static catalog providers (closes [#6](https://github.com/tjirab/dpf/issues/6)) ([#17](https://github.com/tjirab/dpf/issues/17)) ([0069317](https://github.com/tjirab/dpf/commit/00693172c251688a4cb8ff735449f0a77354cd16))
* **release:** add release-please GitHub releases and dpf upgrade command ([#24](https://github.com/tjirab/dpf/issues/24)) ([9e6e9eb](https://github.com/tjirab/dpf/commit/9e6e9eb5c5ce6735709f12b0094ad4b18ed5e991))
* **sync:** detect orphaned managed files and add --prune ([#10](https://github.com/tjirab/dpf/issues/10)) ([ac21dbe](https://github.com/tjirab/dpf/commit/ac21dbeb0e316d43a8586afc37b2a9994b64023e))
* **transform:** add dbt-core provider and engine-selection onboarding ([#19](https://github.com/tjirab/dpf/issues/19)) ([760f69c](https://github.com/tjirab/dpf/commit/760f69cff558f5076bb903b723d0fdb3bd8aa34b))


### Bug Fixes

* **ci:** declare dpf in synthesized workspace dev deps and CI fallback (closes [#1](https://github.com/tjirab/dpf/issues/1)) ([#9](https://github.com/tjirab/dpf/issues/9)) ([6e3964b](https://github.com/tjirab/dpf/commit/6e3964becff456038fde6f63b15e9fcabe50511e))
* **models:** default dpfVersion to null so uv sync works without PyPI ([#22](https://github.com/tjirab/dpf/issues/22)) ([b8154dc](https://github.com/tjirab/dpf/commit/b8154dcf6366656a72f1f14a1e38dfbcafb9b0e8))


### Performance Improvements

* **cli:** lazily import heavy dependencies per subcommand ([#25](https://github.com/tjirab/dpf/issues/25)) ([5a27a86](https://github.com/tjirab/dpf/commit/5a27a86f71c88fa9a14a68f07204cae0f40b0131))


### Documentation

* **architecture:** document two-pass synthesis and lifecycle architecture ([#11](https://github.com/tjirab/dpf/issues/11)) ([535c6b3](https://github.com/tjirab/dpf/commit/535c6b37dddff0216acaa268764ad8643c9c9df5))
