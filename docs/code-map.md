# The code

Where things are in `composer/`, and the rules that keep them findable. The first line of each
file says what it is for; this page says which file to open.

## Rules

- **One job per module**, said in its docstring, under a plain name. About 300 lines is the size to
  aim for; a coherent piece may be longer. No `utils`, `helpers` or `common`.
- **A package is entered through its front door.** Code outside `composer/checkup/` imports from
  `composer.checkup`, never from a module inside it. `__init__.py` holds the re-exports, the module's
  history and reasons in its docstring, and the class composed from the pieces where there is one.
- **Imports go one way.** No cycle between modules when they load. Inside a package, imports inside
  functions count too, and no module imports its own package.
- **An import inside a function is there on purpose**: it breaks a cycle between two packages, or
  lets a test replace the name. Leave it, or replace it with `from . import module` and
  `module.name` at the call.
- **A class made of pieces** (`DockerComposeLauncher`, `CheckupMixin`, `ComposerAgent`,
  `WatchRuntime`): each piece is a mixin in its own module. The pieces share `self`, so no two may
  define the same name.
- **A test replaces a name where it is looked up**, which is the module inside the package:
  `composer.checkup.fix_plan.wrappers`, not `composer.checkup.wrappers`.
- **Scripts that run in another container** (`python -c`, `sh -c`) are text constants with only the
  standard library. They never import `composer`.

`tests/test_import_graph.py` holds the ones a machine can check.

## Running a command

| Open | For |
| --- | --- |
| `main`, `version` | The entry point, and which Composer this is |
| `cli/` | The options of each command |
| `launcher/` | `routing`: which command this is. `pipeline`: stop, restart and deploy, phase by phase. `pipeline_settings`: arguments to settings. `composer_pin`, `resident_hold`: which Composer the resident pair runs, and keeping a deploy from moving it. `before_up`: what is tidied before `up` |
| `docker_compose_manager/`, `service_selection` | Everything asked of `docker compose`, and the lists of services a command names |
| `pre_check`, `post_check` | The checks around a deploy |
| `downgrade_guard/`, `version_gate/` | Refusing an image older than the data, or one the stack files are too old for |
| `secrets_manager`, `config`, `env_file` | The secrets file and the variables the Compose files need |
| `health_monitor`, `post_start_hooks`, `failure_hints` | After `up`: waiting for health, the post-start command, naming the cause of a failure |
| `rendering`, `progress`, `output_utils`, `status_writer`, `public_text`, `package_report` | The screen, the console log and the status file, what either may say to anyone, with the steps and the result of a DjangoLux update |
| `check_lock`, `session`, `subprocess_runner`, `container_names`, `constants` | One operation at a time, surviving a closed terminal, running commands, the names of the containers Composer starts, the words they share |

## `check` and `check --fix`

`checkup/` is one class in pieces. To follow a run, read these in order:

1. `check_run`: the lock, the run, the report, the exit code.
2. `diagnosis`: the list of findings in the order of the report, and the list read again after a
   repair. **A new finding goes into both.**
3. `fix_plan`, with `layout_plan`, `proxy_plan` and `setting_plan`: what `--fix` would do, read-only.
4. `apply_fixes`: the confirmation and the repairs in their one order. Each repair is a pair of
   methods, `_explain_…` (what the operator reads) and `_apply_…` (what is done), side by side in
   `server_repairs`, `proxy_repairs`, `setting_repairs`, `layout_repairs` or `schema_repairs`.
5. `recreation`, `proxy_reload`, `unfinished_work` and `lifecycle_forecast`: bringing the running stack to the files, and saying so
   beforehand.

The other modules each hold the findings of one topic (`stored_files`, `redis_data`,
`composer_channel`, …). The rewrite of a file is never in `checkup/`: it is in the module of its
subject, below.

## The stack's files

| Open | For |
| --- | --- |
| `file_acl` | The access list (`setfacl`) of the secrets file: who it lets in, and carrying them to a rewritten file |
| `safe_files/`, `stack_owner`, `stack_files` | How a file is written, who owns it, and whether this server may write it |
| `stack_schema`, `stack_layout`, `stack_lifecycle` | Schema stamps, the schema the files really meet, what a change does to the running stack |
| `stack_cleanup/`, `orphan_containers`, `compose_edit`, `yaml_faults` | Editing Compose text, checking the candidate, removing retired services and their containers |
| `agent_installer/` | The resident pair's block, init containers, labels, the pinned Composer image |
| `worker_migration/` | Stack schema 5: `worker`, and `celery`'s removal |
| `media_migration/`, `send_files`, `maintenance_migration`, `proxy_cleanup`, `proxy_syntax`, `fetch_metadata` | The proxy file: stored files, the maintenance page, retired routes |
| `front_proxy/`, `edge/` | Trusted front proxies; HTTPS and the address Caddy listens on |
| `relay_env/`, `redis_persistence/`, `dlux_key_env`, `signin_env`, `admin_pass_env`, `celery_env`, `update_policy_env` | One setting each: from the secrets file to the services that read it |
| `file_check` | `check --files`: a folder judged without Docker |
| `django_advisories` | The Django releases with known security holes |
| `guidance/`, `confirmation` | Questions to the operator and the summary after a repair |
| `wrappers`, `channel_config`, `image_pin/` | `start.sh` and `start.ps1`, the Composer channel, the signed digest a stack is pinned to |
| `app_permissions/` | The app user's access to its data |

## DjangoLux releases

| Open | For |
| --- | --- |
| `dlux_release_source/` | PyPI: the index, the choice, the attestation, the wheel, its manifest |
| `dlux_runtime/`, `dlux_runtime_access` | The runtime volume, and reaching it |
| `dlux_package_update/`, `dlux_package_stage`, `dlux_snapshot` | Applying and rolling back a release |
| `dlux_package_cli/`, `dlux_upgrade_path/`, `old_dlux`, `dlux_channel` | The `dlux` commands, the release to step over, the way up from before 1.16, the channel |
| `versions` | Comparing versions. Nothing else compares them |

## The resident pair

| Open | For |
| --- | --- |
| `agent/`, `agent_store`, `agent_protocol`, `control_client` | `composer-agent`: its loop, its outbox, the control plane |
| `watcher/`, `request_files`, `agent_temp`, `agent_check_publication` | Requests DjangoLux leaves on the runtime volume, and update checks |
| `volume_files/` | Every path on the runtime volume: which paths those are (`roots`), opened step by step (`folders`), written and removed (`files`), moved (`moving`) by an open folder; what is refused (`refusals`) |
| `executor`, `executor_client`, `executor_protocol`, `executor_ops/` | The socket between the two, and what `composer-executor` does for the agent |
| `result_size` | Shortening an operation's result until the socket and DjangoLux take it |
| `ops/` | The Operations card: preview, repair, services, logs |
| `relay/`, `relay_cli` | The egress relay |
| `registry/`, `registry_login`, `update_policy`, `maintenance_page`, `maintenance_cli` | Image registries, the update policy, the published page |

## Releasing Composer

`release_tag` turns a tag into a publication decision. The release workflow runs it as
`python -m composer.release_tag`, so it stays where it is.

## Coming from before the split

Composer 1.14 cut 29 modules into packages. `git log --follow` and `git blame -C -C` find the older
history of a line. A fix made on a 1.13 branch does not merge into a cut module: git sees a deleted
file and brings the old one back beside the package, where Python ignores it (a test fails on that).
Make the change in the module that holds the function now, and drop the old file.
