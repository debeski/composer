"""Would the running proxy start again on its file as it is now? Asked before a restart, which a wrong answer makes an outage."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer.checkup import proxy_reload
from composer.launcher import DockerComposeLauncher


class TakesItsFileTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.file = self.root / ".proxy" / "Caddyfile"
        self.file.parent.mkdir()
        self.file.write_text("one")
        self.said = (True, "", "")
        self.runs = []
        self.mounts = [self.mount(self.file, "/etc/caddy/Caddyfile")]
        self.host = {"ExtraHosts": ["api:10.0.0.9"]}
        self.launcher = DockerComposeLauncher()

    @staticmethod
    def mount(source, target, **over):
        return {"Type": "bind", "Source": str(source), "Destination": target, "RW": False, **over}

    def ask(self, ids="c1", model=None):
        container = {"Image": "sha256:old", "Mounts": self.mounts, "HostConfig": self.host,
                     "Config": {"Env": ["SHOP=secret=1", "PATH=/bin"], "User": "", "Entrypoint": None}}
        model = model or {"name": "demo", "services": {"web": {}, "caddy": {"image": "caddy:new", "environment": {"NEW": "1"}}}}

        def run(argv, timeout=None, env=None):
            if argv[:2] == ["docker", "inspect"]:
                return True, json.dumps([container]), ""
            self.runs.append((argv, env))
            return self.said

        with patch.object(self.launcher, "run_command", side_effect=run), \
                patch.object(self.launcher, "compose_config_json", return_value=model), \
                patch.object(self.launcher, "run_docker_compose", return_value=(True, ids, "")):
            return self.launcher._takes_its_file("caddy")

    def test_it_is_tried_with_what_the_container_has(self):
        self.assertEqual(self.ask(), (True, ""))
        [(argv, env)] = self.runs
        self.assertIn("sha256:old", argv)
        self.assertNotIn("caddy:new", argv)
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        self.assertIn(f"{self.file}:/etc/caddy/Caddyfile:ro", argv)
        self.assertIn("api:127.0.0.1", argv)
        self.assertEqual(env["SHOP"], "secret=1")
        self.assertFalse([part for part in argv if "secret" in part], "a value on the command line")
        self.assertNotIn("NEW", argv, "a variable nobody deployed yet")

    def test_it_is_tried_under_the_limits_of_the_container(self):
        """On a writable root the trial made the log file that the running container could not make."""
        self.host.update({"ReadonlyRootfs": True, "Tmpfs": {"/tmp": "size=1m", "/run": ""}, "CapDrop": ["ALL"],
                          "CapAdd": ["NET_BIND_SERVICE"], "SecurityOpt": ["no-new-privileges:true"]})
        self.mounts += [{"Type": "volume", "Name": "demo_data", "Destination": "/data", "RW": True},
                        {"Type": "volume", "Name": "demo_page", "Destination": "/page", "RW": False}]
        self.ask()
        [(argv, _env)] = self.runs
        text = " ".join(argv)
        for part in ("--read-only", "--tmpfs /tmp:size=1m", "--tmpfs /run", "--tmpfs /data", "--cap-drop ALL",
                     "--cap-add NET_BIND_SERVICE", "--security-opt no-new-privileges:true",
                     "--mount type=volume,source=demo_page,target=/page,readonly"):
            self.assertIn(part, text)
        self.assertNotIn("demo_data", text, "the trial writes to nothing of the stack's")
        self.assertLess(argv.index("--read-only"), argv.index("sha256:old"))

    def test_a_mount_only_docker_can_see_is_there_too(self):
        """Certificates outside the project: Composer's own container does not see that folder."""
        self.mounts.append(self.mount("/etc/letsencrypt-not-here", "/certs"))
        self.ask()
        self.assertIn("type=bind,source=/etc/letsencrypt-not-here,target=/certs,readonly", self.runs[0][0])

    def test_the_answers(self):
        for said, expected in (
            ((False, "", "Error: File to import not found: extra/shop.caddy"), False),
            ((False, "", "docker: Error response from daemon: no space left on device"), None),
            ((False, "", "Command timed out after 60 s"), None),
            ((False, "", ""), None),
        ):
            with self.subTest(said=said):
                self.launcher._fix_judged = {}
                self.said = said
                self.assertIs(self.ask()[0], expected)

    def test_each_container_is_asked_once_for_each_content(self):
        self.ask("c1\nc2")
        self.ask("c1\nc2")
        self.assertEqual(len(self.runs), 2)
        self.file.write_text("two")
        self.ask("c1\nc2")
        self.assertEqual(len(self.runs), 4)

    def test_a_mount_that_is_gone_or_a_file_it_does_not_see(self):
        self.mounts = [self.mount(self.file, "/etc/caddy/Caddyfile"), self.mount(self.root / "gone.html", "/x")]
        self.assertIs(self.ask()[0], False)
        self.launcher._fix_judged = {}
        self.mounts = [self.mount(self.root / "other", "/x")]
        (self.root / "other").touch()
        self.assertIs(self.ask()[0], False)
        self.assertEqual(self.runs, [])

    def test_where_a_container_sees_the_file(self):
        folder = [{"source": str(self.file.parent), "target": "/etc/caddy"}]
        self.assertEqual(proxy_reload.mounted_at(self.file, folder, None), "/etc/caddy/Caddyfile")
        # Docker on Windows names the source its own way: the Compose files say which mount it is.
        elsewhere = [{"source": "/run/desktop/mnt/host/c/shop/Caddyfile", "target": "/etc/caddy/Caddyfile"}]
        spec = {"volumes": [{"type": "bind", "source": str(self.file), "target": "/etc/caddy/Caddyfile"}]}
        self.assertEqual(proxy_reload.mounted_at(self.file, elsewhere, spec), "/etc/caddy/Caddyfile")
        self.assertEqual(proxy_reload.mounted_at(self.file, elsewhere, {}), "")

    def test_docker_desktops_own_prefix(self):
        seen = proxy_reload.as_it_runs({"Image": "x", "Config": {}, "Mounts": [self.mount("/host_mnt/Users/a/f", "/f")]})
        self.assertEqual(seen["volumes"][0]["source"], "/Users/a/f")

    def test_no_container_is_no_answer(self):
        self.assertIsNone(self.ask(ids="")[0])


if __name__ == "__main__":
    unittest.main()
