"""``check --files``: a folder judged by its text alone, for a pipeline's merge request."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import file_check, media_migration, send_files, stack_files
from composer.cli import parse_check_args
from composer.launcher import DockerComposeLauncher
from tests.test_send_files import CADDY as BARE_CADDY, COMPOSE, NGINX as BARE_NGINX

CADDY, NGINX = media_migration.harden(BARE_CADDY, "caddy"), media_migration.harden(BARE_NGINX, "nginx")
MOUNT = "    volumes:\n      - ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro\n      # - ./.proxy/gone:/x\n"
PIN = "debeski/composer:v{}@sha256:" + "a" * 64 + "\n"


class FolderTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.project = Path(holder.name).resolve()
        self.deploy = self.project / "deploy"
        (self.deploy / ".proxy").mkdir(parents=True)
        self.write("compose.yml", COMPOSE + MOUNT)
        self.write(".proxy/Caddyfile", CADDY)
        self.write(".proxy/default.conf.template", NGINX)
        (self.project / "requirements.txt").write_text("django-lux[ocr,pdf]==1.18.10\n", encoding="utf-8")

    def write(self, name, text):
        (self.deploy / name).write_text(text, encoding="utf-8")

    def found(self, dlux=""):
        with patch("subprocess.run", side_effect=AssertionError("nothing may be run")):
            return {entry["name"]: entry for entry in file_check.inspect(str(self.deploy), dlux)}

    def levels(self, dlux=""):
        return {name: entry["level"] for name, entry in self.found(dlux).items()}

    def test_a_current_folder_passes(self):
        found = self.found()
        self.assertEqual({entry["level"] for entry in found.values()}, {"ok"}, found)
        self.assertIn("DjangoLux 1.18.10 (", found["stack-schema"]["message"])

    def test_schema_6_is_offered_not_demanded(self):
        self.assertEqual(self.levels("1.19.0")["stack-schema"], "warn")
        for name, rewrite in ((".proxy/Caddyfile", send_files.migrate_caddyfile), (".proxy/default.conf.template", send_files.migrate_nginx)):
            self.write(name, rewrite((self.deploy / name).read_text(encoding="utf-8")).replace("schema 5", "schema 6"))
        self.write("compose.yml", (COMPOSE + MOUNT).replace('"5"', '"6"'))
        self.assertEqual(self.levels("1.19.0")["stack-schema"], "ok")

    def test_files_the_project_s_djangolux_cannot_run_on_fail(self):
        self.write("compose.yml", (COMPOSE + MOUNT).replace('"5"', '"4"').replace("worker:", "celery:"))
        self.assertEqual(self.levels()["stack-schema"], "fail")
        found = [entry for entry in file_check.inspect(str(self.deploy), "1.15.5") if entry["name"] == "stack-schema"]
        # An older DjangoLux runs on them; the proxy files are still stamped 5.
        self.assertEqual([entry["level"] for entry in found], ["warn", "ok"])

    def test_public_stored_files_fail(self):
        self.write(".proxy/Caddyfile", ":80 {\n\thandle_path /media/* {\n\t\troot * /app/media\n\t\tfile_server\n\t}\n\treverse_proxy web:8000\n}\n")
        self.assertEqual(self.found()["stored-files"]["level"], "fail")

    def test_a_mounted_proxy_file_must_be_there(self):
        (self.deploy / ".proxy" / "Caddyfile").unlink()
        found = self.found()["proxy-config"]
        self.assertEqual(found["level"], "fail")
        self.assertIn("./.proxy/Caddyfile", found["message"])
        self.assertNotIn("gone", found["message"])

    def test_a_long_mount_is_read_too(self):
        long = "    volumes:\n      - type: bind\n        source: ./.proxy/Caddyfile\n        target: /etc/caddy/Caddyfile\n"
        self.write("compose.yml", COMPOSE + long)
        self.assertEqual(self.levels()["proxy-config"], "ok")
        (self.deploy / ".proxy" / "Caddyfile").unlink()
        self.assertEqual(self.levels()["proxy-config"], "fail")

    def test_a_missing_sites_folder_is_an_empty_one(self):
        # Git keeps no empty folder, and Caddyfile's import may match nothing.
        for sites in ("./.proxy/sites", "./.proxy/sites/"):
            self.write("compose.yml", COMPOSE + MOUNT + f"      - {sites}:/etc/caddy/sites:ro\n")
            self.assertEqual(self.levels()["proxy-config"], "ok", sites)
        self.write("compose.yml", COMPOSE + MOUNT + "      - ./.proxy/sites/shop.caddy:/etc/caddy/sites/shop.caddy:ro\n")
        self.assertEqual(self.levels()["proxy-config"], "fail")

    def test_a_compose_file_compose_refuses_fails_with_its_line(self):
        text = COMPOSE + MOUNT
        for wrong, line in ((text.replace("  web:\n", "\tweb:\n", 1), "a tab"),
                            (text + "    image: again\n    image: twice\n", "second time")):
            self.write("compose.yml", wrong)
            found = self.found()["compose-config"]
            self.assertEqual(found["level"], "fail")
            self.assertRegex(found["message"], rf"line \d+: .*{line}")
        self.write("compose.yml", text.replace("  web:\n", "  site:\n", 1))
        self.assertEqual(self.levels()["compose-config"], "warn")

    def test_a_proxy_file_with_an_open_brace_is_named(self):
        self.write(".proxy/Caddyfile", CADDY.rstrip().removesuffix("}"))
        self.assertIn("not closed", self.found()["proxy-config"]["message"])

    def test_which_version_is_judged(self):
        self.assertEqual(self.found("1.19.0;rm")["files"]["level"], "fail")
        self.assertIn("DjangoLux 1.19.0 runs", self.found("1.19.0b4")["stack-schema"]["message"])
        (self.project / "requirements.txt").write_text("django-lux>=1.18,<2\n", encoding="utf-8")
        self.assertIn("the lowest version", self.found()["stack-schema"]["message"])

    def test_the_composer_pin(self):
        self.write(".composer-image", PIN.format("1.12.7"))
        self.assertEqual(self.levels()["composer-image"], "ok")
        self.write(".composer-image", PIN.format("1.10.4"))
        self.assertEqual(self.levels()["composer-image"], "fail")
        self.write(".composer-image", "debeski/composer:latest\n")
        self.assertEqual(self.levels()["composer-image"], "fail")
        (self.deploy / ".composer-image").unlink()
        self.assertNotIn("composer-image", self.levels())
        self.write(stack_files.FILENAME, "repository\n")
        self.assertEqual(self.levels()["composer-image"], "warn")

    def test_what_cannot_be_judged_is_not_a_failure(self):
        (self.project / "requirements.txt").unlink()
        self.assertEqual(self.levels()["stack-schema"], "ok")
        self.write(".proxy/Caddyfile", CADDY.replace("handle /media/* {", "handle /media/own/* {").replace("uri /sys/files/media-access/", "uri /own/"))
        self.assertEqual(self.levels()["stack-schema"], "warn")

    def test_a_folder_without_stack_files(self):
        self.assertEqual(file_check.inspect(str(self.project))[0]["level"], "fail")
        self.assertEqual(file_check.inspect(str(self.project / "none"))[0]["level"], "fail")
        self.assertEqual(file_check.inspect(str(self.deploy), "latest")[0]["level"], "fail")

    def run_command(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch("subprocess.run", side_effect=AssertionError("nothing may be run")):
            code = DockerComposeLauncher().run_checkup(parse_check_args(list(argv)))
        return code, out.getvalue() + err.getvalue()

    def test_the_command(self):
        self.assertEqual(self.run_command("--files", str(self.deploy))[0], 0)
        code, text = self.run_command("--files", str(self.deploy), "--json")
        self.assertEqual((code, json.loads(text)["fixes"]), (0, []))
        self.write(".composer-image", "latest\n")
        self.assertEqual(self.run_command("--files", str(self.deploy))[0], 1)
        self.assertEqual(self.run_command("--files", str(self.deploy), "--fix")[0], 2)


class FloorTests(unittest.TestCase):
    def test_the_newest_release_s_floors_are_known(self):
        import os

        checkout = Path(os.environ.get("DLUX_CHECKOUT") or Path(__file__).resolve().parents[3] / "pkg-django-lux" / "main")
        manifest = checkout / "dlux" / "release-manifest.json"
        if not manifest.is_file():
            self.skipTest("needs a DjangoLux checkout")
        document = json.loads(manifest.read_text(encoding="utf-8"))
        version, requires = file_check.parse_version(document["version"]), document["requires"]
        self.assertEqual(f">={file_check._needs(version, file_check.COMPOSER_FLOORS)}", requires["services"]["composer"])
        self.assertEqual(f">={file_check._needs(version, file_check.STACK_SCHEMA_FLOORS)}", requires["stack_schema"])


if __name__ == "__main__":
    unittest.main()
