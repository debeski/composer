import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import agent_installer as installer
from composer.launcher import DockerComposeLauncher
from tests import compose_model

COMPOSE = (Path(__file__).resolve().parent / "fixtures" / "schema-4" / "compose.yml").read_text(encoding="utf-8")


class HiddenSecretsTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        (self.root / "compose.yml").write_text(COMPOSE, encoding="utf-8")

    def diff(self):
        with patch.object(installer.guarded_apply, "_dlux_readiness_warning", return_value=("", False)):
            return installer.enable_executor(str(self.root), include_diff=True)

    def test_the_agent_stops_seeing_the_folder_and_the_executor_keeps_it(self):
        (self.root / ".secrets").mkdir()
        self.assertIn('target: "${PWD}/.secrets"', self.diff()["diff"])
        text = installer._hide_agent_secrets(COMPOSE)
        bodies = installer._block_bodies(text[text.index(installer.COMPOSER_AGENT_START):])
        self.assertIn(installer.AGENT_SECRETS_MASK, bodies["composer-agent"])
        self.assertNotIn("type: tmpfs", bodies["composer-executor"])
        self.assertIn('- "${PWD}:${PWD}:ro"\n      # The agent never needs', bodies["composer-agent"])

    def test_it_is_added_once(self):
        once = installer._hide_agent_secrets(COMPOSE)
        self.assertEqual(installer._hide_agent_secrets(once), once)

    def test_a_project_without_the_folder_is_left_alone(self):
        # Docker cannot create the mount point inside the read-only project mount.
        self.assertNotIn(".secrets\"", str(self.diff().get("diff", "")))

    def test_every_place_a_secrets_file_is_read_from_is_covered(self):
        (self.root / ".secrets").mkdir()
        (self.root / "secrets").mkdir()
        (self.root / ".env").write_text("A=1\n", encoding="utf-8")
        text = installer._hide_agent_secrets(COMPOSE, installer._maskable(self.root))
        agent = installer._block_bodies(text[text.index(installer.COMPOSER_AGENT_START):])["composer-agent"]
        self.assertIn('- "${PWD}:${PWD}:ro"\n' + "".join(installer.AGENT_MASKS.values()), agent)
        self.assertEqual(installer._hide_agent_secrets(text, installer._maskable(self.root)), text)
        self.assertEqual(text.count("/dev/null"), 1, "only the agent")

    def test_a_link_is_covered_where_it_leads(self):
        (self.root / ".secrets").mkdir()
        (self.root / ".secrets" / ".env").write_text("A=1\n", encoding="utf-8")
        (self.root / ".env").symlink_to(".secrets/.env")
        self.assertEqual(installer._maskable(self.root), [".secrets"])
        (self.root / "secrets").symlink_to(tempfile.gettempdir())
        self.assertEqual(installer._maskable(self.root), [".secrets"], "outside the project the agent sees nothing")

    def test_a_cover_whose_place_is_gone_is_taken_off(self):
        text = installer._hide_agent_secrets(COMPOSE, list(installer.AGENT_MASKS))
        (self.root / "compose.yml").write_text(text, encoding="utf-8")
        (self.root / ".secrets").mkdir()
        runner = compose_model.docker
        outcome = installer.drop_stale_masks(self.root, ["compose.yml"], apply=True, environment={}, command_runner=runner)
        self.assertEqual((outcome["applied"], outcome["files"]), (True, ["compose.yml"]))
        self.assertEqual((self.root / "compose.yml").read_text(encoding="utf-8"),
                         installer._hide_agent_secrets(COMPOSE))
        self.assertEqual(installer.drop_stale_masks(self.root, ["compose.yml"])["files"], [])

    def test_check_names_what_the_agent_can_read(self):
        project = {"type": "bind", "source": "/srv/app", "target": str(self.root), "read_only": True}
        hidden = [{"type": "tmpfs", "target": f"{self.root}/.secrets"}]
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "composer-agent", "composer-executor"]

        def level(*mounts):
            model = {"services": {"composer-agent": {"volumes": [project, *mounts]}}}
            previous = os.getcwd()
            os.chdir(self.root)
            try:
                with patch.object(launcher, "compose_config_json", return_value=model):
                    return launcher._check_topology()
            finally:
                os.chdir(previous)

        (self.root / ".secrets").mkdir()
        (self.root / ".secrets" / ".env").write_text("A=1\n", encoding="utf-8")
        self.assertIn(".secrets/.env", level()["message"])
        self.assertEqual(level(*hidden)["level"], "ok")
        (self.root / ".env").write_text("A=1\n", encoding="utf-8")
        found = level(*hidden)
        self.assertEqual(found["level"], "warn")
        self.assertIn("can read .env.", found["message"])
        self.assertEqual(level(*hidden, {"type": "bind", "source": "/dev/null", "target": f"{self.root}/.env"})["level"], "ok")

    def test_a_link_is_readable_only_when_what_it_leads_to_is(self):
        project = {"type": "bind", "source": str(self.root), "target": str(self.root)}

        def readable(*covers):
            mounts = [{"type": "tmpfs", "target": f"{self.root}/{place}"} for place in covers]
            model = {"services": {"composer-agent": {"volumes": [project, *mounts]}}}
            return installer.readable_secrets(model, self.root)

        (self.root / ".secrets").mkdir()
        (self.root / ".secrets" / ".env").write_text("A=1\n", encoding="utf-8")
        (self.root / ".env").symlink_to(".secrets/.env")
        self.assertEqual(readable(".secrets"), [])
        self.assertEqual(readable(), [".env", ".secrets/.env"])
        (self.root / ".env").unlink()

        (self.root / "private").mkdir()
        (self.root / "private" / ".env").write_text("A=1\n", encoding="utf-8")
        (self.root / "secrets").symlink_to("private")
        self.assertEqual(readable(".secrets", "secrets"), [], "a cover on a link lies on what it leads to")
        self.assertEqual(readable(".secrets"), ["secrets/.env"])

        with tempfile.TemporaryDirectory() as elsewhere:
            (Path(elsewhere) / "env").write_text("A=1\n", encoding="utf-8")
            (self.root / ".env").symlink_to(Path(elsewhere) / "env")
            self.assertEqual(readable(".secrets", "secrets"), [], "the agent has no mount that holds it")

    def test_an_unfamiliar_volume_list_is_left_alone(self):
        for changed in (
            COMPOSE.replace('"${PWD}:${PWD}:ro"', '"/srv/app:/srv/app:ro"'),
            COMPOSE.replace("  composer-executor:\n", "  other-executor:\n"),
        ):
            self.assertEqual(installer._hide_agent_secrets(changed), changed)


if __name__ == "__main__":
    unittest.main()
