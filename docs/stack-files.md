# How Composer writes a stack's files

Composer runs as root in its container, and the project folder it works on is
often owned by someone else: a deploy user that copies a new `compose.yml` in
from a pipeline, say. Every file Composer writes into the project folder follows
one rule, so a write never takes a file away from the user who owns it.

## The rule

**An existing stack file is rewritten in place.** Composer opens the file without
following a link, writes the new content, truncates it and syncs it. The file stays
the same file: its inode, owner, group, mode, ACLs and hard links are as they were.
It keeps its line endings (a CRLF `compose.yml` stays CRLF, a CR-only file stays CR).
If the write fails part way, the old bytes are put back and the error is reported.
A link is refused ("is a symbolic link; Composer does not write through links"),
and so is anything that is not a regular file.

This covers the Compose files (the Composer pin, the resident block and every other
`check --fix` repair), the proxy configs (`.proxy/Caddyfile`,
`.proxy/default.conf.template`), `.composer-image`, `.composer-channel` and the
deploy record `.xclude/composer-deploy/deployed.json`, and Composer's own records in
`.xclude/composer-check/` (`pending-recreate.json`, the `check --fix` lock).

**Two files are replaced by rename instead**, because overwriting them in place is
wrong:

- the wrappers, `start.sh` and `start.ps1`: a running shell reads its script by
  offset, so the new file must be a new inode
  ([wrapper versioning](deploying.md#wrapper-versioning));
- the secrets file (the first of `.env`, `secrets/.env`, `.secrets/.env`): a crash
  must leave the old secrets or the new ones, never half of either.

The new file is written under a random name beside the old one, `0600` while it is
written, synced, and renamed over it. A wrapper keeps its mode (a `start.sh` stays
executable); the secrets file is always `0600`, the mode DjangoLux writes and
[`secrets`](check.md#secrets) asks for, and keeps the users its access list names
(`setfacl`), and no group (`ls` then shows `-rw-r-----+`). Either keeps its owner. A
rename keeps no other ACLs and no hard links. The secrets file is never copied to an archive, so no
second copy of the secrets outlives their rotation, and a failed write leaves no
temp file behind.

`composer relay approve` also writes `relay/operations.lock` by rename, and keeps its
owner the same way.

**A file or folder Composer creates** (a new `.composer-image`, an archive under
`.xclude/`, a kept maintenance page in `.proxy/maintenance/`) takes the owner of the
folder it is created in. A new file whose first write fails is removed rather than
left empty or half written.

**Root is never the owner Composer chooses inside a folder root does not own.**
Where the rules above would make a file root's (a new file in a folder 1.11.0 left
root-owned, a wrapper 1.11.0 rewrote), it gets the project folder's owner instead.
Another user's file keeps its owner.

### Where Composer may not change owners

`composer-executor` runs as root under `cap_drop: ALL` with only `DAC_OVERRIDE`: it
may write any file but give none away. Its in-place rewrites keep the owner as
everywhere else. A rename that would take a file from its owner is refused instead,
with nothing changed: a migration that would replace the secrets file stops before it
archives or writes anything, and says to run `./start.sh check --fix`. Folders and
archives it creates stay root's until `check --fix` through `./start.sh` gives them
back. (The panel's `agent update` and `check --fix` run in a helper container with
Docker's default capabilities, so they are not affected.)

## Archives

Before a repair rewrites a file, the old copy goes under `.xclude/`
(`.xclude/composer-check/<UTC>/` for `check --fix`, `.xclude/dlux-agent-bootstrap/<UTC>/`
for the pin and the resident block). Archives are owned like the project folder,
so the deploy user can read, move or restore them. Restore with `cp`, which writes
into the existing file and keeps its owner; `mv` would put the archive's own file
in place.

## Files 1.11.0 left root-owned

Composer 1.11.0 replaced files by rename, so a rewrite left them owned by root:
`compose.yml` after the pin moved, `.composer-image`, `.composer-channel`. 1.11.1
kept the owner a file already had, but its archives, the deploy record and a kept
maintenance page were still created as root's. Composer 1.11.2 repairs that apart from any write:

- [`stack-file-owner`](check.md#stack-file-owner): `check` names the stack files owned
  by root (uid 0) while the project folder is not.
- `fix:stack-file-owner`: `check --fix` gives each one to the project folder's owner
  and group, even when its content needs no change, before any other repair. It
  changes nothing else. It runs only when Composer runs as root (through
  `./start.sh`, or the resident executor), never follows a link (`lchown`; a link
  itself is skipped), leaves another user's file alone, and reports and skips a
  file with more than one hard link, as [app permissions](app-permissions.md) does.
  A link anywhere between the project folder and the file (a linked `.proxy`, say)
  is not followed either.
- After a confirmed `check --fix`, the same repair runs once more over what the run
  itself created as root in Composer's folders (the app-permissions walk writes its
  manifest from a container of its own), so the next `check` finds nothing.
- The Operations card's preview lists these files under `stack-file-owner`, so an
  apply changes no owner the preview did not show.

What it looks at: the Compose files (the active ones, `compose.dev.yml` and their
`.yaml` and `docker-compose` spellings), `.composer-image`, `.composer-channel`, the
wrappers, the secrets file, the proxy configs and the folders that hold them
(`.proxy`, `.nginx`, `secrets`, `.secrets`, `.xclude`), and every entry in the folders
Composer fills itself: `.xclude/composer-check`, `.xclude/dlux-agent-bootstrap`,
`.xclude/composer-deploy` and `.proxy/maintenance`.

### Upgrading from 1.11.0

On a server pinned to 1.11.0, `./start.sh update self` runs the Composer that is
pinned (1.11.0) to resolve and write the new pin, so that one write still leaves
`compose.yml`, `.composer-image` and its archive owned by root. `./start.sh agent update`
does the same through the 1.11.0 `composer-executor`. The `./start.sh check --fix`
after the update runs 1.11.2 and gives them back; nothing has to be changed by hand.
Run it before a pipeline next copies files in.

## Testing

`tests/test_stack_file_owner.py` holds the rule's tests. `RootMatrixTests` need root
and a filesystem with real owners (Docker Desktop's bind mounts on macOS report the
host user for every file). Run them in the Composer image on a Linux volume:

```bash
docker volume create composer-stack-matrix
docker run --rm --user 0 --network none -v "$PWD":/src:ro -v composer-stack-matrix:/stack \
  -e COMPOSER_TEST_STACK_ROOT=/stack -e PYTHONPATH=/src -w /src \
  --entrypoint python debeski/composer:latest -m unittest tests.test_stack_file_owner -v
```
