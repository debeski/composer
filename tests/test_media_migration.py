import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from composer import media_migration as media, proxy_syntax
from composer.checkup import FAIL, OK, WARN
from composer.launcher import DockerComposeLauncher
from composer.stack_cleanup import StackCleanupError

DLUX_CHECKOUT = Path(
    os.environ.get("DLUX_CHECKOUT") or Path(__file__).resolve().parents[3] / "pkg-django-lux" / "main"
)
DLUX_PROJECT = DLUX_CHECKOUT / "dlux" / "scaffold" / "templates" / "project"

LEGACY_CADDY = """# dlux stack schema 3
{$CADDY_SITE_ADDRESS::80} {
\troute {
\t\t# Never serve dlux DB backups over media.
\t\t# (nginx: location ^~ /media/dlux_backups/ { return 404; })
\t\trespond /media/dlux_backups/* 404

\t\t# Media files. (nginx: location /media/ { alias /app/media/; })
\t\thandle_path /media/* {
\t\t\troot * /app/media
\t\t\tfile_server
\t\t}

\t\treverse_proxy web:8000
\t}
}
"""

LEGACY_NGINX = """# dlux stack schema 3
map $http_x_forwarded_proto $forwarded_proto {
    default $http_x_forwarded_proto;
    ""      $scheme;
}

server {
    set $web_upstream "web:8000";

    location ^~ /media/dlux_backups/ {
        return 404;
    }

    location /media/ {
        alias /app/media/;
    }

    location / {
        proxy_pass http://$web_upstream;
    }
}
"""


BACKUPS = "\t\trespond /media/dlux_backups/* 404\n"


class ClassifyTests(unittest.TestCase):
    def test_the_generated_block_alone_is_legacy(self):
        self.assertEqual(media.classify(LEGACY_CADDY, "caddy"), media.LEGACY)
        self.assertEqual(media.classify(LEGACY_NGINX, "nginx"), media.LEGACY)

    def test_a_file_with_its_own_media_rules_is_custom(self):
        for own in ("handle /media/receipts/* {\n\t\t\troot * /app\n\t\t\tfile_server\n\t\t}", "respond /media/receipts/* 200",
                    "respond /media/* 404"):
            custom = LEGACY_CADDY.replace(BACKUPS, f"{BACKUPS}\t\t{own}\n")
            self.assertNotEqual(custom, LEGACY_CADDY)
            self.assertEqual(media.classify(custom, "caddy"), media.CUSTOM, own)

    def test_rules_that_only_refuse_a_path_do_not_keep_the_repair_away(self):
        for own in ("respond /media/receipts/* 404", 'respond /media/receipts/* "closed" 403', "error /media/receipts/* 404",
                    "abort /media/receipts/*", "handle /media/receipts/* {\n\t\t\trespond 404\n\t\t}",
                    "@own path /media/receipts/* /media/drafts/*\n\t\trespond @own 404",
                    "@own {\n\t\t\tpath /media/receipts/*\n\t\t}\n\t\trespond @own 404"):
            with self.subTest(own):
                text = LEGACY_CADDY.replace(BACKUPS, f"{BACKUPS}\t\t{own}\n")
                self.assertEqual(media.classify(text, "caddy"), media.LEGACY)
                migrated = media.harden(media.migrate_caddyfile(text), "caddy")
                self.assertIn(own, migrated)
                self.assertEqual((media.classify(migrated, "caddy"), media.open_routes(migrated, "caddy")), (media.PRIVATE, []))
        block = "    location ^~ /media/dlux_backups/ {"
        for own in ("return 404;", "deny all;", "access_log off;\n        return 404;"):
            text = LEGACY_NGINX.replace(block, f"    location ^~ /media/receipts/ {{\n        {own}\n    }}\n{block}", 1)
            self.assertNotEqual(text, LEGACY_NGINX)
            self.assertEqual(media.classify(text, "nginx"), media.LEGACY, own)
            self.assertIn(own, media.migrate_nginx(text))

    def test_a_refusal_the_repair_would_weaken_keeps_the_file_to_a_person(self):
        # nginx takes the longest prefix, and a `^~` one before any pattern: the locations the repair adds for the
        # public folders would win over these, or stand there twice.
        block = "    location ^~ /media/dlux_backups/ {"
        for own in ("^~ /media/dlux/", "^~ /media/dlux/branding/", "/media/", "~ ^/media/", "~* ^/media/.*[.](html|svg)$"):
            text = LEGACY_NGINX.replace(block, f"    location {own} {{\n        return 404;\n    }}\n{block}", 1)
            self.assertEqual(media.classify(text, "nginx"), media.CUSTOM, own)

    def test_a_refusal_on_one_line_gets_no_headers_and_moves_none(self):
        block = "    location ^~ /media/dlux_backups/ {"
        one = "    location ^~ /media/receipts/ { return 404; }\n"
        text = LEGACY_NGINX.replace(block, one + block, 1)
        migrated = media.harden(media.migrate_nginx(text), "nginx")
        self.assertIn(one, migrated)
        self.assertFalse(migrated.lstrip().startswith("add_header"))
        self.assertEqual((media.serving_gaps(migrated, "nginx"), media.harden(migrated, "nginx")), ([], migrated))
        with self.assertRaises(StackCleanupError):
            media.harden(migrated.replace(one, "    location ^~ /media/mine/ { alias /app/media/mine/; }\n"), "nginx")

    def test_a_migrated_file_is_private_and_no_route_is_empty(self):
        self.assertEqual(media.classify(media.migrate_caddyfile(LEGACY_CADDY), "caddy"), media.PRIVATE)
        self.assertEqual(media.classify(media.migrate_nginx(LEGACY_NGINX), "nginx"), media.PRIVATE)
        self.assertEqual(media.classify("{\n}\n", "caddy"), "")


class TransformTests(unittest.TestCase):
    def test_caddy_asks_the_app_and_keeps_only_public_folders_open(self):
        text = media.migrate_caddyfile(LEGACY_CADDY)
        self.assertNotIn("handle_path /media/*", text)
        self.assertIn("forward_auth web:8000 {\n\t\t\t\t\turi /sys/files/media-access/", text)
        self.assertIn("@public_media path /media/public/* /media/dlux/branding/*", text)
        self.assertIn("respond /media/dlux_backups/* 404", text)
        self.assertLess(text.index("@public_media"), text.index("handle /media/*"))

    def test_caddy_uses_the_stack_s_own_upstream(self):
        text = media.migrate_caddyfile(LEGACY_CADDY.replace("reverse_proxy web:8000", "reverse_proxy app:9000"))
        self.assertIn("forward_auth app:9000 {", text)

    def test_nginx_uses_auth_request_and_sets_the_forwarded_uri_itself(self):
        text = media.migrate_nginx(LEGACY_NGINX)
        self.assertNotIn("alias /app/media/", text)
        self.assertIn("auth_request /_dlux_media_access;", text)
        self.assertIn("proxy_pass http://$web_upstream/sys/files/media-access/;", text)
        self.assertIn("proxy_set_header X-Forwarded-Uri $request_uri;", text)

    def test_an_nginx_template_without_forwarded_proto_is_left_for_a_human(self):
        with self.assertRaises(media.access_rules.StackCleanupError):
            media.migrate_nginx("server {" + LEGACY_NGINX.split("server {")[1])


class PlanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".proxy").mkdir()
        (self.root / ".proxy" / "Caddyfile").write_text(LEGACY_CADDY, encoding="utf-8")
        (self.root / "compose.yml").write_text('x-environment: &env\n  DLUX_STACK_SCHEMA: "3"\n', encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_inspect_reports_the_exposed_file(self):
        state = media.inspect(self.root)
        self.assertTrue(state["exposed"])
        self.assertEqual(state["files"], {".proxy/Caddyfile": media.LEGACY})

    def test_the_plan_rewrites_the_proxy_and_restamps_three_to_four(self):
        _sources, updates = media._plan(self.root.resolve(), ["compose.yml"])
        by_name = {path.name: text for path, text in updates.items()}
        self.assertIn("# dlux stack schema 4", by_name["Caddyfile"])
        self.assertIn('DLUX_STACK_SCHEMA: "4"', by_name["compose.yml"])

    def test_a_stamped_secrets_file_is_restamped_but_never_staged_or_copied(self):
        env = self.root / ".secrets" / ".env"
        env.parent.mkdir()
        data = b"# dlux stack schema 3\r\nDJANGO_SECRET_KEY=test-secret-value-9f3c\r\n"
        env.write_bytes(data)
        preview = media.preview(str(self.root), ["compose.yml"])
        self.assertIn(".secrets/.env", preview["files"])
        self.assertIn(".secrets/.env is restamped 4", preview["note"])
        self.assertNotIn("test-secret-value-9f3c", preview["diff"] + preview["note"])

        staged = {}
        with patch("composer.media_migration.proxy_update.shutil.which", return_value="/usr/bin/docker"), \
                patch("composer.media_migration.proxy_update._compose_model", return_value={"services": {}}), \
                patch("composer.media_migration.proxy_update._active_proxy_mounts", return_value={}), \
                patch("composer.media_migration.proxy_update._validate_proxy_candidates",
                      side_effect=lambda *args: staged.update(args[-1])), \
                patch("composer.media_migration.proxy_update._running_services", return_value=set()):
            outcome = media.migrate(str(self.root), ["compose.yml"])

        self.assertEqual(env.read_bytes(), data.replace(b"schema 3", b"schema 4", 1))
        self.assertIn((self.root / ".proxy" / "Caddyfile").resolve(), staged)
        self.assertNotIn(env.resolve(), staged, "the secrets are never written to a proxy candidate")
        self.assertFalse((Path(outcome["backup_root"]) / "media-migration" / ".secrets").exists())

    def test_preview_writes_nothing(self):
        before = (self.root / ".proxy" / "Caddyfile").read_text(encoding="utf-8")
        result = media.preview(str(self.root), ["compose.yml"])
        self.assertIn(".proxy/Caddyfile", result["files"])
        self.assertIn("+\t\t\t\tforward_auth web:8000 {", result["diff"])
        self.assertEqual((self.root / ".proxy" / "Caddyfile").read_text(encoding="utf-8"), before)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cwd = os.getcwd()
        os.chdir(self.root)
        (self.root / ".proxy").mkdir()
        (self.root / "compose.yml").write_text("services:\n  web: {}\n", encoding="utf-8")

    def tearDown(self):
        os.chdir(self.cwd)
        self._tmp.cleanup()

    def write(self, text):
        (self.root / ".proxy" / "Caddyfile").write_text(text, encoding="utf-8")

    def test_a_public_media_proxy_is_a_security_failure(self):
        self.write(LEGACY_CADDY)
        result = DockerComposeLauncher()._check_media_privacy()
        self.assertEqual(result["level"], FAIL)
        self.assertIn("SECURITY", result["message"])
        self.assertIn("check --fix", result["fix"])

    def test_custom_rules_warn_and_private_is_ok(self):
        own = "\t\thandle /media/receipts/* {\n\t\t\troot * /app\n\t\t\tfile_server\n\t\t}\n"
        self.write(LEGACY_CADDY.replace(BACKUPS, BACKUPS + own))
        self.assertEqual(DockerComposeLauncher()._check_media_privacy()["level"], FAIL, "the whole folder is open beside it")
        for closed in ("respond /media/* 404", "handle /media/* {\n\t\t\trespond 404\n\t\t}", "@m path /media/*\n\t\trespond @m 404",
                       "@m {\n\t\t\tpath /media/*\n\t\t\tnot path /media/public/*\n\t\t}\n\t\trespond @m 404"):
            self.write(LEGACY_CADDY.replace(BACKUPS, f"{BACKUPS}\t\t{closed}\n"))
            found = DockerComposeLauncher()._check_media_privacy()
            self.assertEqual(found["level"], WARN, closed)
            self.assertIn("The whole folder is served at .proxy/Caddyfile line", found["message"])
        self.write(LEGACY_CADDY.replace(BACKUPS, f"{BACKUPS}\t\trespond /media/ 404\n"))
        self.assertIn("serves every /media/ file", DockerComposeLauncher()._check_media_privacy()["message"], "only that one address")
        self.write(media.harden(media.migrate_caddyfile(LEGACY_CADDY), "caddy"))
        self.assertEqual(DockerComposeLauncher()._check_media_privacy()["level"], OK)

    def test_a_refusal_says_nothing_about_another_address(self):
        private = media.harden(media.migrate_caddyfile(LEGACY_CADDY), "caddy")
        open_too = "\t\thandle_path /files/* {\n\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n"
        for refusal in ("respond /media/ 404", "respond /media/old/* 404"):
            self.write(private.replace(BACKUPS, f"{BACKUPS}\t\t{refusal}\n{open_too}"))
            self.assertEqual(DockerComposeLauncher()._check_media_privacy()["level"], FAIL, refusal)
        self.write(private)
        site = Path(".proxy/sites/files.caddy")
        site.parent.mkdir(parents=True, exist_ok=True)
        site.write_text("files.example.com {\n\troute {\n\t\trespond /media/* 404\n\t\troot * /app/media\n\t\tfile_server\n\t}\n}\n")
        self.assertEqual(DockerComposeLauncher()._check_media_privacy()["level"], FAIL)

    def test_missing_serving_headers_are_a_security_failure_that_names_them(self):
        self.write(SCHEMA_4_CADDY)
        result = DockerComposeLauncher()._check_media_privacy()
        self.assertEqual(result["level"], FAIL)
        self.assertIn("SECURITY", result["message"])
        for name in ("X-Content-Type-Options on /media/", "Content-Security-Policy on /media/",
                     "Content-Disposition on /media/", "the maintenance page's Content-Security-Policy"):
            self.assertIn(name, result["message"])
        self.assertIn(".proxy/Caddyfile", result["message"])
        self.assertIn("check --fix", result["fix"])

    def test_headers_a_human_must_add_say_how(self):
        self.write(SCHEMA_4_CADDY.replace(
            '\t\t\t\theader Cache-Control "private, no-cache"\n',
            '\t\t\t\theader Cache-Control "private, no-cache"\n\t\t\t\theader X-Content-Type-Options "nosniff"\n',
        ))
        result = DockerComposeLauncher()._check_media_privacy()
        self.assertEqual(result["level"], FAIL)
        self.assertNotIn("check --fix", result["fix"])
        self.assertIn("dlux_media_headers", result["fix"])
        self.assertIn("./start.sh restart caddy", result["fix"])

    def test_only_the_maintenance_csp_missing_is_a_warning(self):
        hardened = media.harden(SCHEMA_4_CADDY, "caddy")
        self.write(hardened.replace(f'\t\t\theader Content-Security-Policy "{media.serving_headers.MAINTENANCE_CSP}"\n', "", 1))
        result = DockerComposeLauncher()._check_media_privacy()
        self.assertEqual(result["level"], WARN)
        self.assertIn("maintenance page", result["message"])
        self.write(hardened)
        self.assertEqual(DockerComposeLauncher()._check_media_privacy()["level"], OK)

    def test_fix_adds_the_headers_whatever_djangolux_runs(self):
        self.write(SCHEMA_4_CADDY)
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "caddy"]
        outcome = {"files": [".proxy/Caddyfile"], "recreated": ["caddy"], "backup_root": "/x"}
        with patch.object(launcher, "_running_dlux_version", return_value=(1, 15, 2)), \
                patch("composer.media_migration.migrate", return_value=outcome) as migrate:
            with patch.object(launcher, "_restart_proxies", return_value=(["caddy"], [], "")) as restart:
                fixes = self._fix(launcher)
            with patch.object(launcher, "_restart_proxies", return_value=([], [], "caddy still runs its old configuration")):
                refused = self._fix(launcher)
        self.assertIs(migrate.call_args.kwargs["recreate"], False)
        restart.assert_called_once_with()
        stored = [entry for entry in fixes if entry["name"] == "fix:stored-files"]
        self.assertEqual(stored[0]["level"], OK)
        self.assertIn("serving headers", stored[0]["message"])
        self.assertIn("restarted caddy", stored[0]["message"])
        self.assertEqual([entry["level"] for entry in refused if entry["name"] == "fix:stored-files"], [FAIL])
        # The end of the run may recreate the proxy after all: the finding, read again, decides.
        entry = next(entry for entry in refused if entry["name"] == "fix:stored-files")
        for level, now in ((FAIL, FAIL), (OK, OK)):
            launcher._settle_stored_files([{"name": "stored-files", "level": level}])
            self.assertEqual(entry["level"], now)
        self.assertNotIn("old configuration", entry["message"])
        # A route of the project's own keeps the finding a warning.
        with patch.object(launcher, "_restart_proxies", return_value=([], ["caddy"], "caddy still runs its old configuration")), \
                patch.object(launcher, "_running_dlux_version", return_value=(1, 15, 2)), \
                patch("composer.media_migration.migrate", return_value=outcome):
            entry = next(entry for entry in self._fix(launcher) if entry["name"] == "fix:stored-files")
        launcher._settle_stored_files([{"name": "stored-files", "level": WARN}])
        self.assertEqual(entry["level"], OK)

    def _fix(self, launcher):
        args = SimpleNamespace(fix=True, yes=True, file="", dry_run=False, json=False)
        return launcher._maybe_fix(args, [])

    def test_fix_refuses_while_the_running_djangolux_lacks_the_check(self):
        self.write(LEGACY_CADDY)
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "caddy"]
        with patch.object(launcher, "_running_dlux_version", return_value=(1, 15, 2)), \
                patch("composer.media_migration.migrate") as migrate:
            fixes = self._fix(launcher)
        migrate.assert_not_called()
        stored = [entry for entry in fixes if entry["name"] == "fix:stored-files"]
        self.assertEqual(stored[0]["level"], FAIL)
        self.assertIn("1.15.2", stored[0]["message"])

    def test_fix_migrates_once_djangolux_answers_the_check(self):
        self.write(LEGACY_CADDY)
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "caddy"]
        outcome = {"files": [".proxy/Caddyfile"], "recreated": ["caddy"], "backup_root": "/x"}
        with patch.object(launcher, "_running_dlux_version", return_value=(1, 15, 3)), \
                patch("composer.media_migration.migrate", return_value=outcome) as migrate:
            fixes = self._fix(launcher)
        migrate.assert_called_once()
        stored = [entry for entry in fixes if entry["name"] == "fix:stored-files"]
        self.assertEqual(stored[0]["level"], OK)

    def test_a_successful_fix_replaces_the_stale_failure(self):
        from contextlib import ExitStack

        self.write(LEGACY_CADDY)
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "caddy"]

        def fix(args, results):
            self.write(media.harden(media.migrate_caddyfile(LEGACY_CADDY), "caddy"))
            return [{"level": OK, "name": "fix:stored-files", "message": "Made stored files private."}]

        ok = {"level": OK, "name": "other", "message": ""}
        with ExitStack() as stack:
            for name in ("_check_compose_files", "_check_compose_parses", "_check_secrets", "_check_composer_channel",
                         "_check_required_vars", "_check_topology", "_check_removed_services",
                         "_check_dlux_updater_executor", "_check_proxy_routes", "_check_stack_schema",
                         "_check_maintenance_page", "_check_versions"):
                stack.enter_context(patch.object(launcher, name, return_value=ok))
            for name in ("_check_docker", "_check_wrappers"):
                stack.enter_context(patch.object(launcher, name, return_value=[]))
            for name in ("_check_resident_commands", "_check_docker_proxy", "resolve_active_compose_files",
                         "_requested_channel", "_check_app_permissions"):
                stack.enter_context(patch.object(launcher, name, return_value=None))
            stack.enter_context(patch.object(launcher, "_maybe_fix", side_effect=fix))
            results, fixed = launcher.collect_checkup(SimpleNamespace(file="", dev=False, fix=True, deep=False))
        stored = [entry for entry in results if entry["name"] == "stored-files"]
        self.assertEqual(stored[0]["level"], OK)
        self.assertFalse(any(entry["level"] == FAIL for entry in results + fixed))

    def test_the_running_version_prefers_the_active_inline_release(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web"]
        with patch.object(launcher, "run_docker_compose",
                          return_value=(True, '{"source": "volume", "version": "1.15.3"}', "")), \
                patch.object(launcher, "_dlux_runtime_version", side_effect=AssertionError("image not read")):
            self.assertEqual(launcher._running_dlux_version(), (1, 15, 3))
        with patch.object(launcher, "run_docker_compose", return_value=(True, '{"source": "image"}', "")), \
                patch.object(launcher, "_dlux_runtime_version", return_value=(1, 15, 2)):
            self.assertEqual(launcher._running_dlux_version(), (1, 15, 2))


def _without_fetch_metadata(text: str) -> str:
    """The scaffold proxy text minus DjangoLux's Fetch Metadata policy.

    The policy has its own finding and fix (``fetch-metadata``). Since DjangoLux
    1.16.3 the scaffold places the Caddy matcher between the public and private
    media routes and refuses cross-site requests inside nginx's ``/media/``
    location, so the stored-files blocks are compared with it taken out.
    """
    text = re.sub(
        r"(?ms)^\t\t# Fetch Metadata resource isolation.*?^\t\trespond @cross_site_request 403\n\n",
        "",
        text,
    )
    return re.sub(r"(?m)^[ \t]*if \(\$cross_site_request\) \{ return 403; \}\n", "", text)


class DjangoLuxScaffoldTests(unittest.TestCase):
    def test_the_scaffold_proxies_carry_the_same_media_blocks(self):
        caddyfile = DLUX_PROJECT / ".proxy" / "Caddyfile.tmpl"
        nginx = DLUX_PROJECT / ".proxy" / "default.conf.template.tmpl"
        if not caddyfile.is_file() or media.ACCESS_URI not in caddyfile.read_text(encoding="utf-8"):
            self.skipTest("No stack-schema-4 DjangoLux checkout alongside")
        caddy_text = _without_fetch_metadata(caddyfile.read_text(encoding="utf-8"))
        nginx_text = _without_fetch_metadata(nginx.read_text(encoding="utf-8"))
        self.assertIn(media.caddy_media_blocks("\t\t"), caddy_text)
        self.assertIn(media.nginx_media_blocks("    "), nginx_text)

    def test_the_scaffold_serves_stored_files_with_the_same_headers(self):
        caddyfile = DLUX_PROJECT / ".proxy" / "Caddyfile.tmpl"
        nginx = DLUX_PROJECT / ".proxy" / "default.conf.template.tmpl"
        if not caddyfile.is_file() or media.CADDY_SNIPPET not in caddyfile.read_text(encoding="utf-8"):
            self.skipTest("No DjangoLux checkout with the stored-file serving headers alongside")
        caddy_text = caddyfile.read_text(encoding="utf-8")
        nginx_text = nginx.read_text(encoding="utf-8")
        self.assertIn(media.caddy_media_snippet(), caddy_text)
        self.assertIn(media.nginx_media_maps(), nginx_text)
        self.assertEqual(media.serving_gaps(caddy_text, "caddy"), [])
        self.assertEqual(media.serving_gaps(nginx_text, "nginx"), [])


SCHEMA_4_CADDY = (Path(__file__).resolve().parent / "fixtures" / "schema-4-unhardened" / ".proxy" / "Caddyfile").read_text(
    encoding="utf-8"
)

SCHEMA_4_NGINX = """# dlux stack schema 4
map $http_x_forwarded_proto $forwarded_proto {
    default $http_x_forwarded_proto;
    ""      $scheme;
}

server {
    listen 80;
    error_page 502 503 504 =503 /dlux-maintenance.html;
    set $web_upstream "web:8000";

    location = /dlux-maintenance.html {
        alias /opt/dlux-runtime/proxy/maintenance/index.html;
        internal;
    }

    location ^~ /_dlux/maintenance/ {
        alias /opt/dlux-runtime/proxy/maintenance/;
        add_header Cache-Control "no-store";
    }

    location ^~ /media/dlux_backups/ {
        return 404;
    }

    # Public media (branding, managed images and fonts, the project's public/
    # folder). Keep in step with dlux.files.media.PUBLIC_MEDIA.
    location ^~ /media/public/ { root /app; }
    location ^~ /media/dlux/branding/ { root /app; }
    location ^~ /media/dlux/assets/image/ { root /app; }
    location ^~ /media/dlux/assets/font/ { root /app; }

    # Every other stored file is private: the app decides who gets it before
    # nginx sends it (403 when refused).
    location /media/ {
        if ($cross_site_request) { return 403; }
        auth_request /_dlux_media_access;
        root /app;
        add_header Cache-Control "private, no-cache";
    }

    location = /_dlux_media_access {
        internal;
        proxy_pass http://$web_upstream/sys/files/media-access/;
    }

    location / {
        proxy_pass http://$web_upstream;
    }
}
"""

ALL_GAPS = [media.NOSNIFF, media.MEDIA_CSP_HEADER, media.DISPOSITION, media.MAINTENANCE_GAP]


class ServingHeaderTests(unittest.TestCase):
    """Break-it R2-001 / R2-022: a schema 4 proxy served an uploaded page inline, and the maintenance page without a CSP."""

    def test_a_schema_4_proxy_names_every_missing_header(self):
        self.assertEqual(media.classify(SCHEMA_4_CADDY, "caddy"), media.PRIVATE)
        self.assertEqual(media.serving_gaps(SCHEMA_4_CADDY, "caddy"), ALL_GAPS)
        self.assertEqual(media.serving_gaps(SCHEMA_4_NGINX, "nginx"), ALL_GAPS)

    def test_harden_closes_every_gap_and_is_idempotent(self):
        for text, kind in ((SCHEMA_4_CADDY, "caddy"), (SCHEMA_4_NGINX, "nginx")):
            with self.subTest(kind=kind):
                hardened = media.harden(text, kind)
                self.assertEqual(media.serving_gaps(hardened, kind), [])
                self.assertEqual(media.harden(hardened, kind), hardened)
                self.assertEqual(media.classify(hardened, kind), media.PRIVATE)

    def test_caddy_gets_the_snippet_before_the_site_and_imports_in_both_routes(self):
        hardened = media.harden(SCHEMA_4_CADDY, "caddy")
        snippet = hardened.index(f"({media.CADDY_SNIPPET}) {{")
        self.assertLess(snippet, hardened.index("{$CADDY_SITE_ADDRESS::80} {"))
        self.assertGreater(snippet, hardened.index("trusted_proxies"))
        self.assertEqual(hardened.count(f"import {media.CADDY_SNIPPET}\n"), 2)
        self.assertEqual(hardened.count(f'header Content-Security-Policy "{media.serving_headers.MAINTENANCE_CSP}"'), 2)
        self.assertIn(f'\t\t\t\theader Cache-Control "private, no-cache"\n\t\t\t\timport {media.CADDY_SNIPPET}\n'
                      "\t\t\t\tfile_server\n", hardened)

    def test_the_snippet_goes_above_an_address_written_over_several_lines(self):
        for address in ("a.example.com,\nb.example.com {", "a.example.com, www.example.com,\n\tb.example.com,\nc.example.com {",
                        "a.example.com,\n# other\nb.example.com {", "a.example.com, # first\nb.example.com {",
                        "a.example.com,\n\nb.example.com {"):
            with self.subTest(address=address):
                source = SCHEMA_4_CADDY.replace("{$CADDY_SITE_ADDRESS::80} {", address)
                hardened = media.harden(source, "caddy")
                self.assertIn(media.caddy_media_snippet() + "\n" + address + "\n", hardened)
                sites = [entry.words for entry in proxy_syntax.caddy(hardened) if not entry.parents and entry.words]
                self.assertEqual(sites, [(f"({media.CADDY_SNIPPET})",), tuple(re.sub("#.*", "", address).split()[:-1])])

    def test_nginx_gets_the_maps_and_headers_in_every_media_location(self):
        hardened = media.harden(SCHEMA_4_NGINX, "nginx")
        self.assertLess(hardened.index(media.nginx_media_maps()), hardened.index("server {"))
        self.assertIn(
            "    location ^~ /media/public/ {\n        root /app;\n"
            + "".join(f"    {line}\n" for line in media._NGINX_HEADER_LINES) + "    }\n",
            hardened,
        )
        self.assertEqual(hardened.count('add_header X-Content-Type-Options "nosniff";'), 5)
        self.assertIn(f'add_header Content-Security-Policy "{media.serving_headers.MAINTENANCE_CSP}" always;', hardened)
        self.assertIn(f'add_header Content-Security-Policy "{media.serving_headers.MAINTENANCE_CSP}";', hardened)
        self.assertNotIn("dlux_media_csp", hardened.split("location ^~ /media/dlux_backups/ {", 1)[1].split("}", 1)[0])

    def test_a_legacy_proxy_is_migrated_straight_to_the_hardened_blocks(self):
        caddy = media.harden(media.migrate_caddyfile(LEGACY_CADDY), "caddy")
        nginx = media.harden(media.migrate_nginx(LEGACY_NGINX), "nginx")
        self.assertIn(media.caddy_media_snippet(), caddy)
        self.assertEqual(media.serving_gaps(caddy, "caddy"), [])
        self.assertEqual(media.serving_gaps(nginx, "nginx"), [])

    def test_a_route_with_its_own_serving_headers_is_left_for_a_human(self):
        custom = SCHEMA_4_CADDY.replace(
            '\t\t\t\theader Cache-Control "private, no-cache"\n',
            '\t\t\t\theader Cache-Control "private, no-cache"\n\t\t\t\theader X-Content-Type-Options "nosniff"\n',
        )
        self.assertNotEqual(custom, SCHEMA_4_CADDY)
        self.assertIn(media.MEDIA_CSP_HEADER, media.serving_gaps(custom, "caddy"))
        with self.assertRaises(media.access_rules.StackCleanupError):
            media.harden(custom, "caddy")

    def test_a_maintenance_gap_alone_is_reported_on_its_own(self):
        hardened = media.harden(SCHEMA_4_CADDY, "caddy")
        without = hardened.replace(f'\t\t\theader Content-Security-Policy "{media.serving_headers.MAINTENANCE_CSP}"\n', "", 1)
        self.assertEqual(media.serving_gaps(without, "caddy"), [media.MAINTENANCE_GAP])


#: What DjangoLux generated up to 1.4.8, as ``.nginx/nginx.conf`` and later ``.nginx/default.conf.template``.
OLD_NGINX = """server {
    listen 80;

    location ^~ /media/dlux_backups/ {
        return 404;
    }

    location /media/ {
        alias /app/media/;
    }

    location / {
        proxy_pass http://web:8000;
    }

    location /pgadmin4/ {
        proxy_pass http://pgadmin:80/;
        proxy_set_header X-Script-Name /pgadmin4;
    }
}
"""


class OldProxyFolderTests(unittest.TestCase):
    """A stack from before DjangoLux 1.4.9 keeps its proxy file in ``.nginx/``."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cwd = os.getcwd()
        os.chdir(self.root)
        (self.root / ".nginx").mkdir()

    def tearDown(self):
        os.chdir(self.cwd)
        self._tmp.cleanup()

    def compose(self, *mounts):
        lines = "".join(f"      {mount}\n" for mount in mounts)
        (self.root / "compose.yml").write_text(f"services:\n  nginx:\n    volumes:\n{lines}", encoding="utf-8")

    def old(self, name="default.conf.template", text=OLD_NGINX):
        (self.root / ".nginx" / name).write_text(text, encoding="utf-8")

    def check(self, running=None):
        launcher = DockerComposeLauncher()
        with patch.object(launcher, "_running_dlux_version", return_value=running):
            return launcher._check_media_privacy()

    def test_both_old_names_are_a_security_failure(self):
        for name, target in (("nginx.conf", "/etc/nginx/conf.d/default.conf"),
                             ("default.conf.template", "/etc/nginx/templates/default.conf.template")):
            with self.subTest(name=name):
                for path in (self.root / ".nginx").iterdir():
                    path.rename(self.root / f"moved-{path.name}")
                self.compose(f"- ./.nginx/{name}:{target}:ro")
                self.old(name)
                result = self.check()
                self.assertEqual(result["level"], FAIL)
                self.assertIn(f".nginx/{name}", result["message"])
                self.assertIn("'return 404;'", result["fix"])
                self.assertIn("put DjangoLux on 1.15.3 or later, then", result["fix"])
                self.assertNotIn("check --fix", result["fix"])
                self.assertIn("./start.sh restart nginx", result["manual"])

    def test_the_update_is_not_asked_for_when_it_is_done(self):
        self.compose("- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro")
        self.old()
        self.assertNotIn("put DjangoLux on", self.check((1, 19, 4))["fix"])

    def test_the_mounted_file_counts_when_both_folders_are_there(self):
        (self.root / ".proxy").mkdir()
        private = media.harden(media.migrate_caddyfile(LEGACY_CADDY), "caddy")
        (self.root / ".proxy" / "Caddyfile").write_text(private, encoding="utf-8")
        self.old()
        self.compose("- ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro",
                     "# - ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro")
        self.assertEqual(self.check()["level"], OK, "left over: no Compose file mounts it")
        for mount in ("- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro",
                      "- ./.nginx:/etc/nginx/templates:ro", "- source: ./.nginx/"):
            with self.subTest(mount=mount):
                self.compose("- ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro", mount)
                self.assertEqual(self.check()["level"], FAIL)

    def test_a_mount_that_is_not_found_counts_every_file_without_the_new_folder(self):
        self.compose("- ./.nginx/maintenance.html:/usr/share/nginx/html/dlux-maintenance.html:ro")
        self.old()
        self.assertEqual(self.check()["level"], FAIL)

    def test_a_file_that_was_closed_or_asks_the_app_is_judged_like_the_others(self):
        self.compose("- ./.nginx/nginx.conf:/etc/nginx/conf.d/default.conf:ro")
        self.old("nginx.conf", OLD_NGINX.replace("alias /app/media/;", "return 404;"))
        self.assertEqual(self.check()["level"], WARN)
        self.old("nginx.conf", media.migrate_nginx(LEGACY_NGINX))
        result = self.check()
        self.assertEqual(result["level"], FAIL, "the serving headers are missing")
        self.assertNotIn("check --fix", result["fix"])
        self.assertIn("./start.sh restart nginx", result["fix"])

    def test_it_is_never_rewritten(self):
        self.compose("- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro")
        self.old()
        state = media.inspect(self.root)
        self.assertEqual((state["exposed"], state["rewritable"], state["old"]), (True, [], [".nginx/default.conf.template"]))
        self.assertEqual(media._plan(self.root.resolve(), ["compose.yml"])[1], {})

    def test_the_file_check_says_it_too(self):
        from composer import file_check

        self.compose("- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro")
        self.old()
        text = (self.root / "compose.yml").read_text(encoding="utf-8")
        results = [entry for entry in file_check._proxy(self.root, "compose.yml", text) if entry["name"] == "stored-files"]
        self.assertEqual([entry["level"] for entry in results], [FAIL])
        self.assertIn("'return 404;'", results[0]["fix"])
        self.old(text=OLD_NGINX + "}\n")
        self.assertIn(".nginx/default.conf.template has a brace", file_check._proxy(self.root, "compose.yml", text)[0]["message"])

    def new_folder(self):
        (self.root / ".proxy").mkdir(exist_ok=True)
        private = media.harden(media.migrate_caddyfile(LEGACY_CADDY), "caddy")
        (self.root / ".proxy" / "Caddyfile").write_text(private, encoding="utf-8")

    def write_compose(self, text, name="compose.yml"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_only_the_active_compose_files_and_no_comment_or_other_name_count(self):
        self.new_folder()
        self.old()
        mount = "- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro"
        caddy = "- ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro"
        old_file = f"services:\n  nginx:\n    volumes:\n      {mount}\n"
        for name in ("compose.old.yml", "docker-compose.yml"):
            self.compose(caddy)
            self.write_compose(old_file, name)
            self.assertEqual(self.check()["level"], OK, name)
        for line in (f"{caddy} # was ./.nginx/default.conf.template", "- ./my.nginx/default.conf.template:/x", "- ./.nginx-old:/x"):
            self.compose(caddy, line)
            self.assertEqual(self.check()["level"], OK, line)
        launcher = DockerComposeLauncher()
        launcher.active_compose_files = ["compose.yml", "compose.dev.yml"]
        self.write_compose(old_file, "compose.dev.yml")
        with patch.object(launcher, "_running_dlux_version", return_value=None):
            self.assertEqual(launcher._check_media_privacy()["level"], FAIL, "an active override counts")

    def test_a_folder_left_over_in_a_project_with_another_proxy_is_no_finding(self):
        self.old()
        for service in ("caddy:\n    image: caddy:2\n    volumes:\n      - ./caddy/Caddyfile:/etc/caddy/Caddyfile:ro",
                        "traefik:\n    image: traefik:v3",
                        "nginx:\n    image: nginx:1.30\n    volumes:\n      - ./deploy/site.conf:/etc/nginx/conf.d/default.conf:ro"):
            with self.subTest(service=service):
                self.write_compose(f'services:\n  web:\n    environment:\n      ALLOWED_HOSTS: "web,nginx"\n  {service}\n')
                self.assertEqual(self.check()["level"], OK)
                self.assertEqual(media.inspect(self.root)["files"], {})

    def test_a_mount_written_elsewhere_or_in_a_variable_is_found_beside_the_new_folder(self):
        self.new_folder()
        self.old()
        caddy = "services:\n  caddy:\n    volumes:\n      - ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro\n"
        mount = "- ../.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro"
        self.write_compose(f"services:\n  nginx:\n    volumes:\n      {mount}\n", "docker/nginx.yml")
        self.write_compose("services:\n  jobs:\n    image: jobs\n", "docker/jobs.yml")
        nginx = "  nginx:\n    volumes:\n"
        for text, level in (
            ("include:\n  - docker/nginx.yml\n" + caddy, FAIL),
            ("include:\n  - path: docker/nginx.yml\n" + caddy, FAIL),
            ("include: [docker/jobs.yml, docker/nginx.yml]\n" + caddy, FAIL),
            ("include:\n  - docker/jobs.yml\n" + caddy, OK),
            ("include:\n  - docker/not_here.yml\n" + caddy, FAIL),
            ("include:\n  - ${EXTRA}\n" + caddy, FAIL),
            ("services:\n  proxy:\n    extends:\n      file: docker/nginx.yml\n      service: nginx\n", FAIL),
            (caddy + "  proxy:\n    extends: {service: nginx, file: docker/nginx.yml}\n", FAIL),
            (caddy + "  proxy:\n    extends:\n      service: x\n      file: ${EXTRA}\n", FAIL),
            (caddy + "  proxy:\n    extends:\n      service: jobs\n      file: docker/jobs.yml\n", OK),
            (caddy + nginx + "      - ${NGINX_TEMPLATE}:/etc/nginx/templates/default.conf.template:ro\n", FAIL),
            (caddy + nginx + "      - type: bind\n        source: ${NGINX_TEMPLATE:?set it}\n        target: /etc/nginx/templates/x\n", FAIL),
            (caddy + nginx + "      - ${PWD}/.proxy/x.conf:/etc/nginx/conf.d/default.conf:ro\n", OK),
        ):
            with self.subTest(text=text):
                self.write_compose(text)
                self.assertEqual(self.check()["level"], level)

    def test_a_configuration_from_a_variable_is_found_in_every_spelling(self):
        self.old()
        target = "/etc/nginx/templates/default.conf.template"
        for mount, level in (
            ("\n      - ${X}:" + target + ":ro", FAIL),
            ('\n      - "${X:?set it}:' + target + '"', FAIL),
            ("\n      - $X:/etc/nginx:ro", FAIL),
            (' ["${X}:' + target + ':ro"]', FAIL),
            ("\n      - ${NGINX_DIR}/default.conf.template:" + target, FAIL),
            ("\n      - ./${NGINX_DIR}/default.conf.template:" + target, FAIL),
            ("\n      - ./${X}:" + target, FAIL),
            ("\n      - ${X}/:/etc/nginx/templates/", FAIL),
            ("\n      - ${X}/${Y}:" + target, FAIL),
            ("\n      - ${X:-}:" + target, FAIL),
            ("\n      - ${X:-${Y}}:" + target, FAIL),
            ("\n      - type: bind\n        source: ./${X}/\n        bind: {create_host_path: false}\n        target: " + target, FAIL),
            (" []\n    configs:\n      - source: site\n        target: " + target + "\nconfigs:\n  site:\n    file: ${X}", FAIL),
            (" []\n    configs:\n      - source: site\n        target: " + target + "\nconfigs:\n  site:\n    file: ./site.conf", OK),
            ("\n      - ${X}/site.conf:" + target, OK),
            ("\n      - ./site.conf:/opt/bitnami/nginx/conf/server_blocks/site.conf", OK),
            ("\n      - ./site.conf:/etc/nginx/sites-enabled/default", OK),
            ("\n      - ./own.conf:/usr/local/openresty/nginx/conf/nginx.conf", OK),
            ("\n      - ./.nginx/nginx.conf:/etc/nginx/nginx.conf:ro\n      - ${X}:" + target, FAIL),
            ("\n      - conf:/etc/nginx/conf.d\nvolumes:\n  conf:\n  data:\n    driver_opts:\n      device: ${DATA_DIR}/pg", OK),
            ("\n      - conf:/etc/nginx/conf.d\nvolumes:\n  conf:\nsecrets:\n  db:\n    file: ${SECRETS_DIR}/db.txt", OK),
            ("\n      - conf:/etc/nginx/conf.d\nvolumes:\n  conf:\n    driver_opts:\n      device: ${X}", FAIL),
            ("\n      - type: bind\n        target: " + target + "\n        source: ${X}", FAIL),
            ("\n      - type: bind\n        source: ${X}\n        read_only: true\n        target: " + target, FAIL),
            ('\n      - {type: bind, source: "${X}", target: ' + target + "}", FAIL),
            ("\n      - ./site.conf:" + target, OK),
            ("\n      - ${X:-./site.conf}:" + target, OK),
            ("\n      - ./site.conf:" + target + "\n      - ${CERT_DIR}:/etc/nginx/certs:ro", OK),
            ("\n      - ./site.conf:" + target + "\n      - type: bind\n        source: ${CERT_DIR}\n        target: /etc/nginx/ssl", OK),
        ):
            with self.subTest(mount=mount):
                self.write_compose(f"services:\n  nginx:\n    image: nginx:1.30\n    volumes:{mount}\n")
                self.assertEqual(self.check()["level"], level)

    def test_a_part_is_followed_in_every_spelling(self):
        self.new_folder()
        self.old()
        self.write_compose("services:\n  jobs:\n    image: x\n", "docker/jobs.yml")
        for name, up in ((".nginx/compose.yml", "./"), (".nginx/parts/compose.yml", "../")):
            self.write_compose(f"services:\n  nginx:\n    volumes:\n      - {up}default.conf.template:/etc/nginx/templates/x\n", name)
        self.write_compose("services:\n  nginx:\n    volumes:\n      - ../.nginx/default.conf.template:/etc/nginx/templates/x\n", "docker/nginx.yml")
        caddy = "services:\n  caddy:\n    volumes:\n      - ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro\n"
        for text in (
            "\ufeffinclude:\n  - docker/nginx.yml\n" + caddy,
            '"include":\n  - docker/nginx.yml\n' + caddy,
            caddy + "include: [docker/nginx.yml]\n",
            caddy + "  proxy:\n    extends: &proxy\n      file: docker/nginx.yml\n      service: nginx\n",
            "x-proxy: &proxy\n  file: docker/nginx.yml\n  service: nginx\n" + caddy + "  proxy:\n    extends: *proxy\n",
            caddy + '  proxy: {"extends": {"service": "nginx", "file": "docker/nginx.yml"}}\n',
            caddy + "include:\n  - oci://registry.example/shop:1\n",
            caddy + "include:\n  - docker/jobs.yml\n  - ${EXTRA}\n",
            caddy + "include:\n  - .nginx/compose.yml\n",
            caddy + "  proxy:\n    extends: {file: .nginx/parts/compose.yml, service: nginx}\n",
        ):
            with self.subTest(text=text):
                self.write_compose(text)
                self.assertEqual(self.check()["level"], FAIL)
        for text, why in (
            (caddy + "  jobs:\n    volumes: [./docker/nginx.yml:/app/nginx.yml]\n", "a file that is only mounted is no part of the stack"),
            (caddy + "  jobs:\n    extends: {service: caddy}\nsecrets:\n  db:\n    file: ${SECRETS}/db.txt\n", "a secret is none either"),
            *((caddy + "  jobs:\n    extends: {service: caddy}\n    " + line + "\n", "a file inside a container is none either") for line in (
                "command: ['--config.file=/etc/prometheus/prometheus.yml']", "command: --config conf/app.yml",
                "environment:\n      - CONFIG=config.yml", 'logging: {options: {max-file: "${LOG_FILES}"}}')),
        ):
            self.write_compose(text)
            self.assertEqual(self.check()["level"], OK, why)

    def test_compose_files_that_name_each_other_end(self):
        self.new_folder()
        self.old()
        base = "services:\n  caddy:\n    volumes:\n      - ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro\n"
        self.write_compose("include: [x/compose.yml, y/compose.yml]\n" + base)
        for name in ("x", "y"):
            (self.root / name).mkdir()
            self.write_compose("services:\n  app:\n    extends: {file: ../compose.yml, service: base}\n", f"{name}/compose.yml")
        self.assertEqual(self.check()["level"], OK)

    def test_certificates_from_a_variable_do_not_bring_a_left_over_file_back(self):
        from composer.stack_layout import layout_schema

        (self.root / ".proxy").mkdir()
        (self.root / ".proxy" / "default.conf.template").write_text(
            media.harden(media.migrate_nginx(LEGACY_NGINX), "nginx"), encoding="utf-8")
        self.old()
        self.compose("- ./.proxy/default.conf.template:/etc/nginx/templates/default.conf.template:ro",
                     '- "${CERT_DIR:?set it}:/etc/nginx/certs:ro"')
        self.assertEqual(self.check()["level"], OK)
        self.assertEqual(layout_schema(self.root, ["compose.yml"])[0], 4)

    def test_an_unused_new_folder_does_not_hide_an_nginx_without_a_shown_configuration(self):
        self.new_folder()
        self.old()
        self.write_compose("services:\n  nginx:\n    build: {context: ., dockerfile: docker/nginx.Dockerfile}\n")
        self.assertEqual(self.check()["level"], FAIL)

    def test_a_network_or_label_named_nginx_is_no_nginx(self):
        self.old()
        for text in ("services:\n  web:\n    networks: [internal, nginx]\nnetworks:\n  internal:\n  nginx:\n    external: true\n",
                     "services:\n  web:\n    networks:\n      nginx:\n        aliases: [shop]\nnetworks:\n  nginx:\n",
                     "networks:\n  nginx:\n    external: true\nservices:\n  web:\n    labels:\n      nginx: x\n"):
            with self.subTest(text=text):
                self.write_compose(text)
                self.assertEqual(self.check()["level"], OK)
        self.write_compose('services:\n    web:\n        image: x\n    "nginx":\n        image: own/proxy\n')
        self.assertEqual(self.check()["level"], FAIL)

    def test_a_closed_file_is_told_to_make_way_not_to_take_blocks_it_cannot_run(self):
        from composer import file_check

        self.compose("- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro")
        self.old(text=OLD_NGINX.replace("alias /app/media/;", "return 404;"))
        result = self.check()
        self.assertEqual(result["level"], WARN)
        self.assertIn("has to be replaced by hand (docs/proxy.md", result["fix"])
        results = file_check._proxy(self.root, "compose.yml", (self.root / "compose.yml").read_text(encoding="utf-8"))
        self.assertEqual([(entry["level"], entry["name"]) for entry in results], [(WARN, "stored-files")])
        self.assertIn("has to be replaced by hand (docs/proxy.md", results[0]["fix"])

    def test_the_file_check_gives_steps_that_change_something(self):
        from composer import file_check

        self.write_compose("services:\n  web:\n    image: x\n  worker:\n    image: x\n  nginx:\n    volumes:\n"
                           "      - ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro\n")
        self.old()
        found = {entry["name"]: entry for entry in file_check.inspect(str(self.root), "1.19.4")}
        self.assertEqual(found["stack-schema"]["level"], FAIL)
        self.assertTrue(found["stack-schema"]["fix"].startswith("First: .nginx/default.conf.template is from before"))
        self.old(text=media.migrate_nginx(LEGACY_NGINX))
        gaps = next(entry for entry in file_check.inspect(str(self.root), "1.19.4") if entry["name"] == "stored-files")
        self.assertIn("by hand", gaps["fix"])
        self.assertNotIn("check --fix", gaps["fix"])

    def test_the_update_advice_names_the_proxy_instead_of_a_repair_that_changes_nothing(self):
        from composer.dlux_package_cli.availability import stack_schema_way_out

        runtime = SimpleNamespace(exists=lambda: True, quarantined_versions=lambda: [],
                                  read_active=lambda: {"version": self.running, "source": "volume"})
        message = "DjangoLux 1.19.4 needs stack schema 5 (this stack is unstamped): run './start.sh check --fix' first."
        self.compose("- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro")
        for text, why in ((OLD_NGINX, "has to be replaced by hand"),
                          (OLD_NGINX.replace("alias /app/media/;", "return 404;"), "has to be replaced by hand")):
            self.old(text=text)
            for self.running, stone, first in (("1.16.2", None, "'check --fix' cannot"), ("1.4.8", "1.15.5", "dlux update --version 1.15.5' first"),
                                               ("1.4.8", None, "Put the project image on DjangoLux 1.15.3 or later first")):
                with self.subTest(why=why, running=self.running, stone=stone), \
                        patch("composer.dlux_upgrade_path.stone_search.stepping_stone", return_value=stone):
                    advice = stack_schema_way_out(message, runtime, channel="stable")
                    self.assertIn(why, advice)
                    self.assertIn(first, advice)
                    self.assertNotIn("brings this stack to schema", advice)
        self.new_folder()
        self.compose("- ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro")
        self.running = "1.16.2"
        with patch("composer.dlux_upgrade_path.stone_search.stepping_stone", return_value=None):
            self.assertIn("(it brings this stack to schema 5)", stack_schema_way_out(message, runtime, channel="stable"))
            self.write_compose("services:\n  nginx:\n    volumes: [./.nginx/default.conf.template:/etc/nginx/templates/x]\n", "compose.prod.yml")
            self.assertIn("has to be replaced by hand",
                          stack_schema_way_out(message, runtime, channel="stable", compose_files=["compose.prod.yml"]))

    def test_a_left_over_file_does_not_stop_the_repairs(self):
        from composer.proxy_cleanup import inspect_legacy_proxy_routes, proxy_route_updates

        self.new_folder()
        own = OLD_NGINX.replace("proxy_pass http://pgadmin:80/;", "set $pg pgadmin; proxy_pass http://$pg:80;")
        self.old(text=own)
        self.compose("- ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro")
        self.assertEqual(inspect_legacy_proxy_routes("."), {"recognized": [], "unsupported": []})
        self.assertEqual(proxy_route_updates(self.root), ({}, []))
        self.compose("- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro")
        self.assertEqual(inspect_legacy_proxy_routes(".")["unsupported"], [".nginx/default.conf.template"])

    def test_a_worker_on_an_image_without_one_is_named_whatever_the_proxy_file(self):
        stack = ("services:\n  worker:\n    command: [python, manage.py, dlux_worker]\n  nginx:\n    volumes:\n"
                 "      - ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro\n")
        self.write_compose(stack)
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "worker", "nginx"]
        for text in (OLD_NGINX, OLD_NGINX.replace("alias /app/media/;", "return 404;")):
            self.old(text=text)
            with patch.object(launcher, "_running_dlux_version", return_value=(1, 15, 5)):
                result = launcher._check_image_floor()
                self.assertEqual(result["level"], FAIL)
                self.assertIn("1.16.0 or later for the worker service", result["message"])
            with patch.object(launcher, "_running_dlux_version", return_value=(1, 16, 0)):
                self.assertIsNone(launcher._check_image_floor())
        self.write_compose(stack.replace("dlux_worker", "rqworker # not dlux_worker"))
        with patch.object(launcher, "_running_dlux_version", return_value=(1, 15, 5)):
            self.assertIsNone(launcher._check_image_floor(), "the project's own service")

    def test_a_repository_that_owns_the_files_keeps_the_step_that_closes_the_folder(self):
        from composer import stack_files

        self.compose("- ./.nginx/default.conf.template:/etc/nginx/templates/default.conf.template:ro")
        self.old()
        alone = self.check((1, 19, 4))
        (self.root / ".proxy").mkdir()
        (self.root / ".proxy" / "Caddyfile").write_text(LEGACY_CADDY, encoding="utf-8")
        both = self.check((1, 19, 4))
        self.assertIn("check --fix", both["fix"])
        stack_files.redirect([alone, both])
        self.assertIn("'return 404;'", alone["fix"])
        self.assertIn(stack_files.IN_THE_REPOSITORY, both["fix"])
        for result in (alone, both):
            self.assertIn("close /media/ in .nginx/default.conf.template by hand", result["manual"])
            self.assertIn(stack_files.THERE_TOO, result["fix"])

    def test_the_old_pgadmin_route_is_found_under_both_names(self):
        from composer.proxy_cleanup import inspect_legacy_proxy_routes

        self.old()
        self.old("nginx.conf")
        self.assertEqual(inspect_legacy_proxy_routes(".")["recognized"],
                         [".nginx/default.conf.template", ".nginx/nginx.conf"])


class ServingHeaderPlanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".proxy").mkdir()
        (self.root / ".proxy" / "Caddyfile").write_text(SCHEMA_4_CADDY, encoding="utf-8")
        (self.root / ".proxy" / "default.conf.template").write_text(SCHEMA_4_NGINX, encoding="utf-8")
        (self.root / "compose.yml").write_text('x-environment: &env\n  DLUX_STACK_SCHEMA: "5"\n', encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_inspect_lists_the_gaps_and_what_can_be_fixed(self):
        state = media.inspect(self.root)
        self.assertFalse(state["exposed"])
        self.assertEqual(state["gaps"], {".proxy/Caddyfile": ALL_GAPS, ".proxy/default.conf.template": ALL_GAPS})
        self.assertEqual(state["hardenable"], [".proxy/Caddyfile", ".proxy/default.conf.template"])

    def test_the_plan_hardens_both_files_and_restamps_nothing(self):
        _sources, updates = media._plan(self.root.resolve(), ["compose.yml"])
        self.assertEqual(sorted(path.name for path in updates), ["Caddyfile", "default.conf.template"])
        for path, text in updates.items():
            self.assertEqual(media.serving_gaps(text, "caddy" if path.name == "Caddyfile" else "nginx"), [])

    def test_a_hardened_stack_plans_nothing(self):
        for name, kind in (("Caddyfile", "caddy"), ("default.conf.template", "nginx")):
            path = self.root / ".proxy" / name
            path.write_text(media.harden(path.read_text(encoding="utf-8"), kind), encoding="utf-8")
        self.assertEqual(media._plan(self.root.resolve(), ["compose.yml"])[1], {})
        self.assertEqual(media.inspect(self.root)["gaps"], {})
