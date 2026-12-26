import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from composer import send_files, stack_layout, stack_schema
from composer.checkup import OK, WARN
from composer.launcher import DockerComposeLauncher

DLUX_CHECKOUT = Path(
    os.environ.get("DLUX_CHECKOUT") or Path(__file__).resolve().parents[3] / "pkg-django-lux" / "main"
)
DLUX_PROXY = DLUX_CHECKOUT / "dlux" / "scaffold" / "templates" / "project" / ".proxy"

CADDY = """# dlux stack schema 5
{
\tservers {
\t\ttrusted_proxies static private_ranges
\t}
}
:80 {
\troute {
\t\thandle /media/* {
\t\t\troute {
\t\t\t\tforward_auth web:8000 {
\t\t\t\t\turi /sys/files/media-access/
\t\t\t\t}
\t\t\t\troot * /app/media
\t\t\t\tfile_server
\t\t\t}
\t\t}
\t\thandle /health* {
\t\t\trewrite * /health/
\t\t\treverse_proxy web:8000
\t\t}
\t\t# Primary application.
\t\treverse_proxy web:8000
\t}
\thandle_errors {
\t\trespond "down" 503
\t}
}
"""
NGINX = """# dlux stack schema 5
server {
    set $web_upstream "web:8000";
    location /media/ {
        auth_request /_dlux_media_access;
        root /app;
    }
    location = /_dlux_media_access {
        internal;
        proxy_pass http://$web_upstream/sys/files/media-access/;
        proxy_set_header Host $host;
    }
    location / {
        proxy_pass http://$web_upstream;
        proxy_set_header Host $host;
        proxy_read_timeout 60s;
    }
}
"""
COMPOSE = """x-environment:
  &de
  DLUX_STACK_SCHEMA: "5"
services:
  web:
    image: app:1
    environment:
      <<: *de
  worker:
    image: app:1
  caddy:
    image: caddy:latest
"""


def undone(text, kind):
    """The scaffold's proxy file as schema 5 wrote it."""
    if kind == "caddy":
        at = text.index("\t\t#\n\t\t# Stored files the app has approved")
        end = text.index("\n\t\t}\n", at) + len("\n\t\t}\n")
        text = text[:at] + "\t\treverse_proxy web:8000\n" + text[end:]
    else:
        text = text.replace(send_files.nginx_header_lines("        "), "")
        text = text.replace("\n" + send_files.nginx_send_location("    "), "")
    return text


class RewriteTests(unittest.TestCase):
    def test_caddy_extends_the_route_to_the_app_and_no_other(self):
        text = send_files.migrate_caddyfile(CADDY)
        self.assertEqual(text.count("header_up X-Dlux-Send-From /app/media"), 1)
        self.assertLess(text.index("/health/"), text.index("X-Dlux-Send-From /app/media"))
        self.assertIn("\t\t\treverse_proxy web:8000\n\t\t}\n", text)
        self.assertEqual(send_files.classify(text, "caddy"), send_files.SENDS)

    def test_the_route_never_goes_on_another_upstream(self):
        app = "\t\treverse_proxy web:8000\n\t}"
        options = "\t\treverse_proxy web:8000 {\n\t\t\tflush_interval -1\n\t\t}\n\t}"
        for name, text in (
            ("another service instead of web", CADDY.replace(app, "\t\treverse_proxy app:9000\n\t}")),
            ("a second site", CADDY.replace(app, options) + "other.example.com {\n\treverse_proxy tool:9000\n}\n"),
            ("a commented handle", CADDY.replace(
                app, "\t\thandle /api/* { # the other service\n\t\t\treverse_proxy tool:9000\n\t\t}\n" + options)),
            ("a snippet", CADDY.replace(app, options) + "(tool) {\n\treverse_proxy tool:9000\n}\n"),
            ("a snippet to the app", CADDY.replace(app, "\t\timport app\n\t}") + "(app) {\n\treverse_proxy web:8000\n}\n"),
            ("a second site to the app", CADDY.replace(app, options) + "b.example.com {\n\treverse_proxy web:8000\n}\n"),
        ):
            with self.subTest(name):
                self.assertNotEqual(text, CADDY)
                self.assertEqual(send_files.classify(text, "caddy"), send_files.CUSTOM)

    def test_other_upstreams_beside_the_app_s_route_are_left_as_they_are(self):
        others = ("other.example.com {\n\treverse_proxy tool:9000\n}\n(tool) {\n\treverse_proxy tool:9000\n}\n")
        text = CADDY.replace("\t\t# Primary", "\t\thandle /api/* { # own\n\t\t\treverse_proxy tool:9000\n\t\t}\n\t\t# Primary")
        result = send_files.migrate_caddyfile(text + others)
        self.assertEqual(result, send_files.migrate_caddyfile(text) + others)
        self.assertEqual(result.count(send_files.HEADER + " /app/media"), 1)
        self.assertIn("reverse_proxy web:8000 {\n\t\t\theader_up", result)

    def test_a_route_already_on_another_upstream_is_reported(self):
        done = send_files.migrate_caddyfile(CADDY)
        foreign = done.replace("reverse_proxy web:8000 {", "reverse_proxy tool:9000 {")
        self.assertEqual(send_files.classify(foreign, "caddy"), send_files.MISPLACED)
        # A stack whose app has another name asks that same name about stored files.
        renamed = done.replace("web:8000", "app:9000")
        self.assertEqual(send_files.classify(renamed, "caddy"), send_files.SENDS)

    def test_nginx_adds_the_header_beside_the_others_and_an_internal_location(self):
        text = send_files.migrate_nginx(NGINX)
        self.assertIn("proxy_set_header Host $host;\n        # The folder nginx", text)
        self.assertIn("location /_dlux_send/ {\n        internal;\n        alias /app/media/;", text)
        self.assertEqual(send_files.classify(text, "nginx"), send_files.SENDS)

    def test_an_unfamiliar_route_is_custom(self):
        for text, kind in (
            (CADDY.replace("\t\treverse_proxy web:8000\n\t}", "\t\treverse_proxy web:8000 {\n\t\t\tflush_interval -1\n\t\t}\n\t}"), "caddy"),
            (CADDY.replace("\t\treverse_proxy web:8000\n\t}", "\t\treverse_proxy web:8000\n\t\treverse_proxy other:1\n\t}"), "caddy"),
            (CADDY.replace("/app/media", "/srv/files"), "caddy"),
            # Without its own header lines the location inherits the server's; one line here would drop them.
            (NGINX.replace("        proxy_set_header Host $host;\n        proxy_read", "        proxy_read"), "nginx"),
            (NGINX.replace("location / {", "location @app {"), "nginx"),
            (CADDY + "# X\n\theader_up X-Dlux-Send-From /app/media\n", "caddy"),
        ):
            with self.subTest(text[-160:]):
                self.assertEqual(send_files.classify(text, kind), send_files.CUSTOM)

    def test_a_comment_about_the_route_is_not_the_route(self):
        self.assertEqual(send_files.classify("# X-Dlux-Send-From /_dlux_send/\n" + CADDY, "caddy"), send_files.READY)

    @unittest.skipUnless(DLUX_PROXY.is_dir(), "needs a DjangoLux checkout")
    def test_the_rewrite_is_the_scaffold_s(self):
        for name, kind in (("Caddyfile.tmpl", "caddy"), ("default.conf.template.tmpl", "nginx")):
            current = (DLUX_PROXY / name).read_text(encoding="utf-8")
            if send_files.HEADER not in current:
                self.skipTest("this DjangoLux predates stack schema 6")
            with self.subTest(name):
                older = undone(current, kind)
                self.assertEqual(send_files.classify(older, kind), send_files.READY)
                self.assertEqual(send_files._rewrite(older, kind), current)


class StackTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        (self.root / ".proxy").mkdir()
        (self.root / "compose.yml").write_text(COMPOSE, encoding="utf-8")
        (self.root / ".proxy" / "Caddyfile").write_text(CADDY, encoding="utf-8")
        (self.root / ".proxy" / "default.conf.template").write_text(NGINX, encoding="utf-8")
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def stamps(self):
        return {name: stack_schema.read_stamps((self.root / name).read_text(encoding="utf-8"))
                for name in ("compose.yml", ".proxy/Caddyfile", ".proxy/default.conf.template")}

    def migrate(self, **options):
        def runner(args, **_kwargs):
            self.assertFalse(options and "up" in args, "a container was touched")
            return SimpleNamespace(returncode=0, stdout='{"services": {"web": {}, "caddy": {}}}', stderr="")

        with patch("composer.media_migration.proxy_update.shutil.which", return_value="/usr/bin/docker"), \
                patch("composer.media_migration.proxy_update._active_proxy_mounts", return_value={}), \
                patch("composer.media_migration.proxy_update._running_services", return_value={"caddy"}):
            return send_files.migrate(str(self.root), ["compose.yml"], command_runner=runner, **options)

    def test_check_fix_has_the_files_written_and_no_container_touched(self):
        """Through `apply_proxy_updates`, as the stored-files repair."""
        outcome = self.migrate(recreate=False)
        self.assertEqual((outcome["applied"], outcome["recreated"]), (True, []))

    def test_the_whole_step(self):
        self.assertEqual(stack_layout.layout_schema(self.root, ["compose.yml"])[0], 5)
        outcome = self.migrate()
        self.assertTrue(outcome["applied"])
        self.assertEqual(outcome["recreated"], ["caddy"])
        self.assertEqual(set(map(tuple, self.stamps().values())), {(6,)})
        self.assertEqual(stack_layout.layout_schema(self.root, ["compose.yml"]), (6, ""))
        kept = Path(outcome["backup_root"]) / "send-files" / ".proxy" / "Caddyfile"
        self.assertEqual(kept.read_text(encoding="utf-8"), CADDY)
        self.assertEqual(send_files.preview(".", ["compose.yml"])["files"], [])
        self.assertEqual(stack_schema.deployment_schema("."), 6)

    def test_an_older_stack_gets_the_route_and_keeps_its_stamp(self):
        path = self.root / "compose.yml"
        path.write_text(COMPOSE.replace('"5"', '"4"').replace("worker:", "celery:"), encoding="utf-8")
        self.migrate()
        self.assertEqual(self.stamps()["compose.yml"], [4])
        self.assertEqual(send_files.inspect(self.root)[send_files.READY], [])

    def test_a_custom_file_is_left_alone_and_holds_the_stamp(self):
        path = self.root / ".proxy" / "default.conf.template"
        path.write_text(NGINX.replace("location / {", "location @app {"), encoding="utf-8")
        self.migrate()
        self.assertIn("X-Dlux-Send-From", (self.root / ".proxy" / "Caddyfile").read_text(encoding="utf-8"))
        self.assertNotIn("X-Dlux-Send-From", path.read_text(encoding="utf-8"))
        self.assertEqual(self.stamps()["compose.yml"], [5])

    def test_files_finished_by_hand_are_only_restamped(self):
        for name, rewrite in ((".proxy/Caddyfile", send_files.migrate_caddyfile), (".proxy/default.conf.template", send_files.migrate_nginx)):
            path = self.root / name
            path.write_text(rewrite(path.read_text(encoding="utf-8")), encoding="utf-8")
        self.assertEqual(self.migrate()["applied"], True)
        self.assertEqual(self.stamps()["compose.yml"], [6])

    def finding(self, version):
        launcher = DockerComposeLauncher()
        with patch.object(launcher, "_running_dlux_version", return_value=version), \
                patch.object(launcher, "_configured_dlux_version", return_value=("app:1", version)):
            return launcher._check_send_files()

    def test_check_says_nothing_before_djangolux_1_19(self):
        self.assertIsNone(self.finding((1, 18, 10)))
        self.assertIsNone(self.finding(None))

    def test_check_warns_then_is_satisfied(self):
        found = self.finding((1, 19, 0))
        self.assertEqual(found["level"], WARN)
        self.assertIn("check --fix", found["fix"])
        self.migrate()
        self.assertEqual(self.finding((1, 19, 0))["level"], OK)

    def test_check_names_a_custom_file(self):
        (self.root / ".proxy" / "Caddyfile").write_text(CADDY.replace("/app/media", "/srv/files"), encoding="utf-8")
        found = self.finding((1, 19, 0))
        self.assertEqual(found["level"], WARN)
        self.assertIn("in .proxy/Caddyfile", found["fix"])
        self.assertIn("restart caddy", found["fix"])

    def test_fix_waits_for_djangolux_1_19(self):
        for version, expected in (((1, 18, 10), 0), ((1, 19, 0), 1)):
            launcher = DockerComposeLauncher()
            launcher.services = ["web", "worker", "caddy"]
            outcome = {"applied": True, "files": [".proxy/Caddyfile"], "recreated": ["caddy"], "backup_root": "/x"}
            args = SimpleNamespace(fix=True, yes=True, file="", dry_run=False, json=False)
            with self.subTest(version), patch.object(launcher, "_running_dlux_version", return_value=version), \
                    patch.object(launcher, "_configured_dlux_version", return_value=("app:1", version)), \
                    patch("composer.send_files.migrate", return_value=outcome) as migrate:
                fixes = launcher._maybe_fix(args, [])
            self.assertEqual(migrate.call_count, expected)
            self.assertEqual(len([entry for entry in fixes if entry["name"] == "fix:send-files"]), expected)


class RealProxyTests(unittest.TestCase):
    """The rewrite of the scaffold's schema 5 files, read by the proxies themselves."""

    def accepts(self, image, *arguments):
        if not shutil.which("docker") or subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            self.skipTest(f"{image} is not available locally")
        result = subprocess.run(["docker", "run", "--rm", "--pull", "never", "--network", "none", *arguments], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-1500:])

    def test_caddy(self):
        with tempfile.TemporaryDirectory() as holder:
            path = Path(holder).resolve() / "Caddyfile"
            path.write_text(send_files.migrate_caddyfile(CADDY), encoding="utf-8")
            self.accepts("caddy:latest", "-v", f"{path}:/etc/caddy/Caddyfile:ro", "caddy:latest",
                         "caddy", "validate", "--adapter", "caddyfile", "--config", "/etc/caddy/Caddyfile")


if __name__ == "__main__":
    unittest.main()
