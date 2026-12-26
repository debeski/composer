# `composer check`

`composer check` is the doctor for the *outside* of a DLUX stack: Docker, the
Compose files, secrets, the resident pair, the proxy and the stack's generated
wiring. `composer check --fix` repairs what it can, guarded and archived. It is the
single evolving check that replaces per-change `enable-*` one-offs: Composer owns the
outside and hands the rest to the container(s) (`--deep`).

```
composer check [--fix] [-y] [--no-recreate] [--deep] [--deep-service S]
               [--deep-command CMD] [--json] [--beta|--stable] [-f FILE] [-d]
```

| Flag | Effect |
| --- | --- |
| `--fix` | plan the repairs, list their consequences, ask, apply them, then bring the running stack to the changed files (see [below](#how---fix-is-guarded)) |
| `-y`, `--yes` | answer the confirmation in advance ([confirmation guard](commands.md#confirmation-guard)) |
| `--no-recreate` | with `--fix`, change the files only: running services keep their definition until `./start.sh` recreates them; only the stored-files repair still restarts the proxy ([after the repairs](#after-the-repairs)) |
| `--deep` | also relay the app-level doctor ([`deep`](#deep)), and walk every entry for [`app-permissions`](#app-permissions) |
| `--deep-service`, `--deep-command` | where and what `--deep` runs (default `web`, `python manage.py dlux_doctor`) |
| `--files [FOLDER]`, `--dlux VERSION` | judge the files in FOLDER by their text alone ([below](#judging-files-alone)) |
| `--json` | print `{"results": [...], "fixes": [...]}` |
| `--beta`, `--stable` | switch Composer's own channel before checking ([channels](updates.md#channels)) |
| `-f FILE`, `-d` | select the Compose files, as for every command |

Each finding's advice names the commands as the wrapper runs them (`./start.sh check --fix`,
`./start.sh agent update`); on Windows run them with `.\start.ps1`, and natively with
`python -m composer`.

## Judging files alone

```bash
python -m composer check --files deploy
```

`--files` reads the stack files in a folder (default: the current one) and nothing else: no
Docker, no secrets file, no running stack. It is for a pipeline that ships those files, as
a job on the merge request. The job needs Composer's image or its source; nothing else is
fetched.

| Finding | FAIL | WARN |
| --- | --- | --- |
| `stack-schema` | the files follow an older schema than the project's DjangoLux needs | schema 6 is available, the stamps disagree, or the layout cannot be told |
| `proxy-config` | a proxy file the Compose file mounts is not in the folder (`.proxy/sites/` may be missing) | |
| `stored-files` | `/media/` is served to everyone | a protective header is missing, also on a route of the project's own |
| `composer-image` | `.composer-image` is not a pinned release, or older than the project's DjangoLux works with | the [repository owns the files](stack-migrations.md#who-owns-the-stack-files) and ships none |
| `compose-config` | the Compose file has a fault visible in its text (a tab in the indentation, a key given twice) | a brace that is not closed on its line cannot be judged |
| `file-encoding` | the Compose file has a letter that is not UTF-8 | a proxy file has one |
| `wrapper:*`, `line-endings`, `stack-files` | | as in `check` |

The project's DjangoLux is read from `requirements.txt` or `pyproject.toml` in the folder
or the one above it; `--dlux 1.19.0` names it otherwise. Without one, the schema is named
and not compared. `--fix`, `--deep` and the channel flags are refused with it, exit `2`.

## Output and exit code

Each result has a level (`ok`, `warn`, `fail`), a name and a message, plus a fix
hint that prints only when the level is not OK. `--json` emits the same entries as
`{"level", "name", "message"}`, with `"fix"` only when a hint is set. The summary
counts `results` and says how many repairs failed; the repairs of `--fix` are listed
separately under `fixes`.

`check` exits `1` when any result or applied fix is a `fail`, and `0` otherwise: a
WARN never makes it fail.

`./start.sh --post-check` and `./start.sh update --post-check` run this check once
the deploy is healthy, and `--post-check-fix` runs `check --fix -y`; the deploy then
exits `3` when the check exits non-zero. Off unless asked for (the flags, or
`COMPOSER_POST_CHECK=report|fix` in the secrets file): see
[post-deploy check](deploying.md#post-deploy-check).

Without `--fix`, `--beta` or `--stable`, `check` changes nothing, in the project or in
Docker: it creates no volume, bind folder or network. The findings that need an
image's DjangoLux version run `python -m dlux --version` in a throwaway container that
mounts nothing and has no network ([`image-floor`](#image-floor) may also read the
runtime volume, read-only), and [`proxy-config`](#proxy-config) validates the
proxy file in the proxy's own image the same way (`--pull never`, no network, the
proxy's existing bind mounts). So a stack that has never started gets nothing from a
check, and an image that would have to be built is not built (the version then reads
as unknown). The [`app-permissions`](#app-permissions) scan mounts only volumes that
already exist, read-only.

The Operations card runs the same checks in `composer-executor`, and previews the
repairs `check --fix` would apply ([Operations requests](agent-protocol-v1.md#operations-requests-from-djangolux)).

## How `--fix` is guarded

0. **One at a time.** `--fix`, and a switch with `--beta` or `--stable`, holds the
   project's operation lock, `.xclude/composer-check/check-fix.lock` (`flock`), for the
   whole run; deploys and Operations applies hold the same lock ([one operation at a
   time](deploying.md#one-operation-at-a-time)). One started while another operation
   runs on the same project is refused at once with a FAIL (`check-fix`, or
   `composer-channel-switch` without `--fix`), naming the holder (its command, container, pid, host and start time), and changes
   nothing. A run keeps going when its terminal is closed or its `./start.sh` is
   killed (the Composer container finishes it), so wait for it (`docker ps` lists
   it). The system frees the lock when the holder ends, however it ends. The holder
   records itself in the file and empties it on exit, so a run that was killed
   (SIGKILL, a host crash) is reported by the next one as a `check-fix` WARN: one of
   its fixes may have stopped halfway, and this run checked everything again. The
   temporary copies such a run left beside the stack files, one of which can hold the
   secrets, are removed (`fix:leftover-files`); without that record, only copies older
   than ten minutes are. Where
   `flock` is unsupported, that record decides: a holder on this host whose process
   is gone, or one older than two hours, is stale.
1. **Plan and ask.** At a terminal, `--fix` first asks the operator-choice questions
   ([questions](#questions-at-a-terminal)). It then plans every repair, prints what
   each will change, which services it will stop and remove, which it expects to
   recreate and their restart window, and asks once before applying (`-y` answers in
   advance; a non-terminal without `-y` is refused). A repair to the shared
   `x-environment` block expects every service that merges it, read from the
   resolved model the same way the recreate compares it (a scratch copy of the block
   gains one line), so a `db` that merges it is listed too. Declining reports `fix`
   WARN "Changes declined."
2. **Validate first.** Every repair validates its result with `docker compose config`
   before writing. A repair of a Compose file also compares the resolved configuration
   before and after: when anything differs beyond what it means to change (another
   variable, an image, a port, build arguments), it writes nothing and says what it would
   have altered. A repair that passes a variable to a service edits an `environment:` written one entry per
   line, as a mapping or a list; any other form is left to you. A changed proxy file mounted by Caddy or Nginx is validated as
   well, with `caddy validate` or `nginx -t` in a throwaway `docker run --rm --network
   none` of the proxy's image: the service's existing bind mounts, its environment
   passed by name, every service name resolving to `127.0.0.1`, and the candidate in
   place of the file. It creates no network or volume. When Docker itself cannot run
   that container (exit 125 to 127), the repair says so instead of blaming the file.
3. **Archive, then write as found.** Every changed deployment or proxy file is
   archived under `.xclude/composer-check/` first (the secrets file excepted: only
   its stamp changes, see [stamps](stack-migrations.md#stamps)). A rewritten file
   is rewritten in place, so it keeps its owner, mode, ACLs, hard links and line
   endings (a CRLF `compose.yml` stays CRLF, a CR-only file stays CR); only the
   wrappers and the secrets file are replaced by rename ([how Composer writes a
   stack's files](stack-files.md)). While a stack file mixes endings ([`line-endings`](#line-endings)), no repair
   that writes a stack file runs. A file Composer cannot write stops the repair before
   anything is validated, archived or written, with a message naming the file and the
   `chmod`/`chown` that fixes it; the repairs that rewrite a Compose or proxy file
   (the resident block, `executor enable`, `agent enable`, the Composer
   install, init containers, the dev compose, updater runtime, post-start and restart
   labels, obsolete services, pgAdmin routes, the maintenance page) are held together
   with one `fix:read-only-files` FAIL that names them.
4. **Apply in a fixed order:** file owners ([`stack-file-owner`](#stack-file-owner)),
   wrappers, maintenance page, stored files, front proxy,
   update policy, `ADMIN_PASS` default, relay settings, Redis recovery, Redis snapshots, obsolete services
   and routes, init containers, dev compose,
   Composer install, `agent enable`, `executor enable`, resident block, updater
   runtime, post-start label, restart labels, app permissions, task worker,
   `celery` removal, stamp repair. A failed obsolete-services cleanup stops there.
   When the filesystem stops a repair (a full disk, a folder Composer cannot write),
   the run ends with a `check-fix` FAIL naming the path. The file it was writing is as it
   was, no service is recreated, and the report, `--json` included, is still printed. A
   `fix:recreate` WARN names the running services that finished repairs had already
   changed, and [`pending-recreate`](#pending-recreate) keeps saying so until they are
   recreated (its record takes its place on the disk before the first repair writes).
5. **Finish what changed.** The stack is brought to the files the repairs wrote, in the
   same run ([after the repairs](#after-the-repairs)).
6. **Re-check.** After a repair the services are discovered again. `app-permissions`
   (deep) and `redis-persistence` are always checked again. After a run that applied
   repairs, every check a repair can change is checked again, whatever it reported
   before: `resident-commands`, `docker-proxy`, `stored-files`, `send-files`, `stack-schema`,
   `task-worker`, `image-floor`, `proxy-config`, `services`, `redis-aof-corrupt`,
   `front-proxy`, `update-policy`, `dlux-key`, `signin-env`, `https`, `admin-pass`, `admin-pass-default`, `scaffold-drift`,
   `stack-file-owner`, `relay-env`, `removed-services`,
   `orphan-containers`, `agent-temp-files`, `composer-channel`, `versions`, `proxy-routes`,
   `topology`, `compose-config`, `celery`, `maintenance-page`, `dlux-updater-executor`, the `wrapper:` findings and
   `pending-recreate`. A run that applied nothing checks again only the first ten of
   those that failed. The new results replace the old, and a
   finding whose service the run removed (`docker-socket-proxy`, `celery`), or an
   `admin-pass-default` or deploy-folder `scaffold-drift` the run repaired, leaves the report, as from a fresh `check`,
   so the report and the summary say what stands now.

The obsolete-services cleanup stops and removes only the detected obsolete
containers with a targeted `docker compose rm -sf`, applies the service and route
cleanup, rediscovers services, and verifies every pre-existing named Docker volume
remains. A running Caddy or direct-config Nginx service is reloaded; template-backed
Nginx is restarted and checked so its live rendered configuration is regenerated.
The fix never uses a broad orphan-cleaning redeploy and never removes volumes.

From the Operations card, an apply carries the digest of the files its preview read
and is refused if they have changed since, so the repair that lands is the one the
operator confirmed.

### After the repairs

Before its first write, a confirmed `--fix` reads the resolved Compose model
(`docker compose config`, with the deployment's secrets, as a deploy reads it) and
the stack's containers. After the repairs it reads the model again, from the files as
the repairs left them, and compares the two one service at a time, key order aside:

- **Dropped services are stopped and removed.** A repair that drops a service
  (`dlux-updater` retired into init containers, `composer-updater` and
  `docker-socket-proxy` replaced by the hardened pair, `celery`, the obsolete
  `db-backup`/`pgadmin`) runs `docker compose rm -s -f` for it while the file still
  defines it, and writes nothing if that fails. Whatever a repair drops and leaves
  running is then found by Compose's project and service labels and stopped and
  removed. Volumes are kept.
- **Changed services are recreated.** Every service whose definition changed and that
  was running (or restarting), and every service the repairs added to a running stack,
  is recreated with `docker compose up -d --no-deps --force-recreate`, so its
  start-up steps run, with the deployment's secrets loaded and refused when they
  cannot be read. The repairs themselves only write files, so each service is
  recreated once, on the files as the last repair left them. A proxy whose own file
  changed while its definition stands is restarted (`docker compose restart
  --no-deps`): it reads the file, on the container and image it has. The stored-files
  repair restarts it at once, before the repairs after it. Before any such restart the
  file is tried in the proxy's own image with the mounts and variables its container
  has: one that would not start again (an edit of the Compose files that nobody deployed
  yet) is recreated at the end instead. Then the health check runs
  for those services alone, with the per-container settle window
  ([health check](deploying.md#health-check)). A stopped service stays stopped and
  takes its new definition when it next starts; in development (`-d`) a service the
  repairs add is left for `./start.sh -d -b`, which builds it first.
- **Never another image on the side.** A service whose image reference is unchanged
  but now names another image than its container runs (pulled or built, not
  deployed) is not recreated: `./start.sh` deploys it on purpose. A service the
  repairs add is compared through a running service on the same reference: `worker`
  added for a pulled image the stack does not run yet is left for that deploy.
- **The resident pair goes last.** From a terminal, `composer-executor` and then
  `composer-agent` are recreated after the application services are healthy. An
  Operations panel apply runs inside the pair, so it never recreates it: the apply
  reports `./start.sh` as the remaining step, and the
  [`pending-recreate`](#pending-recreate) finding shows it on the card until the pair
  runs the new definition.
- **`--no-recreate`** keeps the files-only behaviour for an operator who schedules
  the restart: nothing is recreated, dropped services are still removed (nothing else
  would remove them), and `pending-recreate` names what `./start.sh` will recreate, or
  the proxy that only needs `./start.sh restart caddy`. The one exception is the
  stored-files repair: it closes a security gap, so the proxy is restarted all the
  same. One that would not start again on the new file is left running; a
  `fix:stored-files` FAIL, and `stored-files` in every later `check`, say that the gap is
  open until `./start.sh`. `-y` still recreates.

Each step reports itself as a fix: `fix:remove-services`, `fix:recreate` and
`fix:recreate-resident`. A recreate that fails or does not stay healthy is a FAIL
naming `./start.sh logs <service>`; the files stay changed (their originals are
archived) and the resident pair is left as it is. Every remaining step is a
`./start.sh` command.

### Questions at a terminal

Some findings are the operator's choice rather than a defect. With a terminal on
stdin and without `-y`, `COMPOSER_ASSUME_YES` or `--json`, `check --fix` asks them as
short questions before it plans, each with the recommended answer as the default
(Enter) and `s` to skip; `yes` and `no` answer `y` and `n`. A question nobody answers
within 600 s (`COMPOSER_QUESTION_TIMEOUT_SECONDS`) counts as skipped, and an
unanswered confirmation as not confirmed, so a run whose terminal went away ends and
frees the lock. A script, the resident pair and an Operations panel apply
are never asked: they keep the WARN and its advice, as without the questions.

| Question | Asked when | Answer |
| --- | --- | --- |
| How do users reach this server? | [`front-proxy`](#front-proxy) is a WARN because `DLUX_FRONT_PROXY` is unset, and the stack is generated (or `--fix` makes it so) | `1` a front proxy: its addresses or CIDR ranges, space-separated, checked as Caddy would; `2` directly: empty (Caddy trusts no proxy); `3` (default) keep trusting every private network: `private_ranges` |
| Which updates may the app request? | the secrets file does not set `DLUX_UPDATE_POLICY`, or sets an unknown value | `all`, `inline` or `none`, and `image,composer` and `image` when the running DjangoLux (1.19.0+) and the resident pair (Composer 1.12.0b2+) read them ([older readers](updates.md#image-only-policies-and-older-readers)); a number or the value's name (a list in any order, case or spacing); the default is the policy in force (`all` when unset) |
| A password for the first admin account? | [`admin-pass`](#admin-pass) is a WARN (`ADMIN_PASS` empty or `admin`) | the password, typed twice and not shown, at least 8 characters; Enter skips. It is written to the secrets file through a new `0600` file renamed over it, and never shown in the plan, the fixes or the summary |
| This stack has no `DLUX_KEY` yet. Create one? | [`dlux-key`](#dlux-key) is a WARN because the key is missing, on DjangoLux 1.19.0 or later | `1` (default) creates a random key, writes it to the secrets file and shows it once; `2` takes a key you have (this stack's own, or that of the server whose backup you will restore), typed and not shown; `s` skips. Never asked when the stored secrets are already locked with a key that is gone |
| Switch Redis to snapshots? | [`redis-persistence`](#redis-persistence) is a WARN about the append-only file and Redis is not crash-looping on a damaged file | `y` (default) rewrites its command; `n` keeps the append-only file |

An answer that sets a value adds it to the plan: the confirmation lists the line, and
after it the line is written to the secrets file, before any other repair but the
file owners, so the front-proxy repair validates Caddy with it. Only that line changes
(it is added at the end when missing): the file is replaced by a new `0600` copy
renamed over it, with its owner, line endings and the users its access list names, and it is not copied to the archive
(`fix:secrets`). The services that read the value are then
recreated with it ([after the repairs](#after-the-repairs)). A value with a quote,
`#`, a backslash or a line break is refused. A skipped question changes nothing and
is asked again next time.

### The summary

A `--fix` run that prints text ends with three lists, each shown only when it has
entries:

- **Healthy now:** the findings its repairs fixed (a repair whose finding still warns
  is not counted), and the findings that were not OK before and are now.
- **Still needs you:** every finding and fix that is still not OK, each with its next
  step: the first `./start.sh` command its advice names (`./start.sh logs <service>`
  for a service that keeps restarting or has stopped, `./start.sh` for one without a
  container), else `./start.sh check` once
  its advice is followed. After a run that was not declined, `./start.sh check --fix`
  is never the step for what that run left: the repair ran and did not clear it, or
  there is none for this form of it (a proxy outside the generated block, a redis
  command Composer cannot read, an entry the grant could not change). The step by hand
  is named instead: the finding's own (`remove docker-socket-proxy … by hand`, the
  host `chmod`), else its section here. A finding whose own step by hand ends in the command
  (a hand-edited `/media/` snippet: add the headers, then `./start.sh restart caddy`)
  names that step whether or not the run was declined. Where a repair failed, its own
  step stands for the finding too. A declined run still names `./start.sh check
  --fix`.
- **Skipped by your choice:** the questions you skipped.

## Findings

`check` runs the first group always, and the second only once the Compose
configuration resolves. Each entry says what it checks, when it is OK, WARN or
FAIL, the fix, and what `--fix` does.

### Environment

#### `docker`

- **Checks:** that the Docker daemon answers `docker version`.
- **OK** reachable. **FAIL** unreachable; the `compose` check is then skipped.
- **Fix:** install Docker and ensure the daemon is running.
- **`--fix`:** nothing.

#### `compose`

- **Checks:** the Docker Compose plugin and its version.
- **OK** 5.3.0 or newer (init containers supported). **FAIL** older: Compose then
  ignores the init containers (`pre_start`) DjangoLux projects use to run migrations
  before the stack starts, and gated services never start. **WARN** the plugin is
  missing, or its version cannot be read.
- **Fix:** install, or upgrade the Docker Compose plugin to 5.3.0 or newer.
- **`--fix`:** nothing.

#### `compose-files`

- **Checks:** that every active Compose file exists (`-f` and `-d` select them).
- **OK** present. **FAIL** missing.
- **Fix:** run from the project directory, or pass `-f`/`--file`.
- **`--fix`:** nothing.

#### `compose-config`

- **Checks:** that the Compose configuration resolves.
- **OK** it does. **FAIL** it does not, quoting the last lines of Compose's own error
  (`line 72: mapping key "restart" already defined at line 70`), and every check in
  the second group is skipped.
- **Fix:** fix the reported YAML, interpolation or network error; missing variables
  are reported separately ([`env-vars`](#env-vars)).
- **`--fix`:** nothing.

#### `project-name`

- **Checks:** that the active Compose files (`-f`, `-d`) agree on the top-level
  `name:`. No finding when they do, or when at most one names the project.
- **FAIL** they differ: Compose takes the last one, so `./start.sh -d` with a
  `compose.dev.yml` that keeps another name would start a second project with its own
  containers, fresh volumes and a second resident pair.
- **Fix:** give every Compose file the deployed project's `name:`, or drop `name:`
  from the override.
- **`--fix`:** nothing.

#### `secrets`

- **Checks:** the secrets file (the first of `.env`, `secrets/.env`, `.secrets/.env`)
  is present, readable, parses and holds values; then, when the stack has
  `composer-executor`, that the executor can open it too.
- **OK** readable by the launcher and the executor, or by the launcher on a stack that
  has never started (no container, or only created ones): the executor's access is
  checked after the first `./start.sh`. **WARN** no file while the
  environment supplies every value the Compose files read from it, or the executor's
  access cannot be verified on a stack that has started (it is not running). **FAIL** no file while the Compose
  files read a value DjangoLux's generated secrets file supplies (`DJANGO_SECRET_KEY`,
  `POSTGRES_PASSWORD`, `ADMIN_PASS`, `WEB_IMAGE`, …, the keys of its
  `.secrets/.env` template) and nothing else supplies it: a deploy would run on the
  Compose file's built-in defaults, a placeholder secret key and default database
  credentials. The message lists the keys, credentials first. Also FAIL: unreadable,
  unparseable or empty (an empty file falls through to Compose defaults), or
  unreadable by the executor. Also WARN: the file found shadows another candidate
  (a stray project-root `.env` beside `.secrets/.env`: only the first is read, so the
  deploy runs on the Compose defaults for what it lacks), named without reading
  either; or its group or other users on the host may read or write it (any mode bit
  beyond `0600`, or on a file with an access list, what the list gives them; a user the
  list names was let in on purpose).
- **Fix:** restore the secrets file from your backup, or supply the values through the
  environment; for an unreadable file, the `sudo setfacl` commands for the mapped host
  UID ([when the executor cannot read the file](deploying.md#when-the-executor-cannot-read-the-file));
  for a loose mode, the command the finding prints: `chmod 600`, or a `sudo setfacl`
  where `chmod` would take the executor's access away.
- **`--fix`:** nothing to the file. The resident-block repair gives `composer-executor`
  the `DAC_OVERRIDE` capability it needs to read it
  ([executor hardening](executor-hardening.md#capabilities)).

#### `secret-quotes`

- **Checks:** whether a value in the secrets file is written in quotes. No finding
  otherwise, and the value is never shown.
- **WARN** it is: the quotes are part of the value. Docker's `--env-file` keeps them, so
  the containers get them too ([how the file is read](deploying.md#secrets)).
- **Fix:** on a stack that never ran, remove the quotes. On a running one, keep them
  around a password or a key, because the database and the stored data were made with
  them; remove them where the value does not work, such as an address or a switch.
- **`--fix`:** nothing.

#### `wrapper:start.sh`, `wrapper:start.ps1`

- **Checks:** each wrapper against the copy baked into the image (`/app/wrappers/`)
  and `wrappers-history.json`. Skipped when the image has no baked copies or the
  project has neither wrapper.
- **OK** byte-identical. **WARN** missing, unversioned (no marker), stale, modified
  locally, or ahead of the image.
- **Fix:** `check --fix`; for a wrapper ahead of the image, `./start.sh update self`
  instead (`--fix` would downgrade it).
- **`--fix`:** writes the baked copy, archiving the old file, for every state except
  "ahead". Details: [wrapper versioning](deploying.md#wrapper-versioning).

#### `stack-file-owner`

- **Checks:** whether stack files are owned by root (uid 0) while the project folder
  is not: the Compose files, `.composer-image`, `.composer-channel`, the wrappers,
  the secrets file, the proxy configs and the folders that hold them, and Composer's
  own folders under `.xclude/` and `.proxy/maintenance/`
  ([the list](stack-files.md#files-1110-left-root-owned)). Skipped when the project
  folder is root's.
- **OK** every one belongs to the folder's owner. **WARN** some are root's: Composer
  1.11.0 and 1.11.1 left files they wrote that way, and the folder's owner (a
  deploy user) can no longer overwrite or move them. A file with more than one hard
  link is named as one `--fix` leaves alone.
- **Fix:** `./start.sh check --fix`. Where Composer does not run as root,
  `sudo chown -h <uid>:<gid>` on the files named.
- **`--fix`:** first of all repairs, gives each one to the project folder's owner and
  group (`fix:stack-file-owner`), even when nothing else changes. Only the owner
  changes; links are not followed, another user's file is left alone, and a file
  with more than one hard link is reported and skipped.

#### `composer-channel`

- **Checks:** that the resident pair runs the image in `.composer-image`, or, before
  the first pin, the tag of Composer's channel ([the Composer pin](updates.md#the-composer-pin)):
  the generated block's `debeski/composer` lines, and, when they name the pin, the
  image each running `composer-agent` and `composer-executor` container was created
  from.
- **OK** the pair runs the pinned digest; or there is no pin yet and the pair runs the
  channel tag ("not pinned yet": the next Composer update pins it); or no Composer
  image is declared in the generated block. A `COMPOSER_SELF_IMAGE` pin is noted.
- **WARN** the block names another image than the pin, or than the channel tag when
  there is no pin (the message names the block's image, then what each running
  container of the pair runs and its Composer version); the block names the pin but a running container of the pair was
  created from another image (not recreated since the pin moved); the pin is a beta
  while the channel is stable; the pin names a release from before 1.11.0b1, which
  cannot run a pinned stack; or `.composer-image` is present but its first non-empty
  line is not a whole pinned reference, so the wrappers and Composer read it as no
  lock and the deployer runs the channel tag. **FAIL** the lock's tag and digest disagree: the image
  the digest names (when it is on this host) carries another Composer release than the
  tag says, read from its release-manifest label, else `/app/VERSION`.
- **Fix:** `./start.sh check --fix` for a block that does not follow the pin (unset
  `COMPOSER_SELF_IMAGE` first: while it is set, Composer leaves the pair as it is);
  `./start.sh` for a pair still running the old image (it recreates both on the pin);
  `./start.sh check --stable` for a beta pin on the stable channel; `./start.sh agent
  update` for an unreadable `.composer-image` (or move the file into `.xclude/` to
  follow the channel tag); `--beta` or
  `--stable` to move both halves to a channel, which also writes a lock whose tag and
  digest disagree again from the verified release. For a pin from before 1.11.0b1, with
  `COMPOSER_SELF_IMAGE` set or not (unsetting it would run that release again):
  `docker pull debeski/composer:beta`, then
  `COMPOSER_SELF_IMAGE=debeski/composer:beta ./start.sh check --beta -y`
  ([releases before signing](updates.md#the-composer-pin)).
- **`--fix`:** pins the generated block's `debeski/composer` lines to the existing
  `.composer-image` (validated, original kept under
  `.xclude/dlux-agent-bootstrap/<UTC>/`), then [recreates the pair](#after-the-repairs).
  It never resolves a new pin, so `check` stays offline. It preserves the channel, and
  it never pins the block to a release from before 1.11.0b1 (`fix:composer-pin` warns
  instead) or to a lock whose tag and digest disagree (`fix:composer-pin` FAILs and
  changes nothing). See [channels](updates.md#channels).

### Stack

#### `env-vars`

- **Checks:** that every variable the Compose files require has a value in the
  environment, the inherited secrets or an env file. The ones Composer sets itself
  (`COMPOSER_VERSION`; with `-d` also `DEBUG` and `DEBUG_STATUS`; with `-d` and no `-f`
  also `NGINX_PORT`) count as set.
- **OK** all set. **FAIL** names the missing ones.
- **Fix:** add them, or give them a `${VAR:-default}`.
- **`--fix`:** nothing.

#### `topology`

- **Checks:** which resident services the stack runs.

| Stack has | Level | `--fix` |
| --- | --- | --- |
| `composer-agent` + `composer-executor` (hardened) | OK | nothing (a leftover proxy is the `docker-proxy` finding) |
| `composer-agent` + a proxy, no executor (agent-only) | WARN | hardens it (`executor enable`) |
| `composer-agent`, no executor, no proxy | WARN | attempts the hardening, which fails without `docker-socket-proxy` |
| `composer-executor` without `composer-agent` | WARN | nothing: recreate the pair |
| legacy `composer-updater` | WARN | migrates it to the hardened pair (`agent enable`) |
| `composer-agent` and `composer-updater` together | FAIL | nothing: review by hand |
| no Composer service | FAIL | installs `composer-executor` and `composer-agent` |
| the hardened pair, and `composer-agent` can read a secrets file | WARN | covers the places the file is kept in ([capabilities](executor-hardening.md#capabilities)); a block with its own mounts is yours to change |

Details: [topology migrations](stack-migrations.md#topology-migrations).

#### `resident-commands`

- **Checks:** that `composer-agent` and `composer-executor` use the nested
  `agent run` / `executor run` commands.
- **OK** they do. **FAIL** a flat `<role> --flag` command is left.
- **`--fix`:** inserts the `run` subcommand (resident-block repair), then re-checks.

#### `docker-proxy`

- **Checks:** whether the stack still runs a `docker-socket-proxy`. No finding without
  one.
- **OK** a read-only proxy on a stack without `composer-executor` (a legacy agent
  reads through it). **FAIL** a read-only proxy beside `composer-executor` on
  DjangoLux 1.18.0 or later: it lets `composer-agent` read every container's
  environment and files, the agent does not use it, and the DjangoLux stack contract
  lets only `composer-executor` mount the Docker socket. On an older DjangoLux the
  same leftover is a **WARN**. **FAIL** `POST` or `EXEC` is enabled.
- **`--fix`:** removes the proxy from the generated block, its container first
  (resident-block repair or `executor enable`), then re-checks. A proxy outside the
  generated block is removed by hand. Why:
  [no Docker proxy](executor-hardening.md#no-docker-proxy).

#### `removed-services`

- **Checks:** for services DLUX retired: `pgadmin`, `db-backup`, or the legacy
  `db_backup` spelling.
- **OK** none. **WARN** names them.
- **`--fix`:** removes their definitions and containers and keeps their volumes
  ([guarded cleanup](#how---fix-is-guarded)).

#### `orphan-containers`

- **Checks:** containers labelled with this stack's Compose project whose service no
  active Compose file defines (every profile counted), such as a retired
  `docker-socket-proxy`, or a DjangoLux 1.11 `celery` left beside `worker` once newer
  release files were copied in first. The file-based `removed-services` cleanup
  cannot see these. One-off `run` containers (`com.docker.compose.oneoff=True`) and
  `composer-agent` / `composer-executor` are never counted.
- **OK** none. **WARN** names each container, its service and state. No finding
  when the Compose files or Docker cannot be read: nothing is guessed.
- **`--fix`:** after the plan is confirmed (or `-y`), stops each one, sets its
  restart policy to `no` and removes it with `docker rm` (no `-v`: volumes are
  kept). A container that does not stop is left. `./start.sh` only warns about them
  ([Before `up`](deploying.md#before-up)); an unscoped `./start.sh --down` (or
  `stop`) removes them the same way after `docker compose down`
  ([`stop`](commands.md#stop)).

#### `agent-temp-files`

- **Checks:** the running `composer-agent`'s temporary folder for
  `composer-dlux-check-*` folders older than an hour (read-only, `docker exec`).
  Composer 1.3.7 to 1.12.5 leaves one, with a DjangoLux wheel of about 4 MB, on every
  update check ([advisory](advisories/agent-temp-files.md)).
- **WARN** names their count and size. No finding when there are none, the agent is
  not running, or its container cannot be read.
- **`--fix`:** recreates `composer-executor` and `composer-agent` on the image the
  Compose file names, last, with the deployment's secrets
  ([after the repairs](#after-the-repairs)). The folders sit in the container's own
  layer, so they go with it; volumes are kept. An Operations panel apply and
  `--no-recreate` leave the pair, and the finding, as they are.

#### `dlux-updater-executor`

- **Checks:** a stack that still has a `dlux-updater` service: whether something runs
  the update loop, and whether DjangoLux hands updates to Composer.
- **OK** no `dlux-updater`; or DjangoLux older than 1.8.0 (it still updates
  in-container); or 1.8.0+ with a Composer service mounting the runtime volume.
  **WARN** the DjangoLux version cannot be read. **FAIL** no agent, executor or
  updater runs the update loop; or that service does not mount `dlux_runtime`.
- **Fix:** install the Composer services; or add
  `dlux_runtime:/opt/dlux-runtime:rw` to the loop service and recreate it.
- **`--fix`:** installs the Composer services when there are none. Retiring
  `dlux-updater` itself is a separate repair ([init containers](#repairs-without-a-finding-of-their-own)).

#### `proxy-routes`

- **Checks:** recognized pgAdmin routes in `.proxy/Caddyfile`,
  `.proxy/default.conf.template` and the two old `.nginx/` names, independently of the
  services. A left-over `.nginx/` file that nothing reads is skipped.
- **OK** none, or the Compose files keep `pgadmin` behind an inactive profile, whose
  routes stay with it. **WARN** recognized legacy routes. **FAIL** unrecognized customized
  pgAdmin routes.
- **`--fix`:** removes recognized routes and reloads the proxy (this proxy-only path
  also repairs projects whose obsolete services were removed by v1.2.6); on a FAIL it
  applies nothing and fails closed for manual review.

#### `stack-schema`

- **Checks:** every stamp in every stamped stack file, compose.yml's included (a
  file may carry a `# dlux stack schema N` header above its `DLUX_STACK_SCHEMA`
  value).
- **OK** none stamped, or compose carries `DLUX_STACK_SCHEMA` and every stamp agrees.
  **WARN** files disagree with each other; a file other than compose disagrees with
  itself; other files are stamped but compose is not; or compose is stamped in a
  comment only, without the `DLUX_STACK_SCHEMA` value DjangoLux reads. **FAIL**
  compose's own stamps disagree, the trace of a restamp that changed only some of
  them: DjangoLux runs the stack as the schema `DLUX_STACK_SCHEMA` names. Also FAIL:
  a `DLUX_STACK_SCHEMA` value in compose that is not a plain schema number from 1 to
  the newest Composer knows (`"99"`, `"0"`, `"5x"`, `"-1"`, empty), named as written.
  Such a value counts as no schema for the inline-update floor, and `--fix` adds no
  `worker` and restamps nothing until it is set by hand.
- **`compose.dev.yml` alone is behind** (only `./start.sh -d` uses it): `check --fix`
  restamps it. While it overrides `celery` and not `worker`, it is `./start.sh -d check
  --fix` that gives `worker` the same override and restamps the file; where nobody
  develops, change the number in the line the message names.
- **A schema newer than this Composer knows** was written by a newer Composer. Update
  Composer (`./start.sh update self`) and leave the value as it is. Composer 1.12.7 and
  earlier say to set `DLUX_STACK_SCHEMA` back to `5` on a schema 6 stack: do not. The
  files are schema 6, and a lower stamp hides that from DjangoLux.
- **Fix:** for a file at odds with itself, `check --fix`, which names the schema the
  stack's layout follows; otherwise bring the older files up to date using
  DjangoLux's `docs/stack-schema.md`, then restamp, or add `DLUX_STACK_SCHEMA: "<n>"`
  to compose's `x-environment`.
- **`--fix`:** each schema migration restamps every stamp in the files it moves on.
  A file whose own stamps disagree is restamped to the schema the stack's layout
  follows, last of all repairs. Details: [stamps](stack-migrations.md#stamps).

#### `file-encoding`

- **Checks:** that the Compose files, `compose.dev.yml` and the proxy files, those in
  `.proxy/sites/` included, are UTF-8. No finding when they are.
- **FAIL** a Compose file is not: Compose refuses it. **WARN** a proxy file is not: the
  proxy accepts it, and no repair changes it. The message names the file and the line.
- **Fix:** save the file as UTF-8 in your editor.
- **`--fix`:** nothing; it never rewrites such a file.

#### `line-endings`

- **Checks:** whether a Compose file, `compose.dev.yml`, `.proxy/Caddyfile` or
  `.proxy/default.conf.template` mixes LF, CRLF and CR-only line endings. No finding
  otherwise.
- **WARN** it does: a rewrite writes one ending for the whole file, so the operator's
  diff would show every line of the other kind as changed.
- **Fix:** convert the file to one style by hand (`dos2unix`, `unix2dos`, or the
  editor's line-ending setting), then `check --fix`.
- **`--fix`:** changes no stack file while one is mixed (a `line-endings` WARN says
  so); the grant, the page publish, the Redis recovery and the secrets answers still
  run.

#### `proxy-config`

- **Checks:** for `caddy` and `nginx`, that every file they bind-mount from `.proxy/`
  or `.nginx/` exists, then that the proxy accepts `.proxy/Caddyfile`,
  `.proxy/default.conf.template` and the two old `.nginx/` names: `caddy validate` or
  `nginx -t` in the proxy's own image, as the repairs validate
  ([guarded](#how---fix-is-guarded)), with `--pull never`. No finding without either
  proxy.
- **OK** present and accepted, or present and not validated because the image is not
  on this host (named). **WARN** Nginx leads to a host the stack does not define: the
  validation has no network, so it cannot tell whether the name resolves on the server.
  The rest of the file is accepted, and a start is not stopped. Names from `extra_hosts`,
  network aliases, `container_name` and `hostname` count as known. Or Docker timed out
  or the host was in trouble (a full disk, no memory, a daemon that does not answer): the
  file is not judged, and a start says so and goes on. **FAIL** a mounted proxy file is missing: Docker creates an
  empty directory in its place and the proxy does not start on the next deploy; or the
  proxy rejects the file (a truncated Caddyfile, for example), quoting its words and
  naming the file at fault, also when it is one in `.proxy/sites/`; or Docker cannot start
  the proxy as the Compose files define it (its user, command or mounts). `.proxy/sites/`
  itself may be missing: git keeps no empty folder, and an empty one is what Docker then creates. Docker
  creates it as root, so to add a site there as the deploy user, create the folder before the
  first start, or give it back with `sudo chown`.
- **Fix:** put the file back (originals Composer replaced are under
  `.xclude/composer-check/`; a fresh `python -m dlux startproject` has the generated
  one), then `./start.sh restart caddy` (or `nginx`).
- **`--fix`:** nothing.

#### `maintenance-page`

- **Checks:** how the proxy serves the maintenance page, and whether the agent has
  published it. No finding without `composer-agent`.
- **OK** the published page is served (Composer's, or the project's override); or
  `composer-agent` is not running, since it publishes the page when it starts.
  **WARN** the legacy bind-mounted `.proxy/maintenance.html` (schema 2); or the page is
  not published on the runtime volume; or `.proxy/maintenance/` exists but the
  published page lacks the `.custom` marker.
- **`--fix`:** migrates a legacy stack, or publishes the page through the agent. Where
  the agent is older than 1.7 this Composer puts the page on the runtime volume itself.
  While `composer-agent` is not running (a stopped or
  never-started stack), `fix:maintenance-page` is a WARN: `./start.sh` starts it, and
  it publishes the page; a legacy stack then needs one more `check --fix`. Details:
  [maintenance page](maintenance-page.md).

#### `stored-files`

- **Checks:** that the proxy does not serve private `/media/` files without
  DjangoLux's check, and serves every stored file so an upload never runs as the
  site: `nosniff`, the sandboxing `Content-Security-Policy` and
  `Content-Disposition: attachment` on the `/media/` routes, and the maintenance
  page's `Content-Security-Policy`.
- **OK** no `/media/` route, or private with every header. **WARN** custom `/media/`
  rules, a private route of the project's own that does not show every header (the
  message names the file, the line and the headers), or only the maintenance page's CSP
  missing. **FAIL** (security) a route that
  hands out the whole media folder without asking the app, in `.proxy/Caddyfile`, the
  nginx template, a file in `.proxy/sites/` or the
  [old `.nginx/` file](proxy.md#a-proxy-file-in-nginx) (the message names the file and line), or a
  private proxy file missing a `/media/` header (it names each one), or a running proxy
  that has not read the file a `check --fix` repaired. Text in a comment counts for nothing.
- **Fix:** on DjangoLux 1.15.3+, `check --fix` (stack schema 4). On an older one, the
  way there, worked out from the release data: `./start.sh dlux update --version X`
  with X the newest release this stack still takes inline, or, when none reaches
  1.15.3, a project image on 1.15.3 or later; then `check --fix`
  ([the way out of an old stack](stack-migrations.md#the-way-out-of-an-old-stack)).
  A file in `.nginx/` is changed by hand, in
  [these steps](proxy.md#a-proxy-file-in-nginx).
- **`--fix`:** rewrites a generated proxy, then re-checks. Lines of your own that only
  close a path below `/media/` (`respond /media/receipts/* 404`, a `location` that
  returns `404`) do not stand in the way and stay as they are; any other rule for
  `/media/` leaves the file to you. It refuses on
  DjangoLux older than 1.15.3, naming the same way there. Adds missing serving
  headers to a generated schema 4 proxy in place on any DjangoLux, and leaves a
  route with its own serving headers, and every file in `.nginx/`, to a human. Details:
  [stored files](proxy.md#stored-files) and
  [how stored files are served](proxy.md#how-stored-files-are-served).

#### `send-files`

- **Checks:** that the proxy sends the stored files DjangoLux approves (documents,
  backups, finished reports). Otherwise the app sends them itself, and each download
  holds one of its few threads until it ends. Not shown before DjangoLux 1.19, or
  without a proxy file.
- **OK** both proxy files carry the route. **WARN** one does not; the message names it.
  **FAIL** (security) the route is on a service other than `web`, on any DjangoLux: whoever
  answers there chooses which stored file Caddy sends.
- **Fix:** `check --fix`. For a proxy file with its own route to the app, copy the route
  from a fresh `python -m dlux startproject`, run `./start.sh restart caddy` (or
  `nginx`), then `check --fix` for the stamps.
- **`--fix`:** rewrites the generated route to `web`, recreates the proxy and brings a
  schema 5 stack to 6. With no such route, or more than one, it changes nothing. Waits for DjangoLux 1.19. Details:
  [downloads](proxy.md#downloads-sent-by-the-proxy).

#### `stack-files`

- **Checks:** who owns the stack files, from `.composer-files`. No finding without the
  file: the server owns them.
- **OK** it says `repository` or `server` (any case). **WARN** it says something else or
  cannot be read: until it is corrected no stack file is changed here; or, with `--fix`, the repairs left for the repository.
- **`--fix`:** with `repository`, every repair that writes a stack file is held and named. Advice about
  a value names the pipeline's settings instead of the secrets file.
  Details: [who owns the stack files](stack-migrations.md#who-owns-the-stack-files).

#### `fetch-metadata`

- **Checks:** that each proxy file present carries DjangoLux's `cross_site_request`
  policy.
- **OK** present, or neither proxy file exists. **WARN** missing (naming the file), or
  the proxy config cannot be read.
- **Fix:** copy the block from DjangoLux's `docs/deployment-configuration.md`, then
  `./start.sh restart caddy` (or `nginx`).
- **`--fix`:** nothing. Details: [Fetch Metadata](proxy.md#cross-site-requests-fetch-metadata).

#### `https`

- **Checks:** that Caddy does what `CADDY_HTTPS` (`on`, `internal`) and `CADDY_BIND` in the
  secrets file ask for. No finding while neither is set.
- **OK** it does. **WARN** the Compose file or Caddyfile lacks the lines, Composer does not
  recognise them, `caddy` publishes a port on another address than `CADDY_BIND` (the port
  is named), or `BASE_URL` is not an https address. **FAIL** a value Caddy or Compose
  cannot use: a wrong word, quotes, or HTTPS without a name in `CADDY_SITE_ADDRESS`. `on`
  needs a public hostname; `internal` also takes an IP address or a one-word name.
- **Fix:** `check --fix`, or correct the value the message names.
- **`--fix`:** adds the bind address to Caddy's ports, and with HTTPS port 443, the three
  variables, `.proxy/sites/` and the certificate switch, then recreates `caddy`. It fails,
  with the originals archived, when another program holds the port. Only the generated
  caddy service and global block are rewritten. Details:
  [HTTPS ended by Caddy](proxy.md#https-ended-by-caddy).

#### `front-proxy`

- **Checks:** which front proxies Caddy takes client addresses from
  (`DLUX_FRONT_PROXY`).
- **OK** set deliberately (empty, `private_ranges`, a list), or a stack Composer does
  not manage here (no `caddy`, no Caddyfile, a custom or absent `trusted_proxies`, a
  `caddy` service with its own value). **WARN** unset; the stack cannot be told yet
  (pending `--fix`); or the config cannot be read. **FAIL** an invalid or quoted value.
- **`--fix`:** rewrites an unmodified generated stack to read `DLUX_FRONT_PROXY`;
  refuses while the value is invalid or quoted. At a terminal, it first asks how users
  reach the server and writes the answer ([questions](#questions-at-a-terminal)).
  Details: [trusted front proxies](proxy.md#trusted-front-proxies).

#### `relay-env`

- **Checks:** that `web` and `worker` see the SMTP relay's settings, and that the
  relay's certificate check can be configured.
- **OK** shared, no `smtp-relay`, or custom (naming what it left alone). **WARN** the
  settings reach `smtp-relay` only; the certificate settings are not shared;
  `x-environment` passes the password itself; or compose cannot be read.
- **`--fix`:** moves the settings into `x-environment` and recreates `web`, `worker`
  and `smtp-relay`; a password in `x-environment` is moved by hand. Details:
  [SMTP relay settings](smtp-relay-settings.md#the-relay-env-finding).

#### `relay-version`

- **Checks:** when web runs DjangoLux 1.16.2+, the DjangoLux in the relay's own image.
  No finding otherwise, without a relay, or when the version cannot be read.
- **OK** 1.16.2 or later. **WARN** older: it does not check the provider's
  certificate.
- **`--fix`:** nothing; move to a project image built on 1.16.2+. Details:
  [SMTP relay settings](smtp-relay-settings.md#the-relay-version-finding).

#### `registry-login`

- **Checks:** that the agent's watched image can be read from its registry, the way
  the agent reads it. No finding without `composer-agent` or an image.
- **OK** readable; unreachable from here (not checked); a local build. A readable
  tag that now names another image than the last deploy recorded
  ([what was deployed](deploying.md#downgrade-guard)) is noted. **WARN** a
  login is needed; the secrets file has a login the pair does not receive; no such
  tag; an untrusted certificate. **FAIL** the login is refused.
- **`--fix`:** passes the login keys to `composer-agent` and `composer-executor`
  (resident-block repair), then asks the registry: a login it refuses is a WARN in that
  run, and a FAIL in the next `check`. Nothing for the other outcomes. Details:
  [private registry](private-registry.md#the-registry-login-finding).

#### `update-policy`

- **Checks:** which update requests the deployment allows (`DLUX_UPDATE_POLICY`
  in the secrets file), and that the resolved stack passes it to those of `web`,
  `worker` (`celery` on a stack with no `worker`), `composer-agent` and
  `composer-executor` it has; the messages name only those.
- **OK** names the policy and what it allows. **WARN** a reader does not receive it
  (the resident pair cannot enforce it, or DjangoLux cannot show it); an unknown
  value, which counts as `none`; a list such as `image` or `image,composer` that the
  running DjangoLux (before 1.19.0) or the resident pair (before Composer 1.12.0b2)
  reads as `none`, or whose version cannot be read
  ([older readers](updates.md#image-only-policies-and-older-readers)).
- **`--fix`:** adds `DLUX_UPDATE_POLICY: "${DLUX_UPDATE_POLICY:-all}"` to the
  shared `x-environment` block when only `web`, `worker` (or `celery`) and `smtp-relay`
  merge it, as DjangoLux's scaffold writes it; when `db` or another service that does
  not read the policy merges that block too, it leaves the block alone and adds the line
  to the own `environment:` of each reader that does not receive it yet (after its
  `<<: *de` merge; a `- KEY=value` item in a list), so `db` is not recreated. The
  original is archived under `.xclude/composer-check/<UTC>/update-policy/`. A reader
  that already receives it, from its own block or from `x-environment` as the scaffold
  and Composer 1.12.0
  write it, is left as it is. The plan names the services it changes, and only
  those are recreated ([after the repairs](#after-the-repairs)); a reader with no
  `environment:` key is left for a hand edit. At a terminal, it
  asks for the policy when the secrets file does not set one
  ([questions](#questions-at-a-terminal)). Details:
  [what the application may request](updates.md#what-the-application-may-request).

#### `dlux-key`

- **Checks:** on DjangoLux 1.19.0 or later, whether the secrets file or the environment
  sets `DLUX_KEY`, whether it is the key the stored secrets were locked with, and
  whether every service that receives `DJANGO_SECRET_KEY` (`web`, `worker`,
  `smtp-relay`) receives it. DjangoLux locks its stored secrets and the server-key
  backups with it. What locks them is read from `state/secrets-key.json` on the runtime
  volume, which holds a one-way fingerprint, never the key. No finding on an older
  DjangoLux.
- **OK** set and passed on. **WARN** missing, shorter than 32 characters, or not passed
  to a service. **FAIL** the stored secrets are locked with a `DLUX_KEY` that is missing
  or another one: two-factor sign-in, mail and those backups cannot be opened. When it is
  the same key and only the quotes around it are new, the message says to remove them.
- **Fix:** after a FAIL, put the key this stack had back in the secrets file and run
  `./start.sh`. A new key does not open them, so Composer creates none.
- **Where the repository owns the stack files:** a missing value is added to the settings the
  pipeline writes to the server, with a copy kept outside the server, and never committed;
  only the lines that pass it to the services are a change in the repository. When both are
  missing, the finding names both. `--fix` asks for no key and writes none there.
- **`--fix`:** adds `DLUX_KEY: ${DLUX_KEY:-}` beside `DJANGO_SECRET_KEY` in the services
  that lack it (where their `environment:` is one entry per line; otherwise the WARN names
  the line to add by hand), archives the original under `.xclude/composer-check/<UTC>/dlux-key/` and
  recreates those services. At a terminal it also asks for the key
  ([questions](#questions-at-a-terminal)). A created key is shown once, on that terminal
  only: it is in no message, report or log. An Operations panel apply creates none.
- A new key changes nothing by itself: DjangoLux keeps locking with the earlier key
  until `./start.sh run -m web dlux_key relock` has run.

#### `signin-env`

- **Checks:** on DjangoLux 1.19.0 or later, whether the `DLUX_GOOGLE_*` and
  `DLUX_APPLE_*` values the secrets file sets (Google and Apple sign-in) reach `web`
  and `worker`, and whether Apple's key file, `DLUX_APPLE_KEY_FILE`, is there and
  mounted. No finding while none is set: the values are then in System Settings.
- **OK** they arrive. **WARN** a variable is not passed on, the key file is missing, or
  it is not mounted: that sign-in does not work. **WARN** too for a `DLUX_SIGNIN_*`
  name of the first 1.19 betas, which nothing reads, with the name to rename it to.
- **`--fix`:** adds the six variables beside `DLUX_KEY` in `web` and `worker`, renames
  the beta names there, and for a
  key path in `/etc/dlux/` mounts the file of the same name from `.secrets/`, read-only.
  It mounts only a file that is there, because Docker makes a folder in the place of a
  missing one. The original is archived under
  `.xclude/composer-check/<UTC>/signin-env/`, and only those two services are recreated.
  The app's user gets read access to the key file in the same run
  ([`app-permissions`](#app-permissions)). No value is shown.

#### `admin-pass`

- **Checks:** the `ADMIN_PASS` the Compose files give the migrator, resolved as Compose
  would (environment, secrets file, default). No finding when no Compose file reads it.
- **OK** set. **WARN** empty or `admin`: DjangoLux's migrator then creates no `admin`
  account, so a stack that has none starts with no account to sign in with. The
  password is used only to create the first admin; an existing admin is never
  changed, so a stack that already has one needs nothing.
- **Fix:** set `ADMIN_PASS` in the secrets file and run `./start.sh`, or
  `./start.sh run -m web createsuperuser`.
- **`--fix`:** at a terminal it asks for the password ([questions](#questions-at-a-terminal)),
  writes it and recreates the services that read it, so the migrator creates the
  account. Elsewhere, nothing. The first `./start.sh` asks too
  ([the first admin account](deploying.md#the-first-admin-account)).

#### `admin-pass-default`

- **Checks:** the Compose files for an `ADMIN_PASS` entry with the default `admin`
  (`${ADMIN_PASS:-admin}`), in a service or in `x-environment`. No finding when none
  has one.
- **WARN** one does: without `ADMIN_PASS` in the secrets file, the services named
  receive the published password. DjangoLux's scaffold passes `${ADMIN_PASS:-}`, and
  its migrator creates no admin account from an empty value or `admin`.
- **Fix:** change `${ADMIN_PASS:-admin}` to `${ADMIN_PASS:-}` in the files named.
- **`--fix`:** rewrites only that default, wherever it is, and archives the original
  under `.xclude/composer-check/<UTC>/admin-pass/`. The secrets file is not read or
  changed. A service's resolved definition changes only when the secrets file leaves
  `ADMIN_PASS` out or empty, and then the service is recreated
  ([after the repairs](#after-the-repairs)). In the same run the [task worker](#task-worker)
  copies celery's entries after this repair, so a new `worker` gets no default either.

#### `postgres-password`

- **Checks:** the `POSTGRES_PASSWORD` the Compose files use, resolved as Compose would.
  No finding when no Compose file reads it.
- **OK** another value. **WARN** the published default `admin_pass`, set in the secrets
  file or applied as the Compose default because nothing sets it.
- **Fix:** before the first start, a long random value in the secrets file. A database
  already in use keeps the password it was created with: change it inside PostgreSQL
  first (`ALTER USER … PASSWORD …`), then set the same value in the secrets file and
  run `./start.sh`.
- **`--fix`:** nothing; Composer does not rotate the database password.

#### `redis-persistence`

- **Checks:** how the resolved `redis` service keeps its data, from its command. No
  finding when the stack has no `redis` service.
- **OK** RDB snapshots: `--appendonly no`, or no `--appendonly` (Redis's default),
  or a command or configuration file of the project's own, which Composer leaves
  alone. **WARN** a generated snapshot command without `--stop-writes-on-bgsave-error`:
  when a snapshot cannot be written, on a full disk for example, Redis refuses every write,
  and nobody can sign in. A value you set yourself, `yes` included, is left alone.
  **WARN** `--appendonly yes`: a hard power-off or a killed Docker can leave
  the append-only file half-written, and Redis then refuses to start and restarts in
  a loop ([`redis-aof-corrupt`](#redis-aof-corrupt)).
- **Fix:** `check --fix`; at a terminal it asks first, and `n` keeps the append-only
  file. When the finding is a WARN but Composer cannot read the command (a YAML alias, a
  comment inside it) or the `redis` service is written in flow style, the fixes hold a
  `redis-persistence` WARN too and the summary names the edit by hand:
  `--appendonly no --save 60 1 --stop-writes-on-bgsave-error no`, other flags kept.
- **`--fix`:** rewrites the `redis` command in the Compose file that sets it, in that
  file's own style (flow list, block list or string; one written over several lines
  comes back on one): `--appendonly no`, then
  `--save 60 1` unless the command already has a `--save` (`--save ""`, which turns
  snapshots off, is replaced: Redis would keep nothing), then
  `--stop-writes-on-bgsave-error no` unless it says otherwise, `--appendfsync` dropped and
  every other flag kept, so the previous scaffold's line becomes
  `["redis-server", "--appendonly", "no", "--save", "60", "1", "--stop-writes-on-bgsave-error", "no", "--maxmemory", "500mb", "--maxmemory-policy", "allkeys-lru"]`.
  It validates the result with `docker compose config`, refuses when another file
  still turns the append-only file on or when the resolved command would not keep its
  other flags or would keep nothing (a string command with a variable that holds several
  words, a `--save` that a variable leaves empty: change those by hand), archives the original under
  `.xclude/composer-check/<UTC>/redis-persistence/`, and `redis` is recreated
  ([after the repairs](#after-the-repairs)). A snapshot is written to a temporary
  file and renamed only when complete, so a crash leaves the previous good one; up to
  about a minute of cache and sessions can be lost, so a few users sign in again.
  Application data is in Postgres. With `-y` the rewrite applies.

#### `app-permissions`

- **Checks:** that the uid the app image runs as can use the data its services mount
  (top two levels; every entry with `--deep` or `--fix`). No finding without an app
  image.
- **OK** usable. **WARN** a root image whose data is not ready for uid 10001; an app
  image that is not on this host (its user cannot be read, so the message says so and
  judges the data for uid 10001); a named `USER` instead of a numeric `uid:gid`; a scan
  error. **FAIL** a non-root image that cannot use its data, or a missing mount, once an
  app container exists. Before any app container exists (a stack that has not started
  here), the entries it needs are named as OK: `./start.sh` grants them before the
  first start ([before every start](app-permissions.md#before-every-start-of-the-app)),
  even on volumes a proxy repair's recreate created meanwhile.
- **`--fix`:** adds the group bits the app needs (only modes and groups change),
  writes a manifest for `app-permissions revert`, then re-checks deep. Once every app
  container exists, a writable named volume that is still empty gets
  `.composer-keep`, so Docker does not reset its root. App containers that stopped on
  DjangoLux's refusal (exit 78, or looping on it) are restarted. An entry it cannot
  change is named with its owner, mode, what it needs and the OS error, with the host
  command to run (`sudo chmod g+rwX <path>`); the summary names that command. Details:
  [app data permissions](app-permissions.md).

#### `task-worker`

- **Checks:** that a DjangoLux 1.16+ stack has the `worker` service. No finding
  without `worker` or `celery`.
- **OK** `worker` present, or not needed yet (the reason is given), or the image the
  stack is set to run is on DjangoLux 1.16+ and present here: run `--fix` before
  deploying it. **FAIL** DjangoLux 1.16+ running and no `worker`: its tasks are
  queued and never run, so scheduled backups and jobs stop. No finding when `worker`
  is present on a DjangoLux without `dlux_worker`: [`image-floor`](#image-floor)
  reports it.
- **`--fix`:** adds `worker` (stack schema 5), after the other migrations. Details:
  [schema 4 to 5](stack-migrations.md#schema-4-to-5-worker).

#### `dlux-age`

- **Checks:** that the DjangoLux the stack runs is one its Updates card can bring to a
  current release. No finding when it is, or when the version cannot be read.
- **WARN** it is from before 1.16, whose tasks run in `celery`. The message names it and
  the newest release `composer-agent` reported. A `./start.sh` of such a stack ends with
  the same warning.
- **Fix:** [the way up](stack-migrations.md#a-djangolux-older-than-116).
- **`--fix`:** nothing by itself.

#### `image-floor`

- **Checks:** that the DjangoLux the stack runs (the active inline release, else the
  image's) has what the layout of its files needs: the private `/media/` route
  (stack schema 4) needs 1.15.3, the `worker` service (schema 5) needs 1.16.0. A stack
  before schema 4 or with custom `/media/` rules is judged by its `worker` service
  alone. With `web` stopped, the active release is read from the runtime volume before
  the finding fails. No finding when the version cannot be read. The version is named as it runs (an inline `1.17.0b3`, not `1.17.0`), as in
  every finding that names a DjangoLux; the floors compare its release number.
- **OK** it has. **FAIL** the files are newer than the image (an image rolled back
  under files `check --fix` moved on): `worker` crash-loops on a DjangoLux without
  `dlux_worker`, and the proxy refuses every private file. The message names each
  unmet need.
- **Fix:** deploy a project image on the DjangoLux named, or put back the stack files
  that match this image (the originals are under `.xclude/composer-check/`).
- **`--fix`:** nothing.

#### `django-security`

- **Checks:** the Django in the project image against a list built into Composer: the
  first patch release of each supported series with every security fix published up to
  the date the message names. No outbound call. Nothing is said when the version cannot
  be read, and a series newer than the list is taken as current.
- **OK** every known fix. **WARN** the image lacks some, or its series no longer gets
  security fixes.
- **Fix:** rebuild the project image with the Django named, then deploy it. An inline
  DjangoLux update does not change Django.
- **`--fix`:** nothing.

#### `scaffold-drift`

- **Checks:** what a stack walked forward by `check --fix` still lacks from the current
  DjangoLux scaffold. In the project's own files, judged only where a Dockerfile or
  `entrypoint.sh` is in the project folder (not in a deploy folder of a pulled image):
  the Dockerfile's preparation of each writable app mount point (`chmod g+rwX`),
  `umask 0002`, `python -m dlux.mount_access gate` and `exec "$@"` in `entrypoint.sh`
  (a bare `"$@"` runs the server as the shell's child), and a `manage.py` that resolves
  the active inline release (`dlux.updater.supervisor.resolve_release`, so a command
  run outside the runtime supervisor uses the DjangoLux the site runs). In the Compose
  files, judged everywhere:
  - a `db` service that merges the shared `x-environment` block (the database container
    then receives the app's secrets);
  - a `web` command whose shell (`sh`/`bash … -c '…'`) starts `gunicorn`, `uvicorn`,
    `daphne`, `hypercorn` or `manage.py runserver` without `exec`, so a stop or a
    supervisor restart signals the shell, not the server (the scaffold writes
    `exec gunicorn …` and `exec python manage.py runserver …`). A launcher between the two
    is fine (`exec tini -- gunicorn …`), and a name in an `echo` does not count;
  - `CELERY_*` keys in `x-` blocks or a service's `environment` (every active Compose
    file, `compose.dev.yml` with `-d`) while no service runs Celery (none named
    `celery`, `celery-beat` or `beat`, and no `command`/`entrypoint` naming it). A
    project-only `celery` kept beside `worker` keeps its keys.
- **OK** none missing. **WARN** names each gap, an operator mount point the
  Dockerfile does not prepare included (`/app/exports`), and each `CELERY_*` key with
  where it is. No finding in a deploy folder with no Compose gap.
- **Fix:** copy the missing lines from a fresh `python -m dlux startproject` by hand,
  then rebuild the project image; edit the Compose lines named by hand (`db` on its
  own environment, `exec ` before the server, the `CELERY_*` lines once `settings.py`
  no longer reads them).
- **`--fix`:** removes only the old scaffold's `CELERY_BROKER_URL: "redis://redis:6379/2"`
  and `CELERY_RESULT_BACKEND: "redis://redis:6379/3"` (`fix:celery-env`, module
  `composer.celery_env`): an old `settings.py` reads them with
  `os.getenv(<key>, <that same value>)`, so the app sees no change. A line in a block
  that `db` or another service outside `web`, `worker` and `smtp-relay` merges is left
  for the operator (removing it would recreate the database), as is any other key or
  value. Lines and line endings are kept, the original is archived under
  `.xclude/composer-check/<UTC>/celery-env/`, a read-only Compose file stops the repair
  with nothing changed, and the services whose environment changed are recreated.
  Everything else is the project's own files and is left alone.

#### `celery`

- **Checks:** on a stack with both `worker` and `celery`, whether the project image
  can run celery: one `docker run --rm --pull never --network none` of celery's image
  (no Compose hooks, mounts or environment) looks up the `celery` module and the app
  its command names (`-A`/`--app`, as `package`, `module`, `module:attribute` or
  `module.attribute`), importing nothing of the project but the package or module the
  app lives in.
- **WARN** celery can run on DjangoLux 1.18.0 or later: it runs only the project's
  own tasks, and DjangoLux no longer supports Celery for project tasks. On an older
  DjangoLux a working celery gets no finding. Move them to `@dlux.taskrunner.task` and
  `DLUX_TASK_SCHEDULE`, then remove the service, `celery.py` and the `CELERY_*`
  settings by hand; `--fix` leaves a working celery in place.
- **WARN** the image has no Celery, or no such app: celery restarts for good, while
  `worker` runs DjangoLux's tasks. No finding when the probe cannot run.
- **`--fix`:** only when celery cannot run, removes it: its service block leaves `compose.yml` and
  `COMPOSER_AGENT_RESTART_SERVICES`, and a `compose.dev.yml` override of celery moves
  to `worker` when `worker` has none. The result is
  validated with `docker compose config`, the originals are archived under
  `.xclude/composer-check/<UTC>/celery-removal/`, the container is stopped and
  removed, and volumes are kept; restoring the archived files brings celery back.
  It also runs in the same `--fix` that adds `worker`. Details:
  [schema 4 to 5](stack-migrations.md#schema-4-to-5-worker).

#### `services`

- **Checks:** the stack's containers (`docker compose ps --all`, with each one's
  restart count from `docker inspect`). No finding when Docker reports none.
- **OK** nothing restarting, unhealthy or down. **WARN** a service is unhealthy; or,
  while the rest of the stack runs, `composer-executor` or `composer-agent` does not
  run (updates, rollbacks and the Operations panel stop). **FAIL** a service is
  crash-looping: restarting now, or restarted 3+ times and started less than 2
  minutes ago, with the restart count and the last error line of its log (container
  addresses shown as `<address>`); or, while
  the rest of the stack runs, `web` or `worker` has no container, was created and
  never started (its `pre_start` step failed), or has stopped (with its exit code). A
  stack that is stopped as a whole is not a finding.
- **Fix:** read the service's log (`./start.sh logs <service>`) and fix the cause;
  for celery in an image without Celery, `check --fix` ([`celery`](#celery)); for a
  stopped resident pair, `./start.sh`.
- **`--fix`:** nothing for this finding; re-checked after the repairs.

#### `site-closed`

- **Checks:** whether DjangoLux's maintenance flag is up (`state/maintenance` on the
  runtime volume) although no update runs. The proxy answers every visitor with the
  maintenance page while it is. No finding without the flag.
- **OK** an update is running: a request waits for its answer (up to an hour), or
  something about it changed in the last five minutes. **FAIL** none is; the message
  says for how long the site has been closed.
- **Fix:** DjangoLux lowers the flag as soon as its task service runs: `check --fix`,
  then `./start.sh`, on a stack that still lacks `worker`; else `./start.sh`, then
  `./start.sh restart worker`.
- **`--fix`:** adds a missing `worker` ([`task-worker`](#task-worker)); it never lowers
  the flag itself.

#### `redis-aof-corrupt`

- **Checks:** when `redis` is restarting, crash-looping (as for [`services`](#services))
  or exited, the last 60 lines of its log, for Redis's own words about an append-only
  file it cannot load ("Bad file format reading the append only file", "Unrecoverable
  error reading the append only file", an invalid AOF manifest, a `redis-check-aof`
  hint). No finding otherwise.
- **FAIL** Redis refuses its damaged append-only file, so the app cannot reach its
  cache or sessions. The message quotes Redis's line.
- **Fix:** `check --fix`.
- **`--fix`:** stops `redis`, then moves the append-only files (`appendonlydir/` and
  `appendonly.aof`, or the names `--appenddirname`/`--appendfilename` give) into
  `aof-archive/<UTC time>/` on the same volume, with a one-off container from the
  redis image (`docker run --rm --network none --pull never`) that mounts only that
  volume: nothing is deleted. It switches Redis to snapshots
  ([`redis-persistence`](#redis-persistence)) and recreates `redis` even with
  `--no-recreate`, since it is down until then. Redis starts from its last snapshot,
  or empty, so users sign in once more. Composer moves no directory whose name it does
  not expect (one with a space, for example). When the files cannot be moved, Redis
  stays down: Redis 7 reads the append-only manifest at start even with
  `--appendonly no`. The `fix:redis-aof-corrupt` FAIL then gives the `docker run …
  mv` that moves the directory aside by hand, after which `./start.sh` starts it.

#### `pending-recreate`

- **Checks:** the services a `check --fix` or a `check --beta` / `--stable` switch
  left on the definition they were created from (`--no-recreate`, the resident pair
  after an Operations panel apply, a recreate it refused, a run the filesystem
  stopped), and a proxy that has not read its changed file, recorded with their
  container in
  `.xclude/composer-check/pending-recreate.json`. No finding when there is no record,
  or once each recorded container has been replaced (for a proxy file: restarted).
- **WARN** a recorded container still runs: a restart keeps it, and with it the old
  definition.
- **Fix:** run `./start.sh`, which recreates the services whose definition changed; for
  a proxy file, `./start.sh restart caddy`.
- **`--fix`:** nothing for this finding; checked again after the repairs.

#### `versions`

- **Checks:** the deploying Composer's version against the resident executor's.
- **OK** equal, or the resident version cannot be read (not running or not enrolled).
  **WARN** drift.
- **Fix:** update the executor's image so both match, if that matters for the change
  you're shipping (`./start.sh agent update`, or `./start.sh update self` when the
  deployer is the older one; [commands](commands.md#composer-itself-and-the-resident-pair)).
- **`--fix`:** nothing.

#### `deep`

- **Checks:** only with `--deep`: relays the in-container app-level doctor, `python
  manage.py dlux_doctor` in `web` by default (`--deep-service`, `--deep-command`), and
  prints its output. When that service runs under DjangoLux's runtime supervisor, the
  doctor does too (`--no-watch`), so it reports the active release rather than the
  package baked into the image.
- **OK** passed. **WARN** unavailable, or it reported issues.
- **`--fix`:** nothing.

## Repairs without a finding of their own

`--fix` also applies these, each listed under `fixes`:

| Repair | What it does |
| --- | --- |
| init containers | retires `dlux-updater` into `pre_start` init containers (needs Compose 5.3.0+ and DjangoLux 1.8.0+; otherwise a `dlux-init-containers` WARN says why) |
| dev compose | with `-d` and a `compose.dev.yml`: normalizes the dev override (a `dev-compose` WARN when blocked) |
| updater runtime | rewrites retired local `tools.*` commands to package modules and drops `tools/` mounts, gated on the image's DjangoLux (a `dlux-updater-runtime` WARN when blocked) |
| post-start label | installs or normalizes the `org.dlux.post-start` migrator label |
| restart labels | adds missing `org.dlux.restart` labels |
| resident block | normalizes the generated resident block: nested commands, `DAC_OVERRIDE`, no Docker proxy (its container removed), the registry login keys |

What each one changes: [retired wiring](stack-migrations.md#retired-wiring-check---fix-normalizes).
