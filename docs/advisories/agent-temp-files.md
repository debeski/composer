# Advisory: update checks fill the agent container's disk

| | |
| :--- | :--- |
| **Affected** | Composer 1.3.7 to 1.12.5, stable and beta, on any server running `composer-agent` |
| **Fixed in** | 1.12.6 (first in the beta 1.12.6b1) |
| **Kind** | disk use; no data is exposed or lost, unless the disk fills up |
| **Date** | 2026-12-18 |

## What happens

Every update check downloads the newest DjangoLux wheel (about 4 MB) into a new
`/tmp/composer-dlux-check-*` folder inside the `composer-agent` container, and the
folder is never removed.

At the default check every 15 minutes that is about **0.4 GB a day** for each agent. A
shorter interval chosen in DjangoLux grows faster: three times as fast at 5 minutes.
One agent held 8.9 GB after 23 days. `composer-executor` is not affected.

## See it on a server

In the project folder, find the agent container's name:

```bash
docker compose ps composer-agent
```

Count the folders, then read their size (both only read):

```bash
docker exec <agent-container> find /tmp -maxdepth 1 -type d -name 'composer-dlux-check-*' | wc -l
```

```bash
docker exec <agent-container> du -sh /tmp
```

## If you cannot update yet

The folders hold only a downloaded DjangoLux wheel and sit in the container's own
layer. Replacing the container clears them. **Restarting it does not.**

Only do this when the disk needs the space: the folders start to build up again.
`./start.sh` is a normal deploy, so it also applies any other change waiting in the
project folder.

1. `docker stop <agent-container>`
2. `docker rm <agent-container>` (without `-v`, so volumes are kept)
3. `./start.sh`, which creates the agent again with the deployment's secrets

Do not use a plain `docker compose up --force-recreate`: it does not load the secrets
the way Composer does.

## The fix

Once 1.12.6 is on your channel, in the project folder:

1. `./start.sh update self`, which moves Composer to the fixed release
2. `./start.sh check --fix`

The check reports the leftovers as
[`agent-temp-files`](../check.md#agent-temp-files) and recreates `composer-executor`
and `composer-agent` on the fixed release. That clears the folders and stops new ones.
Run it on the server: the Operations card cannot recreate the pair it runs in.
