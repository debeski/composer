# Composer documentation

Start with the [README](../README.md) for what Composer is and a quick start.

## Using Composer

- [Commands](commands.md): every command and flag, the confirmation guard, and closing the terminal mid-run.
- [Deploying](deploying.md): the wrappers and their versioning, secrets, post-start tasks and the migrator contract, deploy status, how a run behaves.
- [Manual first-deploy setup](first-deploy.md): `--skip-config`, leaving DjangoLux's setup wizard available.
- [Updates and channels](updates.md): image updates and the version gate, updating Composer, inline DjangoLux updates and rollback, image availability, release manifests, both release channels.
- [`composer check`](check.md): what `check` and `check --fix` do, and one entry per finding.

## The stack

- [How Composer writes a stack's files](stack-files.md): one in-place rewrite for every stack file, the wrappers and the secrets file by rename, owners of new files and archives, giving back files 1.11.0 left root-owned.
- [Stack migrations](stack-migrations.md): stack schema stamps, each schema step, topology migrations, retired wiring `check --fix` normalizes.
- [The generated proxy](proxy.md): stored files, cross-site requests (Fetch Metadata), trusted front proxies.
- [Maintenance page](maintenance-page.md): the bundled page, a project's own page, the schema-3 migration.
- [App data permissions](app-permissions.md): non-root DjangoLux images, the group-access grant and how to undo it.
- [Private registry login](private-registry.md): reading and pulling a private `WEB_IMAGE`.
- [SMTP relay settings](smtp-relay-settings.md): what the Email step sees, the relay's certificate check, the relay's version.

## The resident pair

- [The resident pair](resident-pair.md): `composer-agent` and `composer-executor` at runtime, `agent watch`, lifecycle commands.
- [Executor hardening](executor-hardening.md): the security model: who holds Docker authority, the socket operations, the agent's reads, capabilities.
- [Agent Protocol v1](agent-protocol-v1.md): the state files DjangoLux and the agent exchange, the Operations card's operations, the control-plane protocol.
- [The egress relay](relay.md): named outbound operations the application asks the agent to make, and sealed secrets.

## Advisories

- [Update checks fill the agent container's disk](advisories/agent-temp-files.md): Composer 1.3.7 to 1.12.5.

## Maintaining Composer

- [The code](code-map.md): which file to open, and the rules that keep the modules apart.
- [Releasing](RELEASING.md): cutting a release, stable and beta channels, CI.
- [CHANGELOG](../CHANGELOG.md): what changed in each release.
