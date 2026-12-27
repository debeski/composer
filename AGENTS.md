# Composer — project rules

Composer (`debeski/composer`) deploys and maintains DjangoLux stacks: the deployer
wrapper, the resident `composer-agent`/`composer-executor` pair, inline DjangoLux
updates, `check`/`check --fix`, the egress relay and deployment operations. It is
the home for anything a stack needs that is not DjangoLux itself (the maintenance
page moves here in DjangoLux 1.13.0).

@../AGENTS.private.md

That import is a local file outside the repository, so a fresh clone, a cloud session or
Codex cannot read it. It holds what must not be public: the names of projects, customers and
servers, and what waits for the owner. The rules below are therefore self-contained; keep them that way.

Project state, tasks and known bugs: see `tracker.md`.

## This repository is public

This file and `tracker.md` included. Internal working rules belong here. Private and personal
things belong in `../AGENTS.private.md`, beside the checkouts and outside Git: names of projects
that are not public, of customers, colleagues and servers, logins, paths of a computer, who
runs what. None of them goes into a file, commit message, pull request or release text; write
"a project". `tests/test_private_names.py` checks every tracked file where the list of names is present.

## Branches

- **One feature per branch, from current `main`.** Never develop on `main` or reuse
  another active feature's branch. Merge only after implementation, docs and tests
  pass.
- **Branch names are `<release line>/<work>`** in snake_case, using this repo's
  own release line: `1.7/maintenance_page`, `1.7/operations`. Its checkout
  directory is the last path segment (`../maintenance_page`), beside
  the other checkouts.
- **Retire merged branches without asking.** Once a branch is merged into `main`
  and safe to discard, move its ignored leftovers (`.xclude/`, venv links, scratch
  output) into `main/.xclude/retired-worktrees/<date>/<checkout>/`,
  `git worktree remove` the checkout, and delete the branch locally and on GitHub.
  Stop and ask only when something blocks it (unmerged commits, a conflict,
  uncommitted work). This overrides any personal rule asking for approval before
  each worktree removal.

## Keep in step with DjangoLux

Composer mirrors DjangoLux contracts and must follow them in the same release
cycle, never a release later:

- the stack contract and stamps (`composer/stack_schema.py` mirrors
  `dlux.contracts.stack`); the release manifest `requires` keys (unknown keys fail
  closed, so a new DjangoLux key needs Composer support first);
- the updater/ops request protocol (`state/` files, `docs/agent-protocol-v1.md`,
  DjangoLux `dlux.updater.ops.OPERATIONS`);
- relay operations shared with `dlux.relay` (`relay_weather_ops.json`,
  `relay_projection_cases.json`);
- the maintenance page (until 1.13.0 moves it here for good).
- the generated stack (owner, 2026-11-25: "imperative"): DjangoLux's scaffold and Composer's `check` / `--fix` describe the same stack. A change to its shape (services, stamps, proxy, wrappers, labels, resident block) lands in the scaffold and in Composer's checks and repairs in the same paired release. `scripts/scaffold_alignment.py` must report "aligned" against the paired DjangoLux checkout. `tests/test_scaffold_alignment.py` runs it whenever a sibling checkout is present.

When a DjangoLux change needs Composer, cut the paired Composer beta alongside it,
accept both together on `testbed-dlux`, and record the pairing
(versions and floors such as `services.composer`) in both trackers.

## Releases

- Every stable release is a beta first (`vX.Y.ZbN`, image `:beta`). Never tag or
  publish without the owner's OK.
- A cross-repo floor names the other release's first prerelease (`>=1.7.0b1`), or
  the two betas cannot be tested against each other.

## The code

- `docs/code-map.md` says which file to open and what the rules are. `tests/test_import_graph.py` holds the ones a
  machine can check.
- One job per module, about 300 lines, a plain name. A module that outgrows that becomes a package of the same name:
  `__init__.py` re-exports, and code outside imports from the package only.
- A new finding of `check` goes into both lists of `composer/checkup/diagnosis.py`. A new repair is an `_explain_` and
  an `_apply_` method side by side, listed in `composer/checkup/apply_fixes.py`, and a key in `fix_plan`.

## Checks

- `python -m unittest discover -s tests -v`
- `./scripts/smoke-test.sh <image>` for image changes (CI runs it on every build).
