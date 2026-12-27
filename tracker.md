# Project Tracker (composer)

## Part 1: Project Related
### Current Verified Snapshot:
- 2026-12-26: **1.14.0b1 published + accepted** (#134 `d61724c`, tag `v1.14.0b1`, `:v1.14.0b1` = `:beta` `8ebce4bd…`, `:latest` stays 1.13.3); PASS on testbed-dlux and three throwaway stacks, one purged and started from nothing (`testbeds/dlux/.xclude/composer-1.14.0b1-beta-channel-2026-12-26/report.md`). **1.14.0b2 published 2026-12-26 + accepted 2026-12-27** (#135 `96893d4`, tag `v1.14.0b2`, `:beta` `8fd7aa9d…`) together with DjangoLux 1.21.0b1: old start.sh with the new Composer and the reverse, update and rollback on the card, a new project purged and started again, PASS (`testbeds/dlux/.xclude/1.21.0b1-composer-1.14.0b2-2026-12-27/report.md`). Holds the way up for stacks from before DjangoLux 1.16 and clear container names. On `main` since: base image and release action updates (#123, #124). 1.14 is the split, on `main` 1.13.3 (merged 2026-12-26; its fixes were in the packages already): 29 large modules are packages (largest file 6,208 → 377 lines), no behaviour changed by the split, then the bug fixes, one commit each (CHANGELOG `## v1.14.0b1`); `check --fix` touches containers in one place, at the end of the run. `docs/code-map.md` says which file to open. Plan, proofs and tools: `.xclude/plans/modular-split.md` and `split-tools/` in that checkout; private notes in its `.xclude/audits/`.
- 2026-12-26: **1.13.2 stable published + accepted** (#130 `3f15199`, tag `v1.13.2`, `:latest` = `:v1.13.2` = `:beta` `589ba5dc…`, signed) = 1.13.2b3 promoted (#127, #128, #129); works with DjangoLux 1.19 and 1.20. Everything on the runtime volume goes through `composer/volume_files.py`. Security release, advisory GHSA-mcx7-c4v2-2p28; servers look at redis's `command:` afterwards. testbed-dlux beta and stable channel PASS.
- 2026-12-26: **1.13.3 stable** = 1.13.3b2 promoted (#131, #132; b2 `b1edbf67…` accepted on testbed-dlux with DjangoLux 1.20.0). From here on the 1.13 line takes only security fixes and faults that can hurt a running server; improvements go to 1.14, which is released together with DjangoLux 1.21 (owner, 2026-12-26).
- 2026-12-23: **1.13.0 stable published + accepted** (#121 `070e351`, tag `v1.13.0`, run 51298901625; `:latest` = `:v1.13.0` = `:beta` `2e6a7943…`, signed, GitHub Latest) = the accepted 1.13.0b4 renumbered, paired with DjangoLux 1.19.0 stable. testbed-dlux stable channel PASS. A new project from the published stables starts and passes `check`. Trivy exit 1 on the known plugin CVEs only (`docs/RELEASING.md`).
- 2026-12-23: **1.13.0b4 published + accepted** (#119 `2783f46`, tag `v1.13.0b4`, run 51257297578; `:v1.13.0b4` = `:beta` `69ed7d63…`, `:latest` stays 1.12.7), with DjangoLux 1.19.0b5: the fixes of break-it round 3. Every Compose repair compares the resolved stack before it writes, `secret-quotes`, `file-encoding`, `redis-persistence` with `--stop-writes-on-bgsave-error no`, wrapper 9. Servers see outdated wrappers and the Redis warning until `check --fix`, which recreates `redis`. Beta-channel acceptance PASS (`testbeds/dlux/.xclude/1.19.0b5-beta-channel-2026-12-23/report.md`). Next: 1.13.0 stable with DjangoLux 1.19.0, after ScanLink 1.0.0b1.
- 2026-12-21: **1.13.0b3 published + accepted** (#117 `aa8f4b8`, tag `v1.13.0b3`, run 50842631466; `:v1.13.0b3` = `:beta` `381a06a7…`, `:latest` unchanged), with DjangoLux 1.19.0b3: Composer-row release notes from `agent-check`, `DLUX_GOOGLE_*`/`DLUX_APPLE_*` sign-in names (`check` names old ones, `--fix` renames), release notes refused when the Updates card would cut them, `dlux update --version` refuses a release the image's copy would shadow, and #116. Beta-channel acceptance on testbed-dlux PASS (DjangoLux's report `testbeds/dlux/.xclude/1.19.0b3-beta-channel-2026-12-21/`).
- 2026-12-20: **1.13.0b1 and b2 published + accepted** (#112 `04141d8` with DjangoLux 1.19.0b1; #114 `57b1023` with 1.19.0b2). b1: `dlux-key` (check, `--fix` creates or takes the key at a terminal), no way back into locked secrets, `signin-env`. b2: stack schema 6 (`send-files`), `https`, the check before every start (`pre-check`, `COMPOSER_PRE_CHECK`), `.composer-files`, `check --files`, the image's Composer floor, `django-security`, `.secrets/` hidden from the agent.
- 2026-12-03: **1.12.1 stable** = accepted 1.12.1b2 (composer#84 `bf60456`, `:v1.12.1b2` `0d4a95ab…`, Trivy exit 0; paired beta-channel acceptance with DjangoLux 1.17.1b2/b3 on testbed-dlux) + python base bump #76; paired with DjangoLux 1.17.1 stable.
- **v1.7.0 stable published 2026-10-23**: latest remains1.7.0 after1.8.0b1; maintenance-page ownership, schema3, restart/recreate/logs and image manifest support retained. Paired DjangoLux stable1.13.0 accepted earlier; official testbed now1.13.2.
- **v1.6.0 (stable, 2026-09-30)** = 1.6.0b1 (re-cut once after a CI failure before publishing): the egress relay (`composer/relay.py`, `relay list|approve`, built-in weather ops, sealed secrets), accepted on `testbed-dlux` and one project's dev stack.
- Entrypoints: `python -m composer`, `python composer/main.py`, and Composer-owned `start.sh`/`start.ps1` wrappers.
- Post-start is label-owned; init-container stacks strip updater-era native/label hooks and `check --fix` normalizes compatible legacy forms.
- Nested agent/DLUX CLI is canonical: `agent ...`, `dlux ...`, `update self` (`self update` deprecated alias), `executor ...`.
- Deploy/update runs survive SIGHUP; Compose children use their own session and Ctrl+C still cancels.

### Current Project Adopted Standards:
- Follow `docs/code-map.md`: one job per module, a package is entered through its `__init__`, imports go one way (`tests/test_import_graph.py`). Use argparse; resolve active Compose files early.
- Route Compose operations through the shared command helpers.
- Keep runtime metadata/environment in generated overrides.
- Agent control traffic is outbound HTTPS; localhost HTTP is development-only.
- Preserve deployment originals under `.xclude/` before guarded rewrites.

### Adopted Standards' rules and policies:
- **Beta first, every release, no exceptions** (2026-09-24): `requires_beta_first()` now covers patches too, in this repo and in django-lux. Tag `vX.Y.ZbN`, test it on `:beta`, then tag the stable.
- Secrets are plaintext-only: `.env` -> `secrets/.env` -> `.secrets/.env`.
- Destructive flags require typed confirmation unless `-y` or `COMPOSER_ASSUME_YES=1`; non-TTY fails closed.
- `update` refreshes the deployer (wrapper 5+) then deploys, `pull` only downloads, `update self` updates Composer only, and `-u` is the sole compact update argument.
- Never modify a tagged changelog entry; append changes to the next unreleased version.
- Preserve user changes and move generated caches under `.xclude/`.

### Cross-Cutting Audits if any:
- 2026-07-24 security audit covered protocol, bridge, Docker boundary, registry, subprocess, supply chain, and releases.
- v1.2.7 pins the control origin, blocks credentialed redirects, and validates strict recovery booleans plus full Authorization redaction.

### Current Project's Unsolved Known Bugs:
- **C6 (Low, 2026-12-15)**: the deploy warning for an older resident block says "set COMPOSER_SELF_IMAGE to it", and `updates.md` promises the same, but neither wrapper passes that variable into the container, so it changes nothing from a shell (it works from the secrets file). Forwarding it as is would break the documented `COMPOSER_SELF_IMAGE=… ./start.sh check --beta -y` recovery (`update_pin` refuses when it is set).
- **C7 (Low, 2026-12-15)**: the Operations card's Composer update runs the running executor's code, so an executor on 1.12.4 or older answers "Nothing to update" for a pair `update self` left behind, and the card records a success (it drops its update button until the next check). `./start.sh agent update` on the server moves it; an executor on 1.12.5 has the fix. The card could say the version did not change: DjangoLux side (`_resident_status`).
- **C8 (Low, 2026-12-25)**: a line printed in the instant between the terminal's end and the hangup handler fails (`Errno 5`) and ends the run. Seen only with a loop that prints without pause; a stalled, then closed terminal finishes. Closing it needs a wrapper around stdout.
- C5 is fixed in 1.12.5b1 (#101); nothing else open after the pre-1.19 audit (2026-12-15). The older entries here (shared-volume temp paths and queue bounds, executor peer check, version gate on missing labels, Windows shell reconstruction, the POST-enabled proxy) are fixed and named in the changelog.
- A release that fails before publication is re-cut under the same tag; only a published version is unrecoverable.

### Incomplete Tasks:
- **Priority 1:**
  - [ ] **1.14 (owner, 2026-12-26): beta 1 published on its own, the stable together with DjangoLux 1.21.** It keeps working with DjangoLux 1.19 and 1.20. 1.13.x takes only security fixes and faults that can hurt a running server, from tag `v1.13.3`; each goes into 1.14 by hand straight away (`docs/code-map.md`, last section). **Clear container names** (owner, 2026-12-26: "Add it to 1.14") are in 1.14.0b2; wrapper 10, ready for DjangoLux's scaffold on its local `1.21/wrapper_10`.
  - [ ] **Bugs of the split's note**: 1 to 17 and 23 are done on this side (2026-12-26): a panel's repair ends with exit 4 when it worked and a problem remains, and the gate's rule for "needs newer stack files" stays as it is. DjangoLux's half is on its `1.21/composer_pair`; both ran together on a copy of the testbed (2026-12-26, `196b456`: fine; a repair with a FAIL left was not tried live). What would fail, stop or recreate by surprise stays a warning until the owner says otherwise.
  - [x] **`COMPOSER_VERSION` only where it is read** (composer#116, merged, in 1.13.0b3): one last full recreate on the first start, then Composer upgrades keep `db`, `redis` and the proxy (throwaway-copy trial and testbed-dlux 2026-12-21). `1.12/compose_version_scope` (from `v1.12.7`) can still become 1.12.8 if the owner wants it for 1.12 servers.
  - [ ] **1.12.6 stable published 2026-12-19** (#109 `93ca4e7`, tag `v1.12.6`): the update check's wheel leak and its clean-up (`agent-temp-files`), unchanged releases downloaded once, image-only policies offered only from DjangoLux 1.19.0. Left: affected servers run `./start.sh update self`, then `./start.sh check --fix`.
  - [ ] **The image scan fails on 1.12.6, released anyway by the owner's decision (2026-12-19), not assessed**: CVE-2026-97044, -97047, -97048, -97049, -97050, -97053 (HIGH, Go 1.27.4 and `golang.org/x/net`) in `docker-buildx` 0.39.1 and `docker-compose` 5.8.1, the newest plugins; 1.12.5 has them too. Not in `.trivyignore`. Rebuild and rescan once Docker ships new plugins (`docs/RELEASING.md`).
  - [x] **1.12.3 stable published + accepted 2026-12-09** (#93 `6bc435a`, tag `v1.12.3`, run 48293606304, `:latest` = `:v1.12.3` `0b02c1aa…`, signed, GitHub Latest) = 1.12.3b1 (#92, C4 downgrade guard compares the DjangoLux that runs), paired with DjangoLux 1.17.4 stable; stable-channel card apply of 1.17.4 PASS on testbed-dlux. 1.12.x line closed; next Composer work pairs with DjangoLux 1.18.0.
  - [ ] One project's production server: `./start.sh agent update` + `check --fix` (1.11.2 stable published 2026-11-29, composer#55).
  - [x] **1.12.4 stable published 2026-12-10** (#99 `29a465c`, tag `v1.12.4`, run 48591331272, `:latest` = `:beta` = `:v1.12.4` `2519475821e3…`, signed, GitHub Latest) = 1.12.4b1 promoted (sign-in relay operations #96, celery/proxy checks on DjangoLux 1.18.0 #95). Paired with DjangoLux 1.18.0 (tag `v1.18.0`). 1.12.4b1 accepted with DjangoLux 1.18.0b1 on the testbed-dlux beta channel.
  - [x] **1.12.5 stable published 2026-12-15** (#103 `81f3baa`, tag `v1.12.5`, `:v1.12.5` `06cfa7c61cd0…`, signed) = 1.12.5b1 promoted: C5 (#101).
  - [ ] `release_channels_plan.md` remaining: the shared reference-stack acceptance harness (§7), published-artifact acceptance as a dependent job (§3.8), promotion serialization/alias comparison under concurrency (§3.6), and a Composer 1.4.0 retirement inventory (§9 — none exists yet). 1.9.0b1/1.4.0b1 stay the first feature betas.
  - [ ] Live verify the hardened inline update on a real stack: panel-triggered apply, agent stages, executor swaps, and DjangoLux reports the new version.
  - [ ] After publishing v1.3.6, run `./start.sh check --fix -y` on a project of that age and confirm the missing label is installed with a `.xclude/` backup.
  - [ ] Live verify full startup via the published wrapper/image: `-d`, `-d -mm`, and `-d -nm`; each must run one migrator and return its failure status.
  - [ ] Run `./start.sh self update` from each deployment root once v1.3.12 is tagged.
  - [ ] Live verify on a real deployment: after `./start.sh update`, DLUX's image-update indicator clears within ~30s (agent must see the new local digest through the read-only proxy).
  - [ ] Live verify detach: close the terminal mid-`update` (native + `start.sh`), confirm the deploy finishes and `composer-detached.log` fills; Ctrl+C still exits 130.
- **Priority 2:**
  - [ ] Derive restart safety from DLUX `org.dlux.restart=safe|protected` labels instead of hardcoded names.
  - [ ] Add shared `check` drift checks for raw Docker socket mounts and the `dlux_runtime` rw/ro split.
  - [ ] Add `provenance: mode=max` + `sbom: true` to the release build-push step (Scout attestation policy).
- **Completed Recently:**
  - [x] 2026-11-29 `1.11/stack_file_writes` (1.11.2b1): `safe_files.rewrite_stack_file` / `replace_stack_file` / `archive_stack_file` / `owner_for`, `composer.stack_owner` heal; replaces 1.11.1's `stack_owned` patch.
  - [x] v1.3.14b1 channels: `versions.py` (real PEP 440 via `packaging`, now a declared image dep) replaces three hand-rolled regexes that each broke on prereleases — the candidate sort tied `b2`/`b10`, `version_sort_key` tied a beta with its own final (breaking rollback and prune), and `_version_at_least` let `1.3.14b1` satisfy `>=1.3.14`. Plus `dlux_channel.py` (read-only policy + request), `channel_config.py` + wrappers at marker 3, `dlux channel`, `check --beta|--stable` as one operation over wrapper *and* resident pair, and `release_tag.py` tag classification with the `:beta`-never-moves-backwards rule (2026-09-08).
### One-line info about last verified Tests:
- 2026-12-27: `v1.14.0b2`: suite 2,891 OK, also beside DjangoLux 1.21.0b1's release branch (27 skipped); an old project's stack (DjangoLux 1.12, Composer 1.6) brought up on a throwaway testbed, PASS (report kept outside the repository); and `aligned` with a DjangoLux 1.20.2 copy that has wrapper 10 (`DLUX_CHECKOUT`; against any released scaffold the alignment test fails before 1.21.0b1); both wrappers run for real (bash 3.2 and 5, PowerShell 7.5). `v1.14.0b1`: suite 2,838 OK; `scaffold_alignment.py` aligned with DjangoLux 1.20.2 and the 1.21 work; image built, `smoke-test.sh` passed; every definition of 1.13.3 compared with 1.14 (2,448 of 2,609 identical, the rest read by eight reviewers: six small faults, fixed); live: a repair with a FAIL left open (exit 4), a power cut, a broken image, a complete purge. Do not run the suite in two containers on one checkout: they share its operation lock.
- 2026-12-26: `v1.13.3b2`: suite 2,611 OK with `DLUX_CHECKOUT` (DjangoLux 1.20.0), `scaffold_alignment.py` aligned; the volume, agent and log tests on Linux as root without capabilities and as uid 10001. Never run two suites on one checkout: they refuse each other's lock in `.xclude/composer-check/`.
- 2026-12-23: `v1.13.0b4`: suite 2,430 OK with `DLUX_CHECKOUT`, `scaffold_alignment.py` aligned (GitHub's CI skips it: no DjangoLux checkout; its Compose is older than 5.3 and refuses `pre_start`, so tests use `tests/compose_model.py`); testbed-dlux: `check --beta -y`, `check --fix` twice (the second changes nothing), PASS.
- 2026-12-21: `v1.13.0b3`: suite 2,359 OK (18 skipped) with `DLUX_CHECKOUT`, `scaffold_alignment.py` aligned; throwaway-copy trial with DjangoLux 1.19.0b3 PASS (F1 notes length, F3 update below the image fixed); testbed-dlux beta channel PASS: `check --beta -y` moved the pair 1.13.0b2 → 1.13.0b3.
- 2026-12-19: `1.12.6` stable candidate: suite 2,212 OK (18 skipped) beside DjangoLux main `2e663eec` (run it in the foreground: the Ctrl+C test fails in a background job); `scaffold_alignment.py` `aligned`; `release_tag v1.12.6` stable/latest. Code identical to 1.12.6b2. `v1.12.6b2` beta channel on testbed-dlux (DjangoLux 1.18.9b5): PASS, report right after `check --fix` (`testbeds/dlux/.xclude/1.12.6b2-beta-channel-2026-12-19/report.md`).
- Host Python cannot run the suite (no cryptography/packaging/yaml): use a venv with CI's set (`PyYAML==6.0.3 "packaging>=23.2" "cryptography>=42"`), or run it in the built image with `pip install PyYAML==6.0.3` and the folder that holds both repositories mounted at `/depy`, so the sibling `pkg-django-lux` comparisons run.
### One-line info about last time edited Docs:
- 2026-12-26: 1.14: `code-map.md` (new); `check.md`, `maintenance-page.md`, `proxy.md`, `deploying.md`, `updates.md`, `stack-migrations.md`, `app-permissions.md`, `resident-pair.md`, `agent-protocol-v1.md`, `stack-files.md`, `executor-hardening.md`.
- 2026-12-23: 1.13.0b4: `check.md`, `deploying.md`, `executor-hardening.md`, `proxy.md`, `stack-migrations.md`, `updates.md`, `commands.md`, `RELEASING.md`.
- 2026-12-21: 1.13.0b3: `updates.md` (`dlux update` and a release at or below the image's; release notes for the Composer row), `check.md` (sign-in variable names), `RELEASING.md` (notes the Updates card would cut).
- 2026-12-21: `1.12/compose_version_scope`: `deploying.md` (How a run behaves: Version, Runtime override); CHANGELOG `## Unreleased`.

## Part 2: Global
### Global Standard Helpers, Shortcuts, Info, etc.:
- `run_docker_compose()` and its streaming variant wrap Compose; `read_composer_version()` reads `VERSION`.

### Global Rulesets:
- Down mode bypasses startup checks; retry discovery after secrets when interpolation blocks the initial pass.
- Preserve unrelated worktree changes; never delete files; keep `tracker.md` below 100 lines.

### Agent Handoff Rules:
- 1.11.2: servers on 1.11.0 get root-owned files from their own `update self` / `agent update` (1.11.0 writes the pin); the `check --fix` after it (1.11.2) gives them back.
- Docs: each subject has one topic doc under `docs/` (`docs/README.md` lists them); new docs go there, never back into README.
- Re-run syntax/tests after edits; latest generated caches moved to `.xclude/test-cache-20260905-nested-commands/`.

### References and Links:
- Docker Compose CLI reference: https://docs.docker.com/engine/reference/commandline/
- Docs index: `docs/README.md`; security model: `docs/executor-hardening.md`. Fleet-mgmt plan (dlux repo): `panelPLAN.md` §2.3.
