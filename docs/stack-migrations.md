# Stack migrations

A DjangoLux stack is generated once and then lives on a deployment host for years.
Composer brings an older stack forward: `composer check` reports what is behind and
`composer check --fix` migrates it, guarded the same way every time (see
[how `--fix` is guarded](check.md#how---fix-is-guarded)). This page covers the
stack schema steps, the resident topology migrations, and the retired wiring
`check --fix` normalizes.

## Stamps

DjangoLux stamps each generated stack file with the stack contract schema it was
written for: `DLUX_STACK_SCHEMA: "N"` in compose.yml's `x-environment`,
`LABEL org.dlux.stack-schema="N"` in the Dockerfile, and a `dlux stack schema N`
header in `compose.dev.yml`, `entrypoint.sh`, `gunicorn.py`, the secrets file in use
and `.proxy/*`. The `stack-schema` finding of `composer check` reads them
(`composer/stack_schema.py` uses the same rule as DjangoLux's
`dlux.contracts.stack.read_stamp`):

| Files | Finding |
| --- | --- |
A file may carry more than one stamp: Decrees' and CRM gov's `compose.yml` have a
`# dlux stack schema N` header above the `DLUX_STACK_SCHEMA` value. Composer reads
every stamp:

| Files | Finding |
| --- | --- |
| none stamped | `ok`: the stack predates stamping |
| compose.yml carries `DLUX_STACK_SCHEMA`, every stamp agrees | `ok`, with the count of unstamped files |
| files disagree with each other, a file other than compose.yml disagrees with itself, other files stamped but compose.yml is not, or compose.yml stamped in a comment only | `warn`, naming the files |
| compose.yml's own stamps disagree | `fail`: DjangoLux reads `DLUX_STACK_SCHEMA`, so it runs the stack as that schema |

Composer compares the files with each other. Whether compose.yml's schema is the
one the running DjangoLux expects is the app's `stack.schema` doctor check, which
`check --deep` relays. `start.sh`/`start.ps1` are not stamped; they carry
Composer's own [wrapper marker](deploying.md#wrappers).

Each schema migration of `check --fix` restamps every file stamped with the schema
it leaves, every stamp in it (a header comment and the value alike), including the
secrets file `check` reads (the first of `.env`,
`secrets/.env`, `.secrets/.env`). In the secrets file only the stamp changes, byte
for byte: it is replaced by a new `0600` file renamed over it, keeping its owner and
line endings ([how Composer writes a stack's files](stack-files.md)); it is not
copied to the `.xclude/composer-check/` backup; and the repair preview lists it
without showing any of its lines. An unstamped secrets file is left as it is. Every
other rewritten file keeps its line endings.

### Repairing stamps that disagree

Composer 1.10 and earlier restamped only the first stamp in a file, so after 3 → 4
→ 5 Decrees' `compose.yml` read `# dlux stack schema 5` above `DLUX_STACK_SCHEMA:
"3"`. `check --fix` repairs any file whose own stamps disagree, after every other
repair: it reads the schema the stack's layout follows from the files themselves (no
`tools/` runtime modules: 2; the published maintenance page: 3; private stored files:
4; a `worker` service: 5; downloads sent by the proxy: 6) and restamps every stamp in that file to it. The Compose
configuration is validated first and the originals archived under
`.xclude/composer-check/<UTC>/stack-schema/` (the secrets file is restamped by rename
and not copied). It leaves a file alone when the layout cannot be read (the proxy has
its own `/media/` rules) or a stamp is newer than any schema this Composer knows (a
newer Composer wrote it: update Composer first, and never lower the stamp by hand).
A `compose.dev.yml` that is only behind the other files is restamped too, unless it
still overrides `celery` and not `worker` ([`stack-schema`](check.md#stack-schema)).

The stack schema an inline update compares with its release's floor is compose.yml's
lowest stamp, so a half-restamped stack is never taken for further along than it is.

## Schema steps

| Step | What changes | Details |
| --- | --- | --- |
| 2 → 3 | the maintenance page moves from a bind-mounted `.proxy/maintenance.html` to the page Composer publishes | [maintenance page](maintenance-page.md#migrating-a-stack-from-before-schema-3) |
| 3 → 4 | the proxy stops serving private `/media/` files without DjangoLux's check | [stored files](proxy.md#stored-files) |
| 4 → 5 | DjangoLux's tasks move from `celery` to a `worker` service | below |
| 5 → 6 | the proxy sends the stored files DjangoLux approves, instead of the app | [downloads](proxy.md#downloads-sent-by-the-proxy) |

### Schema 4 to 5: `worker`

DjangoLux 1.16 runs its own tasks with `python manage.py dlux_worker` in a `worker`
service, which takes over everything `celery` did for DjangoLux. Without `worker` its
tasks are queued and never run, so scheduled backups and jobs stop.

The `task-worker` finding is a FAIL when the running DjangoLux is 1.16 or later and
the stack has no `worker`.

`composer check --fix` adds the service once the stack's DjangoLux has
`dlux_worker`, as any one of these says:

- the image the Compose files name (`WEB_IMAGE`), when Docker already has it (pulled
  or built, not yet deployed): its baked-version label, else `python -m dlux
  --version` in a throwaway container without network. Nothing is pulled;
- the running release (the active inline release, or the image's);
- with `-d`, the `django-lux` version `requirements.txt`/`pyproject.toml` pins, since
  a development stack builds from the source.

On an older DjangoLux it changes nothing, because `worker` could not start. The fix:

- copies `celery` to `worker` with its mounts, environment anchors, networks and
  dependencies, and gives it the command `python -m dlux.updater.supervisor --
  python manage.py dlux_worker`, the healthcheck `python manage.py dlux_worker
  --check` and `stop_grace_period: 30s`;
- moves the init containers (`dlux_reconcile`, then `migrator`) and
  `DLUX_BOOT_GATE: "apply"` from `celery` to `worker`, which mounts `dlux_runtime`
  and `static` read-write;
- keeps `celery` for the project's own tasks: no `pre_start`, so its boot gate waits
  like `web`; its command, healthcheck and read-write runtime mount stay (project
  tasks may write relay requests);
- adds `worker` to `COMPOSER_AGENT_RESTART_SERVICES` right after `web`, and with
  `-d` mirrors the `compose.dev.yml` `celery` override for `worker`;
- restamps files stamped 4 to 5, the secrets file among them, also on a stack whose
  `compose.yml` is already stamped 5. A `compose.yml` stamped 5 in a header comment
  only gains the `DLUX_STACK_SCHEMA: "5"` value DjangoLux reads. An unstamped `compose.yml` gets
  `DLUX_STACK_SCHEMA: "5"` only when nothing older is left: no `tools/` runtime
  modules, the maintenance page published by Composer, and stored files private.
  Otherwise it stays unstamped and the result says why; a later `check --fix` stamps
  it once the rest is done.

The merged configuration is validated with `docker compose config` before anything
is written and the originals are archived under `.xclude/composer-check/`. On a
running stack the same `check --fix` then starts `worker` and recreates the services
whose definition changed ([after the repairs](check.md#after-the-repairs)); in
development, `./start.sh -d -b` builds and starts it.
The step runs after the others, so a stack still on the old layout (`dlux-updater`,
`tools.dlux_runtime_supervisor`, the project's maintenance page) reaches schema 5 in
one `check --fix`.

#### `celery` in an image without Celery

`celery` stays for the project's own tasks. A project image without Celery
(DjangoLux has none since 1.16), or without the app celery's command names, cannot run it, and the container
restarts for good. `check` reports the loop (`services` FAIL) and the cause
(`celery` WARN), and `check --fix` removes celery once `worker` exists, in the same
run that adds it: the service block leaves `compose.yml` and
`COMPOSER_AGENT_RESTART_SERVICES`, a `compose.dev.yml` celery override moves to
`worker` when `worker` has none, the result is validated, the
originals are archived under `.xclude/composer-check/<UTC>/celery-removal/`, and the
container is stopped and removed. Volumes are kept, and restoring the archived files
brings celery back.

DjangoLux 1.16 cannot be installed inline onto an older stack, and the step waits
for a project image on 1.16, so the order is:

1. put the image on DjangoLux 1.16 (`./start.sh pull`, or bump the `django-lux` pin
   and rebuild);
2. run `./start.sh check --fix`: it adds `worker` and removes a `celery` the new image
   cannot run, and leaves `worker` for the deploy, since the stack does not run that
   image yet;
3. deploy right after (`./start.sh`), which starts `worker` on the new image. Until
   then a stack whose `celery` was removed runs no tasks.

A development stack runs `./start.sh -d check --fix` after bumping the pin, then
`./start.sh -d -b`.

## Who owns the stack files

| Owner | Where | File repairs |
| --- | --- | --- |
| `server` (default) | servers run by hand, or updated from the Updates card | on the server, by `check --fix` |
| `repository` | any pipeline that writes the project's files on each deploy | in the repository; the server reports them |

On a pipeline deploy, a file repaired on the server lasts until the next deploy, which
writes the repository's files back. So such a deployment ships `.composer-files` with the
one word `repository`, beside `compose.yml` in the folder it deploys (for example
`deploy/`). It does not belong in the project root: in a developer's checkout
`check --fix` then still repairs the files, and the developer commits them.

The word is read in any case. A file that says anything else, or cannot be read, counts as
`repository`, with a warning: until it is corrected, no stack file is changed on the server.

With `repository`:

- `check` gives the same findings. Where the repair is a file, it says to change it in
  the repository. Where a value is missing or wrong (`DLUX_KEY`, `DLUX_FRONT_PROXY`,
  `ADMIN_PASS`, a sign-in value or Apple's key file, `CADDY_HTTPS`), it says to change it in
  the settings the pipeline writes to the server, and never to commit it.
  A step done by hand in a proxy file, such as closing `/media/`, is still named for the
  server, with the same change to make in the repository.
- `check --fix` and the Operations card make every repair of the server itself: file
  owners, the app's access to its data, leftover containers, Redis recovery, the published
  maintenance page. They name the file repairs and change none. The card still shows each
  diff.
- Nothing is asked and nothing is written into the secrets file, because the deploy brings
  that too. A `DLUX_KEY` created here would be gone with the next deploy, and the secrets
  locked with it could no longer be read.
- A start still points the resident block at `.composer-image` before `up`. Ship
  `.composer-image` with the deploy folder: the server's own copy is written over.
- `update self` and `agent update` work, and say that the next deploy brings the
  repository's Composer version back.

## The way out of an old stack

Each schema step of `check --fix` needs a DjangoLux that can run the new layout
(schema 4, private stored files: 1.15.3; schema 5, `worker`: 1.16.0; schema 6, downloads
sent by the proxy: 1.19.0), and an inline
update needs a stack schema at least its release's `requires.stack_schema` (1.16
releases need 5). On an old stack each refusal used to point at the other: the
stored-files fix asked for a newer DjangoLux, and `dlux update` refused the newest
one until `check --fix` had run.

Both now name the way forward, worked out from the release data rather than
hard-coded. Composer reads the PyPI index and the release manifest of a few
candidate wheels (each checked against the index's SHA-256; a binary search, as
release floors only rise) to find the stepping stone: the newest release above the
running one that this stack takes inline, by the manifest's own verdict. For a stack
on schema 3 running DjangoLux 1.15.1, with 1.16.5 the newest release:

1. `./start.sh dlux update --version 1.15.5`, the newest release a schema 3 stack
   takes inline;
2. `./start.sh check --fix`, which makes stored files private (schema 4);
3. put the project image on DjangoLux 1.16.0 or later (`./start.sh pull`, or bump the
   `django-lux` pin and rebuild), run `./start.sh check --fix` (schema 5, `worker`),
   and deploy.

Where the proxy file is one `check --fix` does not rewrite (a
[file in `.nginx/`](proxy.md#a-proxy-file-in-nginx), or its own `/media/` rules), the
refusal of `dlux update` names that file: it is changed by hand before `check --fix` can
go past schema 3.

When `check --fix` can reach the schema on the running DjangoLux, the advice is
`check --fix` first. The `worker` step reads the DjangoLux of the image the stack is
set to run, so the image comes before `check --fix`; the stored-files step changes
what the running stack serves, so when no inline release reaches schema 4 the advice
is to deploy the image first and run `check --fix` after it. When the release index
cannot be read, the message says so and names both routes.

A stepping stone must also run on the project image: a release whose
`requires.baked_image` the image's baked DjangoLux misses is refused by `dlux update`
("needs a project image with DjangoLux … or later"), so it is never named. Composer
reads the baked DjangoLux as the supervisor does (`DLUX_BAKED_VERSION`, else the
image's package). `dlux update` and `dlux check` read it in a fresh `web` container;
the resident agent's check for the Updates card and Operations panel reads the
project image the resident block names (`WEB_IMAGE`) in a throwaway container with no
network, falling back to its baked-version label where Docker refuses to run one, and
in an executor deployment asks `composer-executor` for it (`image_baked_dlux`). When every candidate is held back that way, as on an image baking
DjangoLux 1.11.0 where the 1.15 releases need 1.15.0b1, the advice is the image step
instead: put the project image on the higher of the schema step's DjangoLux and the
lowest such floor, deploy, then `check --fix`. When the baked DjangoLux cannot be
read, the stone is still named, with its image floor and a note that Composer could
not check it. The `stored-files` finding
and its refusal give the same advice.

## A DjangoLux older than 1.16

Such a stack runs DjangoLux's tasks in `celery`, often has no schema stamp, and its Updates
card has no way to a current release. Every release between can be skipped: one jump
from the oldest stack to a current image works, when it is made on the server.

1. Make a backup, and keep a copy of the project folder.
2. `./start.sh self update` brings Composer up to date. (A `start.sh` from before Composer 1.9.1
   knows only these words; `./start.sh update self` is the same in a newer one.)
3. Where the project's new release comes with its own `compose.yml`, `.proxy/`, `start.sh`
   and `start.ps1`, copy them over the old ones.
4. `./start.sh update` pulls the new image, adds `worker` where it is missing, and starts it
   (the database may restart once for that).
   The migrations run once, in `worker`. A `celery` the new image cannot run is left out.
5. `./start.sh check --fix` does the rest: private stored files, the maintenance page, the
   keys and stamps, and the leftover `celery`.
6. `./start.sh check` must end without a failed check. Stored files are private when a
   signed-out browser gets `403` for one.
7. Press "Check for updates" on the Updates card once: DjangoLux 1.16 and 1.17 keep the old
   card's last message until their next check.

Do not start with the image update on the old Updates card. A current Composer refuses it;
an older one deploys the image on a stack that has nothing to finish the update, and the
site stays closed ([`site-closed`](check.md#site-closed)). Steps 2, 4 and 5 bring it back.

Where a pipeline deploys the stack files, make the change in the repository
([who owns the stack files](#who-owns-the-stack-files)).

## Topology migrations

New deployments run the hardened resident pair: `composer-agent` (`agent run`) plus
`composer-executor` (`executor run`), and no Docker proxy (see
[executor hardening](executor-hardening.md)). `composer check` reports any other
topology, and `check --fix` runs whichever migration applies:

| Topology `check` finds | `check --fix` |
| --- | --- |
| legacy `composer-updater` | replaces it with the hardened pair and removes the proxy's container |
| agent-only (`composer-agent` with a write-enabled proxy) | hardens it: adds `composer-executor`, removes the proxy and its container |
| hardened pair with a leftover `docker-socket-proxy` | removes the proxy, its container, the agent's `DOCKER_HOST` and its `depends_on` entry ([no Docker proxy](executor-hardening.md#no-docker-proxy)) |
| no Composer service at all | installs `composer-executor` and `composer-agent`, and starts them when the stack is running |
| `composer-agent` and `composer-updater` together | fails closed |

Each migration stops and removes the containers of the services it drops before it
writes, and the same run recreates the pair ([after the repairs](check.md#after-the-repairs)).
Legacy `composer-updater` stacks still deploy until then.

### By hand: `agent enable` and `executor enable`

Composer itself migrates an existing generated stack. Its wrapper may predate
`update self` (wrapper 5), so refresh the deployer with `self update`, which every
wrapper still accepts:

```bash
./start.sh self update
./start.sh agent enable           # dry run: prints the exact Compose diff
./start.sh agent enable --apply
```

`agent enable` writes the hardened pair directly, from a legacy `composer-updater`
block or from an agent-only block. `executor enable` (`--apply` to write) hardens an
agent-only stack the same way; on a stack that is already hardened both only
normalize the resident block, a leftover proxy included, and change nothing on a
current one. A locally installed binary may instead run `composer agent enable
--project-dir /path/to/project` (or `executor enable --project-dir …`). Composer
owns the only Compose transformer; DjangoLux's `agent enable` command only forwards
to it.

Both commands use the same guardrails:

- the default is a dry run that prints the exact Compose diff;
- apply accepts only a recognized DLUX-generated block, stops with exit code 2 when it
  may not write the file, validates the candidate with
  `docker compose config` before writing, stops and removes the containers of the
  services it drops (`composer-updater`, `docker-socket-proxy`) while the file still
  names them, preserves the original under
  `.xclude/dlux-agent-bootstrap/<timestamp>/`, and rewrites the file in place,
  keeping its owner and mode; re-runs are idempotent. It recreates nothing itself
  and prints `./start.sh` as the step that does;
- the replacement keeps the deployment's own topology: the networks attached to the
  outgoing `docker-socket-proxy` (carried to `composer-executor`) and
  `composer-updater` services, that block's
  `COMPOSER_VERSION_LABEL`, and its `WEB_IMAGE` reference are carried forward
  verbatim, so projects generated before the DjangoLux 1.5 scaffold (`egress` /
  `docker_proxy`) migrate without renaming networks or losing the baked-version
  gate. A network the project never declares is reported by name before any write;
- only the Compose file is read and rewritten, so this runs in a deployment
  directory that holds nothing but `compose.yml`, `.proxy/`, and `.secrets/`. When a
  `requirements.txt`/`pyproject.toml` is present it must declare DjangoLux 1.5.0+ or
  apply refuses without `--allow-unverified-dlux`; with no manifest to read the
  check is reported as an advisory warning instead.

## Retired wiring `check --fix` normalizes

Besides the schema steps and topologies, `check --fix`:

- normalizes generated resident commands to `agent run`/`executor run`;
- rewrites retired local DLUX tools commands (`tools.dlux_runtime_supervisor`,
  `tools.smtp_relay`) to package-owned modules and removes generated local `tools/`
  bind mounts. Runtime-command rewrites are gated on the project image shipping the
  needed DLUX module (`1.6.2+` for `dlux.updater.supervisor`, `1.7.0+` for
  `dlux.smtp_relay`);
- adds missing `org.dlux.restart` labels;
- strips updater-era `web.post_start` hooks when `dlux-updater` is retired into
  init containers (`pre_start` on `worker`, or on `celery` before stack schema 5);
- installs or normalizes the `org.dlux.post-start` migrator label only for stacks
  that still need that compatibility path (see
  [post-start tasks](deploying.md#post-start-tasks));
- with `-d`, validates and normalizes `compose.dev.yml` against the merged base/dev
  config: it removes dev `dlux-updater` overrides, keeps the runtime mount of
  `worker` and `celery` writable, and disables inline updates in dev containers.
- switches Redis from an append-only file to RDB snapshots (`--appendonly no
  --save 60 1`, its other flags kept), which DjangoLux scaffolds: a hard stop can
  leave a half-written append-only file Redis refuses to start from, while a snapshot
  is renamed into place only when complete
  ([`redis-persistence`](check.md#redis-persistence)). A Redis already restarting on
  a damaged file has the files moved aside on its own volume first
  ([`redis-aof-corrupt`](check.md#redis-aof-corrupt)).

Proxy, permission, relay and registry repairs are listed per finding in the
[`check` reference](check.md).
