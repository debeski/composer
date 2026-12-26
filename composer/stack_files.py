"""Who owns a deployment's stack files: the server, or the repository a pipeline deploys from.

Most servers own theirs: somebody runs ``./start.sh`` there, and ``check --fix``
repairs the files in place. Where a pipeline writes the project's files on each
deploy, such a repair lasts until the next one, restarts the same services every
time, and hides from the repository what it is missing. That deployment says so
with one line, ``repository``, in ``.composer-files`` beside ``.composer-channel``.

The file belongs in what the pipeline ships (a ``deploy/`` folder), not in the
project root: ``check --fix`` in a developer's checkout then still repairs the
files, and the developer commits the result. Without the file the owner is the
server, so no existing deployment changes.

With ``repository``, ``check --fix`` and the Operations card keep every repair of
the server itself (file owners, data access, leftover containers, Redis
recovery, the published maintenance page) and report a file repair as something
to change in the repository. A missing or wrong value is not a file repair: the
pipeline writes the secrets file from its own settings on every deploy, so that
advice names those settings (``advise``), never a commit. One exception stays, because a start needs it: the
resident block is pointed at ``.composer-image`` before ``up``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

FILENAME = ".composer-files"
SERVER, REPOSITORY = "server", "repository"
OWNERS = (SERVER, REPOSITORY)

#: What each file repair of ``check --fix`` is about, by its key in the repair plan.
REPAIRS: Dict[str, str] = {
    "legacy": "the resident Composer block (agent enable)",
    "needs_hardening": "the resident Composer block (executor enable)",
    "needs_agent_block_migration": "the resident Composer block",
    "needs_updater_migration": "DjangoLux's runtime commands",
    "needs_install": "the missing resident Composer block",
    "needs_init_containers": "the init containers",
    "needs_dev_override_migration": "compose.dev.yml",
    "needs_post_start_migration": "the post-start label",
    "needs_restart_labels": "the restart labels",
    "needs_worker": "the worker service (stack schema 5)",
    "retire_celery": "the unused celery service",
    "stale_wrappers": "start.sh and start.ps1",
    "maintenance_legacy": "the maintenance page (stack schema 3)",
    "obsolete": "services DjangoLux no longer has",
    "proxy_routes": "old proxy routes",
    "media_exposed": "private stored files (stack schema 4)",
    "media_headers": "the headers of stored files",
    "send_files": "downloads sent by the proxy (stack schema 6)",
    "front_proxy_files": "DLUX_FRONT_PROXY",
    "relay_env_files": "the mail relay's settings",
    "update_policy_files": "DLUX_UPDATE_POLICY",
    "admin_pass_files": "ADMIN_PASS",
    "dlux_key_files": "DLUX_KEY",
    "signin_env_files": "the Google and Apple sign-in values",
    "https_files": "CADDY_HTTPS and CADDY_BIND",
    "celery_env_files": "leftover Celery settings",
    "redis_files": "the redis command",
    "stamp_repair": "stack schema stamps that disagree",
}
#: Findings whose repair writes a stack file; the rest are about the server itself.
FINDINGS = frozenset({
    "admin-pass-default", "celery", "dlux-key", "docker-proxy", "front-proxy", "https", "maintenance-page",
    "proxy-routes", "redis-persistence", "registry-login", "relay-env", "removed-services", "resident-commands", "scaffold-drift",
    "send-files", "signin-env", "site-closed", "stack-schema", "stored-files", "task-worker", "topology", "update-policy",
})
#: Of those, the ones that can also ask for a change by hand in a proxy file.
PROXY_FINDINGS = frozenset({"proxy-routes", "send-files", "stored-files"})
THERE_TOO = (
    "Make that change in the repository too: it owns these files (.composer-files), and the next deploy writes its copy back."
)
#: The same, where the bare name would read as "commit the value".
IN_THE_FILES: Dict[str, str] = {
    "relay_env_files": "the lines that pass the mail relay's settings",
    "update_policy_files": "the lines that pass DLUX_UPDATE_POLICY",
    "admin_pass_files": "the published default for ADMIN_PASS",
    "front_proxy_files": "the lines that read DLUX_FRONT_PROXY",
    "dlux_key_files": "the lines that pass DLUX_KEY",
    "signin_env_files": "the lines that pass the Google and Apple sign-in values",
    "https_files": "the lines that read CADDY_HTTPS and CADDY_BIND",
}
NOT_HERE = "Change it in the repository, not here"
IN_THE_REPOSITORY = (
    f"{NOT_HERE}: run './start.sh check --fix' in a checkout of the project, commit what it "
    "changes (the deploy folder's copy too), and deploy."
)
#: Where a value lives when a pipeline writes the secrets file.
SETTINGS = "the settings the pipeline writes to this server"
NEXT_DEPLOY = (
    "the repository owns this server's stack files (.composer-files), so the next deploy writes its Composer version "
    "back; change it there too"
)


def read(project_dir=".") -> Tuple[str, str]:
    """``(owner, problem)``. A file that is there and says neither word is named in ``problem`` and counts as
    ``repository``: somebody meant to say something, and that way nothing here is written."""
    path = Path(project_dir) / FILENAME
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return SERVER, ""
    except (OSError, ValueError) as exc:
        return REPOSITORY, f"{FILENAME} cannot be read ({exc}), so no stack file is changed here"
    if text.lower() in OWNERS:
        return text.lower(), ""
    shown = text.splitlines()[0][:40] if text else ""
    return REPOSITORY, (
        f"{FILENAME} says '{shown}'; it must say {SERVER} or {REPOSITORY}, and until it does no stack file is changed here"
    )


def in_repository(project_dir=".") -> bool:
    return read(project_dir)[0] == REPOSITORY


def describe(keys, *, repository: bool = False) -> str:
    words = {**REPAIRS, **IN_THE_FILES} if repository else REPAIRS
    return "; ".join(words.get(key, key) for key in keys)


def in_the_settings(change: str, *, what: str = "value") -> Dict[str, str]:
    """``fix`` and ``manual`` for a value the pipeline has to bring; ``change`` says what to do in ``SETTINGS``."""
    return {
        "fix": f"{change[0].upper()}{change[1:]}, then deploy. Never commit the {what}, and do not change it on this "
        "server: the next deploy would undo that.",
        "manual": f"{change}, then deploy",
    }


def advise(server: Mapping[str, str], change: str, *, what: str = "value") -> Dict[str, str]:
    """``server`` where the server owns its files, else the same step in the pipeline's settings."""
    return in_the_settings(change, what=what) if in_repository(".") else dict(server)


def set_dlux_key() -> Dict[str, str]:
    return in_the_settings(
        f"add DLUX_KEY (at least 32 random characters) to {SETTINGS}, keep a copy outside the server")


def redirect(results: List[Dict[str, Any]]) -> None:
    """Point each file finding's advice at the repository, in place. Advice that says so already is left alone. A step
    by hand in a proxy file stays: closing a hole on the server must not wait for a deploy."""
    for result in results:
        name = str(result.get("name") or "")
        if result.get("level") == "ok" or not (name in FINDINGS or name.startswith("wrapper:")):
            continue
        fix, manual = str(result.get("fix") or ""), str(result.get("manual") or "")
        if fix.startswith(NOT_HERE):
            continue
        by_hand = manual if name in PROXY_FINDINGS else ""
        if "check --fix" in fix:
            result["fix"] = f"{IN_THE_REPOSITORY} Also {by_hand}. {THERE_TOO}" if by_hand else IN_THE_REPOSITORY
            result["manual"] = f"{by_hand}; then the same in the repository" if by_hand else "in the repository, then deploy"
        elif name in PROXY_FINDINGS and fix:
            result["fix"] = f"{fix} {THERE_TOO}"
            if by_hand:
                result["manual"] = f"{by_hand}; then the same in the repository"


def for_the_repository(repair: Mapping[str, Any], also: str = "") -> Dict[str, Any]:
    """An Operations preview entry whose file change belongs in the repository: the diff stays, no file is written.

    ``also``: what the pipeline's settings lack besides."""
    if not repair.get("files"):
        return dict(repair)
    note = f"In the repository: {', '.join(repair['files'])}. {IN_THE_REPOSITORY}"
    return {**repair, "files": [], "note": f"{note} {also}".rstrip()}
