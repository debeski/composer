# Project Tracker (composer)

## Part 1: Project Related
### Current Verified Snapshot:
- 2026-11-29: **1.12.0b2 published + accepted** (#60 `8fa2b2e`, tag `v1.12.0b2`, run 46312616919; `:v1.12.0b2` = `:beta` `ab3e026b…`; Trivy exit 0): image-only update policies (`DLUX_UPDATE_POLICY` = `all` / `none` / comma list of `inline`, `image`, `composer`), dormant until DjangoLux 1.18.0 (ledger E18). Accepted on testbed-dlux with DjangoLux 1.17.0b3 (`testbeds/dlux/.xclude/1.12.0b2-beta-channel-2026-11-29/report.md`). 1.12.0b1 published + accepted the same day (#56/#57/#58). **1.12.0 stable prepared** on `1.12/release_1_12_0` (owner: "Yes, cut 1.12.0", held for the policy, then "Yes, take it here").
- 2026-11-29: **1.11.2b1 published + accepted** (#54 `b9170fa`, tag `v1.11.2b1`, run 46270365733; `:v1.11.2b1` = `:beta` `12cb7f21…`): one in-place write for every stack file, wrappers + secrets by rename (refused where the owner cannot be kept, e.g. composer-executor), archives owned like the folder, `stack-file-owner` heal. Real 1.11.0 -> 1.11.2b1 `update self` as a deploy user on a Linux volume: `cp` denied before `check --fix`, OK after, no manual `chown` (`testbeds/dlux/.xclude/1.11.2b1-beta-channel-2026-11-29/report.md`). **1.11.2 stable prepared** on `1.11/stable_1_11_2`. 1.11.1 stable (#53) was half the fix.
- 2026-11-19: **1.10.2b2 published + accepted** (#37 merged on the owner's OK, tag `v1.10.2b2` on main d0ffb07; `:v1.10.2b2` = `:beta` `8366dea9`, `:latest` stays 1.10.1) = #35 `relay-version` + #36 `dlux rollback` no-op, with DjangoLux 1.16.2b2. Pre-publish (2026-11-18) and beta-channel acceptance PASS on testbed-dlux (`testbeds/dlux/.xclude/1.16.2b2-*/report.md`: `update self` 1.10.2b1 -> 1.10.2b2, `relay-version` OK, rollback on the image release a no-op). **1.10.2 stable prepared** on `1.10/release_1_10_2` = 1.10.2b2 renumbered, paired with DjangoLux 1.16.2; not tagged.
- 2026-12-03: **1.12.1 stable** = accepted 1.12.1b2 (composer#84 `bf60456`, `:v1.12.1b2` `0d4a95ab…`, Trivy exit 0; paired beta-channel acceptance with DjangoLux 1.17.1b2/b3 on testbed-dlux) + python base bump #76; paired with DjangoLux 1.17.1 stable.
- 2026-10-31: **v1.9.2 SECURITY published** (tag on main f780f30; `:latest`=`:beta`=`:v1.9.2` digest 10dbc4029875, GitHub stable) with DjangoLux 1.15.3: `check` stored-files FAIL for a proxy serving `/media/` without auth (hand-edited = WARN), `check --fix` migrates an unmodified generated proxy to stack schema 4 once DjangoLux is 1.15.3+ and exits 0 after fixing. Betas 1.9.2b1/b2 accepted on testbed-dlux. Advisory GHSA-8c56-w8rg-wcff (django-lux) published. Consumer 1.15.2 releases with own /media/ rules classify custom (WARN).
- **v1.7.0 stable published 2026-10-23**: latest remains1.7.0 after1.8.0b1; maintenance-page ownership, schema3, restart/recreate/logs and image manifest support retained. Paired DjangoLux stable1.13.0 accepted earlier; official testbed now1.13.2.
- **v1.7.0b1 (beta, published + accepted 2026-10-21; `:v1.7.0b1` + `:beta`, tag `d51d7bf` on `1.7/maintenance_page`)**: maintenance page in the image (`composer/assets/maintenance/`, agent publishes on start, `composer maintenance publish [--override]`), `check`/`check --fix` migration to stack schema 3 (validated proxy rewrite, mount dropped, custom page kept as `.proxy/maintenance/`, restamp 2->3), override publishing for new stacks, `release-manifest.json` replaces `VERSION` (image derives `/app/VERSION`, label `org.dlux.composer.release-manifest`). 834 tests OK; smoke test OK; pre-publish testbed migration accepted (evidence `pkg-django-lux/main/.xclude/validation/composer-1.7.0b1-prepublish-2026-10-21/`). Pairs with DjangoLux 1.13.0b1 (schema 3 scaffold).
- 2026-10-24 **`1.9/ocr` locally accepted**, paired DjangoLux `1.15/ocr` 686a5ca: OCR allow-list/lifecycle, unscoped project-image updates and ASCII wrappers v4. OCR now runs from the project image, not a separate registry image. Dev testbed `depy/testbed-dlux-ocr` :8097 uses Composer `--dev`; real settings Stop/Start and queued-scan recovery PASS. No push/tag; Archive unchanged.
- **v1.6.0 (stable, 2026-09-30)** = 1.6.0b1 (re-cut once after a CI failure before publishing): the egress relay (`composer/relay.py`, `relay list|approve`, built-in weather ops, sealed secrets), accepted on `testbed-dlux` and the sales CRM dev stack.
- Entrypoints: `python -m composer`, `python composer/main.py`, and Composer-owned `start.sh`/`start.ps1` wrappers.
- Post-start is label-owned; init-container stacks strip updater-era native/label hooks and `check --fix` normalizes compatible legacy forms.
- Nested agent/DLUX CLI is canonical: `agent ...`, `dlux ...`, `update self` (`self update` deprecated alias), `executor ...`.
- Deploy/update runs survive SIGHUP; Compose children use their own session and Ctrl+C still cancels.

### Current Project Adopted Standards:
- Use argparse and existing mixin/helper boundaries; resolve active Compose files early.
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
- C5 is fixed in 1.12.5b1 (#101); nothing else open after the pre-1.19 audit (2026-12-15). The older entries here (shared-volume temp paths and queue bounds, executor peer check, version gate on missing labels, Windows shell reconstruction, the POST-enabled proxy) are fixed and named in the changelog.
- A release that fails before publication is re-cut under the same tag; only a published version is unrecoverable.

### Incomplete Tasks:
- **Priority 1:**
  - [ ] **Composer 1.12.6** = the temporary wheel folder leak (#106 `032343b`, merged; 1.3.7 to 1.12.5 affected, about 0.4 GB a day per agent), `check --fix` for what is left (`agent-temp-files`), unchanged releases downloaded once (`WheelMemory`), and image-only policies offered only from DjangoLux 1.19.0 (`PATH_LIST_DJANGOLUX`; no 1.18 release reads them). **1.12.6b1 prepared** on `1.12/release_1_12_6b1` (manifest, CHANGELOG `## v1.12.6b1`, advisory names 1.12.6); push, merge and tag on the owner's OK. Then accept on the testbed-dlux beta channel (`update self`, `check --fix`, the new agent over several checks, a manual check and an update from the Operations card), scan the image, stable.
  - [x] **1.12.3 stable published + accepted 2026-12-09** (#93 `6bc435a`, tag `v1.12.3`, run 48293606304, `:latest` = `:v1.12.3` `0b02c1aa…`, signed, GitHub Latest) = 1.12.3b1 (#92, C4 downgrade guard compares the DjangoLux that runs), paired with DjangoLux 1.17.4 stable; stable-channel card apply of 1.17.4 PASS on testbed-dlux. 1.12.x line closed; next Composer work pairs with DjangoLux 1.18.0.
  - [ ] eservices production: `./start.sh agent update` + `check --fix` (1.11.2 stable published 2026-11-29, composer#55).
  - [x] **1.12.4 stable published 2026-12-10** (#99 `29a465c`, tag `v1.12.4`, run 48591331272, `:latest` = `:beta` = `:v1.12.4` `2519475821e3…`, signed, GitHub Latest) = 1.12.4b1 promoted (sign-in relay operations #96, celery/proxy checks on DjangoLux 1.18.0 #95). Paired with DjangoLux 1.18.0 (tag `v1.18.0`). 1.12.4b1 accepted with DjangoLux 1.18.0b1 on the testbed-dlux beta channel.
  - [x] **1.12.5 stable published 2026-12-15** (#103 `81f3baa`, tag `v1.12.5`, `:v1.12.5` `06cfa7c61cd0…`, signed) = 1.12.5b1 promoted: C5 (#101).
  - [ ] `release_channels_plan.md` remaining: the shared reference-stack acceptance harness (§7), published-artifact acceptance as a dependent job (§3.8), promotion serialization/alias comparison under concurrency (§3.6), and a Composer 1.4.0 retirement inventory (§9 — none exists yet). 1.9.0b1/1.4.0b1 stay the first feature betas.
  - [ ] Live verify the hardened inline update on a real stack: panel-triggered apply, agent stages, executor swaps, and DjangoLux reports the new version.
  - [ ] After publishing v1.3.6, run `./start.sh check --fix -y` on project-archive and confirm the missing label is installed with a `.xclude/` backup.
  - [ ] Live verify full startup via the published wrapper/image: `-d`, `-d -mm`, and `-d -nm`; each must run one migrator and return its failure status.
  - [ ] Run `./start.sh self update` from each deployment root once v1.3.12 is tagged.
  - [ ] Live verify on a real deployment: after `./start.sh update`, DLUX's image-update indicator clears within ~30s (agent must see the new local digest through the read-only proxy).
  - [ ] Live verify detach: close the terminal mid-`update` (native + `start.sh`), confirm the deploy finishes and `composer-detached.log` fills; Ctrl+C still exits 130.
- **Priority 2:**
  - [ ] Derive restart safety from DLUX `org.dlux.restart=safe|protected` labels instead of hardcoded names.
  - [ ] Add shared `check` drift checks for raw Docker socket mounts and the `dlux_runtime` rw/ro split.
  - [ ] Add `provenance: mode=max` + `sbom: true` to the release build-push step (Scout attestation policy).
- **Completed Recently:**
  - [x] 2026-11-29 `1.12/image_update_policy` (1.12.0b2): `update_policy` lists + `describe`/`intersect`/`needs_path_lists`, `_policy_path_list_readers` gate, `guidance.ask(aliases=)`.
  - [x] 2026-11-29 `1.12/post_deploy_check` (1.12.0b1): `composer/post_check.py`, flags in `cli._add_post_check_options`, `DockerComposeLauncher.run` runs the check after `_run` released the lock; watcher drops `COMPOSER_POST_CHECK`.
  - [x] 2026-11-26 `1.11/live_proof_fixes_2`: an `up` no longer recreates the pair on an older Composer that wrapper 7's pre-pin pull of the channel tag left behind (`hold_older_resident_tag`); no wrapper change.
  - [x] 2026-11-29 `1.11/stack_file_writes` (1.11.2b1): `safe_files.rewrite_stack_file` / `replace_stack_file` / `archive_stack_file` / `owner_for`, `composer.stack_owner` heal; replaces 1.11.1's `stack_owned` patch.
  - [x] v1.3.14b1 channels: `versions.py` (real PEP 440 via `packaging`, now a declared image dep) replaces three hand-rolled regexes that each broke on prereleases — the candidate sort tied `b2`/`b10`, `version_sort_key` tied a beta with its own final (breaking rollback and prune), and `_version_at_least` let `1.3.14b1` satisfy `>=1.3.14`. Plus `dlux_channel.py` (read-only policy + request), `channel_config.py` + wrappers at marker 3, `dlux channel`, `check --beta|--stable` as one operation over wrapper *and* resident pair, and `release_tag.py` tag classification with the `:beta`-never-moves-backwards rule (2026-09-08).
  - [x] v1.3.10: inline updates work end to end — agent stages the verified wheel and the executor swaps it offline over `dlux_package_apply` (`dlux_package_stage.py`), `verify_release` accepts schema-2 manifests, `dlux update` from the project root re-runs itself with the runtime volume attached (`dlux_runtime_access.py`), and the image ships `pypi-attestations`. +47 tests.
  - [x] 2026-11-26 `1.11/b2_fixes` (local, for 1.11.0b2; no version bump): F1 `update self --pin` routing, F2/O6 no pin before 1.11.0b1 + recovery, fresh non-root volumes created before the grant, O4 switch recreates the pair, O3 plain-text panel reads, O1/O5 docs. No wrapper change.
### One-line info about last verified Tests:
- 2026-12-18: `1.12/release_1_12_6b1`: suite 2,211 OK (18 skipped) beside DjangoLux main `e6d90821` (run it in the foreground: the Ctrl+C test fails in a background job); `scaffold_alignment.py` `aligned`; `release_tag v1.12.6b1` beta/prerelease, moves `:beta` only.
- 2026-12-18: `1.12/dlux_check_temp_folder`: suite 2,210 OK (18 skipped) beside DjangoLux main; 28 new tests. Live on a throwaway pair of 1.12.5 containers: 1.12.5 leaves a folder per check, the branch code none; the repair recreated the pair and cleared them. testbed-dlux (stack pinned to 1.12.5, deployer on the branch code): `check` warned for 3 leftovers, `./start.sh check --fix -y` exit 0 recreated only the pair and cleared them (the unrelated app-permissions repair was left out). Not run: the resident pair on the branch code in a full stack, an Operations card apply, a release image build.
- 2026-12-15: `v1.12.5b1` beta channel on testbed-dlux (DjangoLux 1.18.2): PASS. `agent update` after `update self` moved the pair 1.12.4 -> 1.12.5b1, a second run changed nothing; card update and card repair of a lone older agent by real clicks; `check` 4 known warnings (`testbeds/dlux/.xclude/1.12.5b1-beta-channel-2026-12-15/report.md`).
- 2026-12-15: `1.12.5` stable candidate: suite 2,182 OK (18 skipped) beside DjangoLux main `296af6d3`; `scaffold_alignment.py` `aligned`; `release_tag v1.12.5` stable/latest (advances `:beta`). The same suite passed on 1.12.5b1.
- 2026-12-15: `1.12/agent_update_running_pair`: suite 2,182 OK (18 skipped) beside DjangoLux main, `scaffold_alignment.py` `aligned`; 7 new tests in `test_image_pin.py` (4 failed before the fix). Live on testbed-dlux (branch code mounted in the published 1.12.4 image): pair on 1.12.3 after `update self`; published `agent update` left it there, the branch's recreated it on 1.12.4, a second run changed nothing.
- 2026-12-09: `1.12/release_1_12_2` stable: suite 2,147 OK (18 skips) beside DjangoLux `1.17/release_1_17_4`, `scaffold_alignment.py` `aligned`, `release_tag` classifies `v1.12.2` stable/latest.
- 2026-12-10: `1.12.4` stable (release run green: classify, build-push, sign, github-release, aliases). Candidate: suite 2,175 OK (18 skipped) with DjangoLux `1.18/release_1_18_0` beside it; `release_tag v1.12.4` stable/latest (advances `:beta`); `scaffold_alignment.py` `aligned`. 1.12.4b1 beta channel on testbed-dlux with DjangoLux 1.18.0b1: PASS.
- Host Python cannot run the suite (no cryptography/packaging/yaml): use a venv with CI's set (`PyYAML==6.0.3 "packaging>=23.2" "cryptography>=42"`), or run it in the built image with `pip install PyYAML==6.0.3` and `~/Desktop/depy` mounted at `/depy`, so the sibling `pkg-django-lux` comparisons run.
### One-line info about last time edited Docs:
- 2026-12-18: `1.12/dlux_check_temp_folder`: `updates.md` (Interval, `--dry-run`, policy floor), `check.md` (`agent-temp-files`, `update-policy`), new `advisories/agent-temp-files.md`; CHANGELOG `## Unreleased`.
- 2026-12-15: `1.12/agent_update_running_pair`: `updates.md` ("Only when there is something to update"), `commands.md` (`agent update`), `RELEASING.md` (exceptions table); CHANGELOG `## Unreleased`.
- 2026-11-29: `1.12/image_update_policy`: `updates.md` (five-value table, "Image-only policies and older readers"), `check.md` (question row, `update-policy`), `agent-protocol-v1.md` (`agent-update`); CHANGELOG `## v1.12.0b2`; manifest 1.12.0b2.
- 2026-12-09: `1.12/social_signin_relay`: `relay.md` (POST/form params, `auth.placement: form`, `response.field_max`, built-in Google/Apple sign-in operations); CHANGELOG `## Unreleased`.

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
