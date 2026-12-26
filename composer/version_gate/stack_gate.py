"""Refuses or warns about an image that needs newer stack files, or a newer Composer, than this deployment has."""

from typing import Tuple


#: The newest schema a stack without ``worker`` can be on.
WITHOUT_WORKER = 4


class StackGateMixin:
    """The stack schema gate and the Composer floor."""

    def gate_enabled(self) -> bool:
        return bool(getattr(self, "active_version_file", None))

    def preflight_stack_gate(self) -> Tuple[bool, str]:
        """Stop a card or agent deploy of an image that needs newer stack files.

        A 1.15 app on a schema-4 stack (no ``worker``) took the 1.16 image from
        its Updates card: the 1.16 updater runs only in ``worker``, so nothing
        finished the update or lowered the maintenance flag.

        Refused only where the version gate is wired (``gate_enabled()``: the
        resident pair's image-update trigger and ``recovery_deploy``). A deploy
        from the host shell gets the same sentence as a deploy warning and
        proceeds: on an old stack the operator's way out is often to deploy the
        new image first and run ``check --fix`` after it, since the file steps
        need a newer running DjangoLux (E3b). ``agent update`` moves only the
        resident pair and is never gated. ``--force`` silences it.
        """
        message = self.stack_gate_finding() or self.composer_floor_finding()
        if not message:
            return True, ""
        if getattr(self, "force", False):
            return True, f"{message} --force was given — proceeding."
        if not self.gate_enabled() and getattr(self, "pre_check_mode", "off") != "off":
            # The check before the start judges it, after the repairs that may settle it.
            return True, ""
        if not self.gate_enabled():
            self.warn_operator(message)
            return True, message
        if (getattr(self, "gate_stack_schema", None) or {}).get("deployed") == 0:
            return False, message  # forced, it would close the site
        return False, f"{message}\n   Re-run with --force to update anyway."

    def warn_stack_gate(self) -> None:
        """The stack gate of a plain ``./start.sh``, which pulls nothing: a warning, never a refusal.

        Runs after the downgrade guard, which fetched a missing app image to read
        its labels. Development and build runs are skipped as they are there: the
        image they start is built from the source.
        """
        if any(getattr(self, name, False) for name in ("dev_mode", "build_images", "force")):
            return
        if getattr(self, "pre_check_mode", "off") != "off":
            return
        for message in (self.stack_gate_finding(), self.composer_floor_finding()):
            if message:
                self.warn_operator(message)

    def composer_floor_finding(self) -> str:
        """The sentence for an app image whose DjangoLux needs a newer Composer than this one, or "".

        An inline update is refused below the same floor (``dlux_release_source``). An
        image that does not say needs nothing.
        """
        from ..dlux_release_source import _version_at_least
        from ..version import read_composer_version

        self.gate_composer_floor = None
        target = getattr(self, "app_image_target", None)
        if target is None or getattr(self, "pin_resident", None) is not None:
            return ""
        image, _services = target()
        if not image:
            return ""
        found = self.image_requirements(image)
        requires = str(found.get("composer") or "")
        mine = read_composer_version()
        if not requires or _version_at_least(mine, requires):
            return ""
        self.gate_composer_floor = {"image": image, "required": requires, "running": mine}
        return (
            f"Composer gate ('{image}'): its DjangoLux {found.get('version') or ''} requires Composer {requires}; this is "
            f"Composer {mine}. Run ./start.sh update self and ./start.sh agent update on the server first, then update."
        )

    def stack_gate_finding(self) -> str:
        """The sentence for an image that needs newer stack files than this deployment has, or "".

        An unstamped stack is unknown, not old, with one exception: ``celery`` and no
        ``worker`` is older than schema 5 whatever else it is. The oldest stacks have no
        stamp, and an image from DjangoLux 1.16 on, taken from their Updates card, left them
        with nothing to finish the update and the site closed. ``gate_stack_schema`` says
        0 for those: the layout is known only that far.
        """
        from .. import old_dlux
        from ..stack_schema import deployment_schema

        self.gate_stack_schema = None
        if getattr(self, "pin_resident", None) is not None:
            return ""
        deployed = deployment_schema(".")
        if not deployed and not old_dlux.runs_celery_only(".", getattr(self, "active_compose_files", None) or ()):
            return ""
        for image in self.compose_config_images():
            needed = self.image_stack_schema(image)
            if not needed or needed <= (deployed or WITHOUT_WORKER):
                continue
            self.gate_stack_schema = {"image": image, "required": needed, "deployed": deployed or 0}
            if not deployed:
                return (
                    f"Stack gate ('{image}'): the DjangoLux in this image runs its tasks in a worker service, and this "
                    f"stack still has celery and no worker, so nothing would finish the update. To get there, "
                    f"{old_dlux.way_up('.', image_ready=True)}."
                )
            return (
                f"Stack gate ('{image}'): This image needs stack schema {needed}; this "
                f"deployment's stack files are schema {deployed}. Run ./start.sh check --fix "
                f"on the server first, then update."
            )
        return ""
