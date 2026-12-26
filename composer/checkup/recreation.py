"""Brings the running stack to the files the repairs wrote: the state before them, what changed, the recreate and the wait for health."""

from typing import Any, Dict, List, Optional, Tuple

from .. import stack_lifecycle
from ..failure_hints import failure_reason
from .findings import _result, FAIL, OK, WARN


class RecreationMixin:
    # --- After the repairs: the running stack follows the files ------------------

    def _resident_apply(self, args) -> bool:
        """True for an Operations panel apply, which runs inside the resident pair.

        The agent applies in-process on a stack without an executor
        (``resident_check``); the executor applies in a sibling container it starts
        with ``--resident-apply``. Neither may recreate the pair under itself.
        """
        return bool(getattr(self, "resident_check", False) or getattr(args, "resident_apply", False))

    def _lifecycle_baseline(self) -> Optional[Dict[str, Any]]:
        """What the stack runs before the repairs write anything, or None when Compose cannot say."""
        try:
            with self._deployment_environment():
                model = self.compose_config_json()
                containers = self._container_states() if model else []
        except Exception:
            return None
        if not model:
            return None
        return {
            "definitions": stack_lifecycle.definitions(model),
            "images": stack_lifecycle.images(model),
            "project": str(model.get("name") or ""),
            "containers": containers,
            "proxy_files": self._proxy_files(model),
        }

    def _finish_fix(self, args, baseline: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Bring the running stack to the files the repairs wrote.

        The resolved Compose model is compared with ``baseline`` one service at a
        time. A service the repairs dropped is stopped and removed (volumes kept).
        A running service whose definition changed, and a service the repairs
        added to a running stack, is recreated with its start-up steps and must
        become healthy and stay up for the settle window. composer-executor and
        composer-agent go last; an Operations panel apply runs inside them and
        leaves them to ``./start.sh``. ``--no-recreate`` changes the files only.
        """
        apply = stack_lifecycle.APPLY_COMMAND
        join = stack_lifecycle.join
        unreadable = (
            "Composer could not read the Compose configuration {when} the repairs, so it removed and recreated "
            f"nothing. Run '{apply}' to apply the changed files, and './start.sh restart' with the proxy's name when "
            "its own file changed."
        )
        # Nothing records what keeps running as before, so an Operations card has to hear it from this run.
        level = FAIL if self._resident_apply(args) else WARN
        if baseline is None:
            return [_result(level, "fix:recreate", unreadable.format(when="before")), *self._name_exposed(self._container_states())]
        entries: List[Dict[str, Any]] = []
        resident_services = set(stack_lifecycle.RESIDENT_SERVICES)
        with self._deployment_environment() as (secrets_ok, secrets_error):
            after = self.compose_config_json()
            if not after:
                return [_result(level, "fix:recreate", unreadable.format(when="after")),
                        *self._name_exposed(baseline.get("containers") or [])]
            diff = stack_lifecycle.changes(baseline["definitions"], stack_lifecycle.definitions(after))
            if diff["dropped"]:
                entries.append(self._remove_dropped(baseline.get("project") or str(after.get("name") or ""),
                                                    diff["dropped"]))
            rows = baseline.get("containers") or []
            live = {row["service"] for row in rows if row.get("state") in stack_lifecycle.LIVE_STATES}
            forced = set(getattr(self, "_fix_force_recreate", None) or ())
            changed = {name for name in diff["changed"] if name in live}
            # A development stack builds what it adds first ('./start.sh -d -b').
            added = set(diff["added"]) if live and not getattr(self, "dev_mode", False) else set()
            # A proxy whose file changed and whose definition did not only has to read it, unless its container cannot.
            stale = self._stale_proxies(baseline, after) & live
            outdated = {name for name in stale - changed if self._takes_its_file(name)[0] is False}
            outdated |= set(getattr(self, "_fix_outdated", None) or ()) & live
            targets = stack_lifecycle.ordered(changed | added | forced | outdated)
            reload = sorted(stale - set(targets))
            done = set(getattr(self, "_fix_restarted", None) or ()) & live
            if not (targets or done or reload):
                if (diff["changed"] or diff["added"]) and not live:
                    entries.append(_result(
                        OK, "fix:recreate",
                        f"Nothing of this stack is running, so nothing was recreated: '{apply}' starts it on the "
                        "changed files.",
                    ))
                self._retire_page(live)
                return entries
            pending: List[str] = []
            if getattr(args, "no_recreate", False):
                left = [name for name in targets if name not in forced]
                targets = [name for name in targets if name in forced]
                if left:
                    entries.append(_result(
                        WARN, "fix:recreate",
                        f"--no-recreate: {join(left)} keep running the definition they were created from. Run "
                        f"'{apply}' when you are ready: it recreates them on the changed files.",
                    ))
                    pending += left
                if reload:
                    entries.append(_result(
                        WARN, "fix:recreate",
                        f"--no-recreate: {join(reload)} keep{'s' if len(reload) == 1 else ''} running the configuration "
                        f"from before. Run './start.sh restart {' '.join(reload)}' when you are ready.",
                    ))
                    self._record_left(rows, reload, restart=True)
                    reload = []
            held = self._image_drift(
                [name for name in targets if name not in resident_services and name not in forced], baseline, after
            )
            if held:
                entries.append(_result(
                    WARN, "fix:recreate",
                    "Not recreated, so that check --fix does not deploy another image on the side: "
                    + "; ".join(f"{name}: {why}" for name, why in sorted(held.items()))
                    + f". Run '{apply}' to deploy it on purpose.",
                ))
                pending += sorted(held)
                targets = [name for name in targets if name not in held]
            if reload:
                restarted, _left, trouble = self._restart_proxies(reload)
                done |= set(restarted)
                if trouble:
                    entries.append(_result(FAIL, "fix:recreate", trouble))
                    self._record_left(rows, [name for name in reload if name not in restarted], restart=True)
            resident = [name for name in targets if name in resident_services]
            app = [name for name in targets if name not in resident_services]
            if (app or resident) and not secrets_ok:
                reason = (str(secrets_error or "").strip().splitlines() or ["they could not be read"])[0]
                entries.append(_result(
                    FAIL, "fix:recreate",
                    f"Refusing to recreate {join(app + resident)} without the deployment's secrets ({reason}): a "
                    f"container built without them would run on Compose defaults. Run '{apply}' once the secrets "
                    "file can be read.",
                ))
                pending += app + resident
                app, resident = [], []
            healthy = True
            done -= set(targets)
            if app or done:
                healthy, entry = self._recreate_and_wait(app, sorted(done), "fix:recreate")
                entries.append(entry)
                if not healthy and resident:
                    pending += resident
                    resident = []
            if resident and self._resident_apply(args):
                entries.append(_result(
                    WARN, "fix:recreate-resident",
                    f"{join(resident)} changed, and an Operations panel apply runs inside them, so it does not "
                    f"recreate them. Run '{apply}' on the server: it recreates them on the changed files.",
                ))
                pending += resident
            elif resident:
                entries.append(self._recreate_and_wait(resident, [], "fix:recreate-resident")[1])
            unchanged = set(pending) & (outdated - changed)
            self._record_left(rows, [name for name in pending if name not in unchanged])
            self._record_left(rows, unchanged, outdated=True)
            entries += self._name_exposed(rows, app if healthy else ())
            self._retire_page(live - set(app if healthy else ()))
        return entries

    def _recreate_and_wait(self, services: List[str], already: List[str], name: str) -> Tuple[bool, Dict[str, Any]]:
        """``(healthy, result)``: recreate ``services``, then wait for them and ``already``."""
        from ..health_monitor import settle_seconds

        join = stack_lifecycle.join
        waited = stack_lifecycle.ordered(set(services) | set(already))
        logs = f"./start.sh logs {' '.join(waited)}"
        if services:
            ok, out, err = self.recreate_containers(list(services))
            finish = getattr(self, "finish_progress_line", None)
            if finish is not None:
                finish()
            if not ok:
                detail = failure_reason(self.start_failure(out, err)).rstrip(".")
                return False, _result(
                    FAIL, name,
                    f"Could not recreate {join(services)}: {detail}. Read '{logs}', fix the cause, then run "
                    f"'{stack_lifecycle.APPLY_COMMAND}'.",
                )
        healthy, detail = self._wait_healthy(waited)
        if not healthy:
            reason = str(detail or "").strip().split("\n\n")[0][:1200]
            return False, _result(
                FAIL, name,
                f"Recreated {join(waited)}, but they did not stay healthy: {reason} Read '{logs}', fix the cause, "
                f"then run '{stack_lifecycle.APPLY_COMMAND}'.",
            )
        message = f"Recreated {join(services)} with their start-up steps" if services else ""
        if already:
            by_repair = f"{join(already)} restarted"
            message = f"{message} ({by_repair})" if message else by_repair[0].upper() + by_repair[1:]
        return True, _result(OK, name, f"{message}; healthy and up {settle_seconds():g} s.")

    def _wait_healthy(self, services: List[str]) -> Tuple[bool, str]:
        """``monitor_health()`` scoped to ``services``, without the deploy screen."""
        from ..constants import SERVICE_NOT_SEEN

        saved_services = list(getattr(self, "services", []) or [])
        saved_state = dict(getattr(self, "service_state", {}) or {})
        own_render = self.__dict__.get("render")
        self.services = list(services)
        self.service_state = {service: SERVICE_NOT_SEEN for service in services}
        self.render = lambda *args, **kwargs: None
        try:
            return self.monitor_health()
        finally:
            if own_render is None:
                self.__dict__.pop("render", None)
            else:
                self.render = own_render
            self.services = saved_services
            self.service_state = saved_state
            finish = getattr(self, "finish_progress_line", None)
            if finish is not None:
                finish()

    def _image_drift(self, services: List[str], baseline: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, str]:
        """``{service: why}`` for services whose image reference now names another image than they run.

        Recreating one would deploy that image (pulled or built, never deployed),
        which ``check --fix`` must not do on the side. A repair that changes the
        reference itself (a Composer pin) is meant to, so only an unchanged
        reference is compared. A service the repairs add (``worker``) has no
        container yet: it is compared through a running service on the same
        reference, so it is not started on an image the stack does not run. A
        container a repair already replaced is gone and says nothing.
        """
        before_images = baseline.get("images") or {}
        after_images = stack_lifecycle.images(after)
        ids = {
            row["service"]: row["id"] for row in baseline.get("containers") or []
            if row.get("id") and row.get("state") in stack_lifecycle.LIVE_STATES
        }
        unchanged = sorted(
            name for name in ids if after_images.get(name) and after_images.get(name) == before_images.get(name)
        )
        probes: Dict[str, List[str]] = {}
        for name in services:
            reference = after_images.get(name)
            if name in ids:
                if name in unchanged:
                    probes[name] = [name]
            elif reference and name not in before_images:
                probes[name] = [other for other in unchanged if after_images[other] == reference]
        # One at a time: a container that is gone fails the whole of a docker inspect.
        images: Dict[str, str] = {}
        for source in sorted({source for sources in probes.values() for source in sources}):
            ok, out, _err = self.run_command(
                ["docker", "inspect", "--format", "{{.Id}} {{.Image}}", ids[source]], timeout=20)
            running = dict(line.split(None, 1) for line in out.splitlines() if len(line.split()) == 2) if ok else {}
            images[source] = next(
                (value.strip() for cid, value in running.items()
                 if cid.startswith(ids[source]) or ids[source].startswith(cid)),
                "",
            )
        local: Dict[str, str] = {}
        held: Dict[str, str] = {}
        for name, sources in probes.items():
            source = next((other for other in sources if images[other]), None)
            if source is None:
                continue
            reference = after_images[name]
            if reference not in local:
                found, text, _ = self.run_command(["docker", "image", "inspect", "--format", "{{.Id}}", reference], timeout=15)
                local[reference] = text.strip() if found else ""
            if local[reference] and local[reference] != images[source]:
                runs = "the one it runs" if source == name else f"the one {source} runs"
                held[name] = f"{reference} now names another image than {runs}"
        return held
