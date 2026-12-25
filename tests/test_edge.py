import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from composer import edge, front_proxy, stack_files
from composer.checkup import FAIL, OK, WARN
from composer.launcher import DockerComposeLauncher

DLUX_CHECKOUT = Path(
    os.environ.get("DLUX_CHECKOUT") or Path(__file__).resolve().parents[3] / "pkg-django-lux" / "main"
)
DLUX_PROJECT = DLUX_CHECKOUT / "dlux" / "scaffold" / "templates" / "project"

CADDY = """# a proxy
{
\t# TLS handled elsewhere by default; never attempt ACME here.
\tauto_https off
\tservers {
\t\ttrusted_proxies static {$DLUX_FRONT_PROXY:private_ranges}
\t}
}

{$CADDY_SITE_ADDRESS::80} {
\treverse_proxy web:8000
}
"""
COMPOSE = """name: demo
services:
  caddy:
    image: caddy:latest
    ports:
      - target: 80
        published: "${CADDY_PORT:-${NGINX_PORT:-80}}"
        protocol: tcp
    environment:
      CADDY_SITE_ADDRESS: "${CADDY_SITE_ADDRESS:-:80}"
      DLUX_FRONT_PROXY: "${DLUX_FRONT_PROXY-private_ranges}"
    volumes:
      - ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data

  web:
    image: app:1
volumes:
  caddy_data:
"""
ON = {"CADDY_HTTPS": "on", "CADDY_SITE_ADDRESS": "app.example.com", "BASE_URL": "https://app.example.com"}


class ChoiceTests(unittest.TestCase):
    def test_nothing_is_wanted_by_default(self):
        for environment in ({}, {"CADDY_HTTPS": "off", "CADDY_BIND": "", "CADDY_SITE_ADDRESS": ":80"}):
            choice = edge.read(environment)
            self.assertEqual((choice["wanted"], choice["problems"]), (False, []))

    def test_https_needs_a_hostname(self):
        for site in (":80", "", "http://app.example.com", "app.example.com:8443", "192.0.2.4", "localhost"):
            with self.subTest(site):
                self.assertTrue(edge.read({**ON, "CADDY_SITE_ADDRESS": site})["problems"])
        for site in ("app.example.com", "app.example.com, other.example.org", "https://app.example.com", "app.office.test"):
            with self.subTest(site):
                self.assertEqual(edge.read({**ON, "CADDY_SITE_ADDRESS": site})["problems"], [])

    def test_a_private_certificate_takes_an_address_or_a_short_name(self):
        for site in ("192.0.2.4", "[2001:db8::4]", "archive", "localhost", "archive, archive.office.test"):
            with self.subTest(site):
                self.assertEqual(edge.read({"CADDY_HTTPS": "internal", "CADDY_SITE_ADDRESS": site})["problems"], [])
                self.assertTrue(edge.read({"CADDY_HTTPS": "on", "CADDY_SITE_ADDRESS": site})["problems"])
        for site in ("", ":80", "http://archive", "archive:8443", "192.0.2.999"):
            with self.subTest(site):
                self.assertTrue(edge.read({"CADDY_HTTPS": "internal", "CADDY_SITE_ADDRESS": site})["problems"])
        self.assertTrue(edge.read({"CADDY_HTTPS": "on", "CADDY_SITE_ADDRESS": "192.0.2.44"})["problems"])

    def test_a_value_in_quotes_says_so(self):
        for environment in ({"CADDY_HTTPS": '"on"'}, {"CADDY_BIND": "'127.0.0.1'"}):
            self.assertIn("in quotes", edge.read(environment)["problems"][0])

    def test_a_wrong_switch_or_address_is_named(self):
        for environment in ({"CADDY_HTTPS": "yes"}, {"CADDY_HTTPS": '"on"'}, {"CADDY_BIND": "::1"}, {"CADDY_BIND": "server"},
                            {"CADDY_BIND": "[127.0.0.1]"}, {"CADDY_BIND": "127.0.0.1:80"}):
            with self.subTest(environment):
                self.assertEqual(len(edge.read(environment)["problems"]), 1)
        for bind in ("127.0.0.1", "192.0.2.4", "[::1]"):
            self.assertEqual(edge.read({"CADDY_BIND": bind})["problems"], [])


class RewriteTests(unittest.TestCase):
    def test_a_bind_address_changes_the_port_line_only(self):
        text = edge.migrate_compose(COMPOSE, secure=False, bind=True)
        self.assertIn(edge.PORT_80, text)
        self.assertNotIn("target: 80", text)
        self.assertNotIn("443", text)
        self.assertNotIn("CADDY_HTTPS", text)

    def test_https_publishes_443_and_passes_the_switch(self):
        text = edge.migrate_compose(COMPOSE, secure=True, bind=False)
        for expected in (*edge.PORTS_443, edge.SITES_MOUNT, '      CADDY_HTTPS: "${CADDY_HTTPS:-off}"\n',
                         '      DLUX_FRONT_PROXY_HTTPS: "${DLUX_FRONT_PROXY:-}"\n'):
            self.assertIn(expected, text)
        self.assertEqual(edge.migrate_compose(text, secure=True, bind=True), text)
        self.assertTrue(text.endswith(COMPOSE[COMPOSE.index("  web:\n"):]))

    def test_a_stack_that_already_publishes_443_keeps_its_line(self):
        own = COMPOSE.replace("        protocol: tcp\n", '        protocol: tcp\n      - "8443:443"\n')
        text = edge.migrate_compose(own, secure=True, bind=False)
        self.assertEqual(text.count("443"), 1 + COMPOSE.count("443") + 1)
        self.assertNotIn(edge.PORTS_443[0], text)

    def test_the_global_block_becomes_the_switch(self):
        text = edge.migrate_caddyfile(CADDY)
        self.assertEqual(edge.classify_caddyfile(text), "switch")
        self.assertTrue(text.endswith("import sites/*.caddy\n"))
        self.assertEqual(edge.migrate_caddyfile(text), text)
        self.assertEqual(front_proxy.classify_caddyfile(text), front_proxy.MANAGED)

    def test_a_global_block_with_the_project_s_own_options_is_left_alone(self):
        for own in (
            CADDY.replace("\tauto_https off\n", "\temail ops@example.com\n"),
            CADDY.replace("\tauto_https off\n", "\tauto_https off\n\tadmin off\n"),
            CADDY.replace("{$DLUX_FRONT_PROXY:private_ranges}", "192.0.2.4"),
            CADDY[CADDY.index("{$CADDY_SITE"):],
        ):
            with self.subTest(own[:120]):
                self.assertEqual(edge.classify_caddyfile(own), "custom")
                self.assertRaises(edge.EdgeError, edge.migrate_caddyfile, own)

    @unittest.skipUnless(DLUX_PROJECT.is_dir(), "needs a DjangoLux checkout")
    def test_the_scaffold_carries_the_same_lines(self):
        caddyfile = (DLUX_PROJECT / ".proxy" / "Caddyfile.tmpl").read_text(encoding="utf-8")
        compose = (DLUX_PROJECT / "compose.yml.tmpl").read_text(encoding="utf-8")
        if "dlux_https_off" not in caddyfile:
            self.skipTest("this DjangoLux predates the HTTPS switch")
        self.assertIn(edge.caddy_switch(), caddyfile)
        self.assertEqual(edge.migrate_caddyfile(caddyfile), caddyfile)
        self.assertEqual(edge.migrate_compose(compose, secure=False, bind=True), compose)
        for line in edge.PORTS_443:
            self.assertIn(line.replace("- ", "# - ", 1), compose)
        self.assertEqual(
            edge.migrate_compose(compose, secure=True, bind=False),
            "".join(line.replace("# - ", "- ", 1) if "443:443" in line else line for line in compose.splitlines(keepends=True)),
        )


class StackTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        (self.root / ".proxy").mkdir()
        (self.root / "compose.yml").write_text(COMPOSE, encoding="utf-8")
        (self.root / ".proxy" / "Caddyfile").write_text(CADDY, encoding="utf-8")
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def migrate(self, environment, refuse="", **options):
        def runner(args, **_kwargs):
            failed = bool(refuse) and refuse in args
            return SimpleNamespace(returncode=int(failed), stdout='{"services": {"caddy": {}}}', stderr="port is already allocated")

        with patch("composer.edge.repair.shutil.which", return_value="/usr/bin/docker"), \
                patch("composer.edge.repair._active_proxy_mounts", return_value=[]), \
                patch("composer.edge.repair._running_services", return_value={"caddy"}):
            return edge.migrate(str(self.root), ["compose.yml"], environment, command_runner=runner, **options)

    def finding(self, environment, ports=()):
        launcher = DockerComposeLauncher()
        launcher.compose_config_json = lambda *_a, **_k: {"services": {"caddy": {"ports": list(ports)}}}
        launcher.active_compose_files = ["compose.yml"]
        with patch.object(launcher, "_compose_env_with_secrets", return_value=environment), \
                patch.object(launcher, "_maintenance_compose_files", return_value=["compose.yml"]), \
                patch.object(launcher, "build_compose_env", return_value=environment):
            return launcher._check_https(), launcher._check_front_proxy()

    def test_where_a_pipeline_owns_the_files_a_wrong_value_is_corrected_in_its_settings(self):
        wrong = {**ON, "CADDY_HTTPS": "maybe"}
        self.assertIn("check --fix", self.finding(wrong)[0]["fix"])
        (self.root / stack_files.FILENAME).write_text("repository\n", encoding="utf-8")
        value, lines = self.finding(wrong)[0], self.finding(ON)[0]
        stack_files.redirect([value, lines])
        self.assertIn(f"Correct CADDY_HTTPS in {stack_files.SETTINGS}", value["fix"])
        self.assertNotIn("check --fix", value["fix"])
        self.assertEqual(lines["fix"], stack_files.IN_THE_REPOSITORY)

    def test_switching_https_on(self):
        self.assertEqual(self.finding(ON)[0]["level"], WARN)
        outcome = self.migrate(ON)
        self.assertEqual((outcome["files"], outcome["recreated"]), ([".proxy/Caddyfile", "compose.yml"], ["caddy"]))
        self.assertTrue((self.root / ".proxy" / "sites").is_dir())
        self.assertEqual((Path(outcome["backup_root"]) / "https" / "compose.yml").read_text(encoding="utf-8"), COMPOSE)
        https, proxy = self.finding(ON)
        self.assertEqual((https["level"], proxy["level"]), (OK, OK))
        self.assertIn("no client address from another proxy", proxy["message"])
        self.assertEqual(self.migrate(ON)["applied"], False)

    def test_the_folder_for_site_files_gets_the_project_folder_s_owner(self):
        with patch("composer.safe_files.host_files.owner_for", return_value=(1234, 1234)), \
                patch("composer.safe_files.host_files.keep_owner") as keep_owner:
            self.migrate(ON)
        self.assertIn(call(self.root / ".proxy" / "sites", (1234, 1234)), keep_owner.call_args_list)

    def test_every_published_port_must_be_on_the_address(self):
        asked = {"CADDY_BIND": "127.0.0.1"}
        self.migrate(asked)
        own = {"mode": "ingress", "host_ip": "127.0.0.1", "target": 80, "published": "80", "protocol": "tcp"}
        self.assertEqual(self.finding(asked, [own])[0]["level"], OK)
        for other in ({"target": 443, "published": "443"}, {"target": 443, "published": "443", "host_ip": "0.0.0.0"},
                      {"target": 443, "published": "443", "host_ip": "192.0.2.4", "protocol": "udp"}):
            with self.subTest(other):
                found = self.finding(asked, [own, other])[0]
                self.assertEqual(found["level"], WARN)
                self.assertIn("443", found["message"])
        self.assertEqual(edge.unbound_ports({"services": {"caddy": {"ports": [{"host_ip": "::1", "target": 80}]}}}, "[::1]"), [])

    def test_a_stack_that_asks_for_nothing_is_not_touched(self):
        self.assertIsNone(self.finding({"CADDY_SITE_ADDRESS": ":80"})[0])
        self.assertEqual(self.migrate({})["files"], [])

    def test_a_wrong_value_fails_and_changes_nothing(self):
        wrong = {**ON, "CADDY_SITE_ADDRESS": ":80"}
        self.assertEqual(self.finding(wrong)[0]["level"], FAIL)
        self.assertRaises(edge.EdgeError, self.migrate, wrong)
        self.assertEqual((self.root / "compose.yml").read_text(encoding="utf-8"), COMPOSE)

    def test_a_custom_caddyfile_is_reported_and_nothing_is_half_done(self):
        (self.root / ".proxy" / "Caddyfile").write_text(CADDY.replace("auto_https off", "email a@example.com"), encoding="utf-8")
        found = self.finding(ON)[0]
        self.assertEqual(found["level"], WARN)
        self.assertIn("not the generated one", found["message"])
        self.assertEqual(edge.inspect(".", ["compose.yml"], ON)["files"], [])

    def test_a_taken_port_says_so(self):
        with self.assertRaisesRegex(edge.EdgeError, "already allocated"):
            self.migrate(ON, refuse="up")

    def test_check_fix_has_the_files_written_and_no_container_touched(self):
        outcome = self.migrate(ON, refuse="up", recreate=False)
        self.assertEqual((outcome["files"], outcome["recreated"]), ([".proxy/Caddyfile", "compose.yml"], []))

    def test_the_app_s_address_must_be_https_too(self):
        self.migrate(ON)
        found = self.finding({**ON, "BASE_URL": "http://localhost"})[0]
        self.assertEqual(found["level"], WARN)
        self.assertIn("BASE_URL", found["message"])


if __name__ == "__main__":
    unittest.main()
