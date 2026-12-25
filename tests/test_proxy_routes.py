"""Who a proxy file lets read the media folder, and a stack file with a letter that is not UTF-8."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from composer import file_check, media_migration, safe_files, stack_layout
from composer.checkup import FAIL, OK, WARN
from composer.launcher import DockerComposeLauncher
from tests.test_media_migration import LEGACY_CADDY, LEGACY_NGINX

PRIVATE_CADDY = media_migration.harden(media_migration.migrate_caddyfile(LEGACY_CADDY), "caddy")
PRIVATE_NGINX = media_migration.harden(media_migration.migrate_nginx(LEGACY_NGINX), "nginx")
SECOND_SITE = "files.example.com {\n\troot * /app/media\n\tfile_server browse\n}\n"


def in_app_site(route):
    return PRIVATE_CADDY.replace("\t\treverse_proxy web:8000\n", route + "\t\treverse_proxy web:8000\n")


def in_server(location):
    return PRIVATE_NGINX.replace("    location / {", location + "    location / {")


class OpenRouteTests(unittest.TestCase):
    def routes(self, text, kind="caddy"):
        return media_migration.open_routes(text, kind)

    def test_the_generated_files_have_none(self):
        self.assertEqual((self.routes(PRIVATE_CADDY), self.routes(PRIVATE_NGINX, "nginx")), ([], []))
        self.assertEqual((self.routes(LEGACY_CADDY), self.routes(LEGACY_NGINX, "nginx")), ([], []), "that block is rewritten")

    def test_caddy_routes_that_hand_out_the_folder(self):
        for name, text in (
            ("a second site", PRIVATE_CADDY + SECOND_SITE),
            ("another address", in_app_site("\t\thandle_path /files/* {\n\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n")),
            ("the folder above", in_app_site("\t\thandle /media/* {\n\t\t\troot * /app\n\t\t\tfile_server\n\t\t}\n")),
            ("a root in file_server", in_app_site("\t\thandle_path /f/* {\n\t\t\tfile_server {\n\t\t\t\troot /app/media\n\t\t\t}\n\t\t}\n")),
            ("an open matcher", in_app_site("\t\t@get {\n\t\t\tmethod GET\n\t\t\tpath /f/*\n\t\t}\n\t\thandle @get {\n"
                                            "\t\t\turi strip_prefix /f\n\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n")),
            ("a snippet", PRIVATE_CADDY + "(open) {\n\troot * /app/media\n\tfile_server\n}\nb.example.com {\n\timport open\n}\n"),
        ):
            with self.subTest(name):
                self.assertEqual(len(self.routes(text)), 1)

    def test_caddy_routes_that_do_not(self):
        for name, text in (
            ("a named subfolder", in_app_site("\t\thandle /media/gallery/* {\n\t\t\turi strip_prefix /media\n"
                                              "\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n")),
            ("a subfolder as root", in_app_site("\t\thandle_path /g/* {\n\t\t\troot * /app/media/gallery\n\t\t\tfile_server\n\t\t}\n")),
            ("a password", PRIVATE_CADDY + SECOND_SITE.replace("\troot", "\tbasic_auth {\n\t\ta $2a$14$x\n\t}\n\troot")),
            ("client addresses", in_app_site("\t\t@office remote_ip 192.0.2.0/24\n\t\thandle @office {\n"
                                             "\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n")),
            ("a comment", PRIVATE_CADDY + "# root * /app/media\n# file_server\n"),
            ("another folder", PRIVATE_CADDY + SECOND_SITE.replace("/app/media", "/srv/site")),
            ("an unused snippet", PRIVATE_CADDY + "(open) {\n\troot * /app/media\n\tfile_server\n}\n"),
        ):
            with self.subTest(name):
                self.assertEqual(self.routes(text), [])

    def test_a_snippet_that_imports_another_keeps_its_check(self):
        text = (PRIVATE_CADDY + "(files) {\n\thandle_path /files/* {\n\t\tforward_auth web:8000 {\n\t\t\turi /sys/files/media-access/\n\t\t}\n"
                "\t\timport dlux_media_headers\n\t\troot * /app/media\n\t\tfile_server\n\t}\n}\nb.example.com {\n\timport files\n}\n")
        self.assertEqual(self.routes(text), [])

    def test_nginx_locations(self):
        for name, location, count in (
            ("another address", "    location /files/ {\n        alias /app/media/;\n    }\n", 1),
            ("a pattern", "    location ~ ^/f/(.*)$ {\n        alias /app/media/$1;\n    }\n", 1),
            ("a root", "    location /x/ {\n        root /app/media;\n    }\n", 0),
            ("a check", "    location /files/ {\n        auth_request /_dlux_media_access;\n        alias /app/media/;\n    }\n", 0),
            ("addresses", "    location /files/ {\n        allow 192.0.2.4;\n        deny all;\n        alias /app/media/;\n    }\n", 0),
            ("a subfolder", "    location /g/ {\n        alias /app/media/gallery/;\n    }\n", 0),
            ("a comment", "    # location /files/ { alias /app/media/; }\n", 0),
        ):
            with self.subTest(name):
                self.assertEqual(len(self.routes(in_server(location), "nginx")), count)

    def test_a_comment_that_names_the_check_is_not_the_check(self):
        for legacy, kind in ((LEGACY_CADDY, "caddy"), (LEGACY_NGINX, "nginx")):
            text = "# see /sys/files/media-access/\n" + legacy
            self.assertEqual(media_migration.classify(text, kind), media_migration.LEGACY)

    def test_the_private_route_asks_the_app_and_no_other_service(self):
        text = LEGACY_CADDY + "b.example.com {\n\treverse_proxy tool:9000\n}\n"
        self.assertIn("forward_auth web:8000 {", media_migration.migrate_caddyfile(text))
        with self.assertRaises(media_migration.access_rules.StackCleanupError):
            media_migration.migrate_caddyfile(text.replace("web:8000", "app:8000"))


class _Folder(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        (self.root / ".proxy" / "sites").mkdir(parents=True)
        self.write("compose.yml", "name: demo\nservices:\n  web:\n    image: x\n  worker:\n    image: x\n")
        self.write(".proxy/Caddyfile", PRIVATE_CADDY)
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        self.launcher = DockerComposeLauncher()

    def write(self, name, text, latin=False):
        data = text.encode("utf-8")
        (self.root / name).write_bytes(data.replace("\u00e9".encode("utf-8"), b"\xe9") if latin else data)


class OpenRouteCheckTests(_Folder):
    def test_check_and_check_files_name_the_file_and_line(self):
        self.assertEqual(self.launcher._check_media_privacy()["level"], OK)
        self.write(".proxy/sites/files.caddy", "# other site\n" + SECOND_SITE)
        result = self.launcher._check_media_privacy()
        self.assertEqual(result["level"], FAIL)
        self.assertIn(".proxy/sites/files.caddy line 4 (files.example.com)", result["message"])
        found = [entry for entry in file_check.inspect(".") if entry["name"] == "stored-files"]
        self.assertEqual([entry["level"] for entry in found], [FAIL])
        self.assertIn(".proxy/sites/files.caddy line 4", found[0]["message"])

    def test_the_layout_is_read_as_before(self):
        self.write(".proxy/sites/files.caddy", SECOND_SITE)
        self.assertEqual(stack_layout.layout_schema(self.root, ["compose.yml"])[0], 5)


class EncodingTests(_Folder):
    LETTER = "# caf\u00e9\n"

    def report(self, **changes):
        arguments = SimpleNamespace(file="", dev=False, fix=False, deep=False, json=True, yes=False, channel=None, dry_run=False)
        vars(arguments).update(changes)
        with patch.object(self.launcher, "run_command", return_value=(False, "", "no docker")), \
                patch.object(self.launcher, "discover_services", return_value=True):
            self.launcher.services = ["web", "worker", "caddy"]
            return {entry["name"]: entry for entry in self.launcher.collect_checkup(arguments)[0]}

    def test_a_proxy_file_is_named_with_its_line_and_the_report_goes_on(self):
        self.write(".proxy/Caddyfile", "# one\n" + self.LETTER + PRIVATE_CADDY, latin=True)
        report = self.report()
        self.assertEqual(report["file-encoding"]["level"], WARN)
        self.assertIn(".proxy/Caddyfile line 2", report["file-encoding"]["message"])
        self.assertIn("stored-files", report)
        json.dumps(list(report.values())).encode("utf-8")

    def test_a_compose_file_is_a_failure(self):
        self.write("compose.yml", self.LETTER + (self.root / "compose.yml").read_text(encoding="utf-8"), latin=True)
        self.assertEqual(self.report()["file-encoding"]["level"], FAIL)
        self.assertIn("file-encoding", {entry["name"] for entry in file_check.inspect(".")})

    def test_no_repair_writes_such_a_file(self):
        self.write(".proxy/Caddyfile", self.LETTER + LEGACY_CADDY, latin=True)
        before = (self.root / ".proxy/Caddyfile").read_bytes()
        with patch("composer.media_migration.proxy_update.shutil.which", return_value="/usr/bin/docker"), \
                self.assertRaises(safe_files.NotUtf8Error) as caught:
            media_migration.migrate(".", ["compose.yml"], command_runner=None)
        self.assertIn("line 1", str(caught.exception))
        self.assertEqual((self.root / ".proxy/Caddyfile").read_bytes(), before)
        self.assertIn("handle_path", media_migration.preview(".", ["compose.yml"])["diff"])


if __name__ == "__main__":
    unittest.main()
