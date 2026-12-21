import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import agent_installer as installer

COMPOSE = (Path(__file__).resolve().parent / "fixtures" / "schema-4" / "compose.yml").read_text(encoding="utf-8")


class HiddenSecretsTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        (self.root / "compose.yml").write_text(COMPOSE, encoding="utf-8")

    def diff(self):
        with patch.object(installer, "_dlux_readiness_warning", return_value=("", False)):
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

    def test_an_unfamiliar_volume_list_is_left_alone(self):
        for changed in (
            COMPOSE.replace('"${PWD}:${PWD}:ro"', '"/srv/app:/srv/app:ro"'),
            COMPOSE.replace("  composer-executor:\n", "  other-executor:\n"),
        ):
            self.assertEqual(installer._hide_agent_secrets(changed), changed)


if __name__ == "__main__":
    unittest.main()
