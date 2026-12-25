"""Who a proxy file lets read the media folder, and a stack file with a letter that is not UTF-8."""

import itertools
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


#: The generated check, for a route of the project's own.
ASK = "\t\t\tforward_auth web:8000 {\n\t\t\t\turi /sys/files/media-access/\n\t\t\t}\n"
SENT = ('\t\t\theader X-Content-Type-Options nosniff\n\t\t\theader {\n\t\t\t\tContent-Security-Policy "default-src \'none\'; sandbox"\n'
        "\t\t\t\t+Content-Disposition attachment\n\t\t\t}\n")
ALL_THREE = ["X-Content-Type-Options", "Content-Security-Policy", "Content-Disposition"]


def caddy_route(inner, opening="handle_path /files/*", root="/app/media"):
    return f"\t\t{opening} {{\n{inner}\t\t\troot * {root}\n\t\t\tfile_server\n\t\t}}\n"


def nginx_route(inner, opening="location ~ ^/media/", place="root /app;"):
    return f"    {opening} {{\n{inner}        {place}\n    }}\n"


NGINX_ASK = "        auth_request /_dlux_media_access;\n"
NGINX_SENT = ('        add_header X-Content-Type-Options "nosniff";\n        add_header Content-Security-Policy $dlux_media_csp;\n'
              "        add_header Content-Disposition $dlux_media_disposition;\n")
SNIPPET = "\t\t\timport dlux_media_headers\n"
NO_DOWNLOAD = "\t\t\theader X-Content-Type-Options nosniff\n\t\t\theader Content-Security-Policy sandbox\n"
WEAKER = "\t\t\theader Content-Disposition inline\n\t\t\theader Content-Security-Policy \"frame-ancestors 'self'\"\n"


class OwnRouteTests(unittest.TestCase):
    """A route of the project's own that hands out stored files: which of the generated routes' headers does it send?"""

    def missing(self, text, kind="caddy"):
        return [entry.missing for entry in media_migration.own_routes(text, kind)]

    def test_the_generated_files_have_no_route_of_their_own(self):
        for text, kind in ((PRIVATE_CADDY, "caddy"), (PRIVATE_NGINX, "nginx"),
                           (media_migration.migrate_caddyfile(LEGACY_CADDY), "caddy"),
                           (media_migration.migrate_nginx(LEGACY_NGINX), "nginx")):
            with self.subTest(kind):
                self.assertEqual(self.missing(text, kind), [])

    def test_caddy_routes(self):
        asks_by_hand = ("\t\treverse_proxy web:8000 {\n\t\t\trewrite /sys/files/media-access/\n\t\t\t@ok status 2xx\n"
                        "\t\t\thandle_response @ok {\n\t\t\t\troot * /app/media\n\t\t\t\tfile_server\n\t\t\t}\n\t\t}\n")
        copied = asks_by_hand.replace("\t\t\t\troot", "\t\t\t\tcopy_response_headers%s\n\t\t\t\troot")
        for name, text, expected in (
            ("no header", in_app_site(caddy_route(ASK)), [ALL_THREE]),
            ("every header", in_app_site(caddy_route(ASK + SENT)), []),
            ("the generated snippet", in_app_site(caddy_route(ASK + "\t\t\timport dlux_media_headers\n")), []),
            ("one header", in_app_site(caddy_route(ASK + "\t\t\theader X-Content-Type-Options nosniff\n")), [ALL_THREE[1:]]),
            ("a header taken away", in_app_site(caddy_route(ASK + SENT + "\t\t\theader -Content-Disposition\n")), [ALL_THREE[2:]]),
            ("the folder above", in_app_site(caddy_route(ASK, "handle /media/reports/*", "/app")), [ALL_THREE]),
            ("a folder mounted elsewhere", in_app_site(caddy_route(ASK, root="{$MEDIA_ROOT}")), [ALL_THREE]),
            ("a part of the folder", in_app_site(caddy_route("", "handle_path /g/*", "/app/media/gallery")), [ALL_THREE]),
            ("a check written out", in_app_site(asks_by_hand), [ALL_THREE]),
            ("a site's headers", PRIVATE_CADDY + "b.example.com {\n" + SENT + caddy_route(ASK) + "}\n", []),
            ("a site's headers for another path",
             PRIVATE_CADDY + "b.example.com {\n\t\theader /static/* X-Content-Type-Options nosniff\n" + caddy_route(ASK) + "}\n", [ALL_THREE]),
            ("a site's headers for another path by name",
             PRIVATE_CADDY + "b.example.com {\n\t\t@static path /static/*\n\t\theader @static X-Content-Type-Options nosniff\n"
             + caddy_route(ASK) + "}\n", [ALL_THREE]),
            ("the exception for PDF", in_app_site(caddy_route(
                ASK + SENT + "\t\t\t@pdf path *.pdf\n\t\t\theader @pdf -Content-Security-Policy\n")), []),
            ("a media path beside another", in_app_site(
                "\t\t@both path /static/* /media/reports/*\n" + caddy_route(ASK, "handle @both", "/app")), [ALL_THREE]),
            ("an address changed on the way", in_app_site(caddy_route(ASK + "\t\t\turi replace /files/ /media/\n", "handle /files/*", "/app")), [ALL_THREE]),
            ("two folders", in_app_site("\t\thandle /x/* {\n\t\t\troot * /srv/www\n\t\t\troot /x/* /app/media\n\t\t\tfile_server\n\t\t}\n"), [ALL_THREE]),
            ("headers a route never reaches", in_app_site(
                "\t\troute /files/* {\n\t\t\turi strip_prefix /files\n" + ASK + "\t\t\troot * /app/media\n\t\t\tfile_server\n" + SENT + "\t\t}\n"), [ALL_THREE]),
            ("headers a route sends", in_app_site(
                "\t\troute /files/* {\n\t\t\turi strip_prefix /files\n" + ASK + SENT + "\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n"), []),
            ("values that protect nothing", in_app_site(caddy_route(
                ASK + '\t\t\theader X-Content-Type-Options nosniff\n\t\t\theader Content-Security-Policy "frame-ancestors \'self\'"\n'
                "\t\t\theader Content-Disposition inline\n")), [ALL_THREE[1:]]),
            ("a check for the whole site", PRIVATE_CADDY + "b.example.com {\n" + ASK + "\troot * {$MEDIA_ROOT}\n\tfile_server\n}\n", [ALL_THREE]),
            ("static files", in_app_site(caddy_route("", "handle_path /pictures/*", "/app/staticfiles")), []),
            ("static files by the directive's own path",
             PRIVATE_CADDY + "b.example.com {\n\troot * /app\n\tfile_server /static/*\n\treverse_proxy web:8000\n}\n", []),
            ("static files by name",
             PRIVATE_CADDY + "b.example.com {\n\t@static path /static/*\n\troot * /app\n\tfile_server @static\n}\n", []),
            ("a media path of the directive's own",
             PRIVATE_CADDY + "b.example.com {\n" + ASK + "\troot * /app\n\tfile_server /media/*\n}\n", [ALL_THREE]),
            ("an error page", PRIVATE_CADDY + "b.example.com {\n\troot * /app\n\thandle_errors {\n\t\trewrite * /static/down.html\n"
             "\t\tfile_server\n\t}\n\treverse_proxy web:8000\n}\n", []),
            ("a file the app sends", in_app_site(
                "\t\tintercept {\n\t\t\t@a header X-Accel-Redirect *\n\t\t\thandle_response @a {\n\t\t\t\troot * /app/media\n"
                "\t\t\t\trewrite * {resp.header.X-Accel-Redirect}\n\t\t\t\tfile_server\n\t\t\t}\n\t\t}\n"), []),
            ("the snippet's values overwritten", in_app_site(caddy_route(ASK + SNIPPET + WEAKER)), [ALL_THREE[1:]]),
            ("overwritten from above", in_app_site(caddy_route(ASK + WEAKER + SNIPPET)), [ALL_THREE[1:]]),
            ("a site's values overwritten", PRIVATE_CADDY + "b.example.com {\n" + SENT + caddy_route(ASK + WEAKER) + "}\n", [ALL_THREE[1:]]),
            ("weaker for one kind of file", in_app_site(caddy_route(
                ASK + SNIPPET + "\t\t\t@png path *.png\n\t\t\theader @png Content-Disposition inline\n")), []),
            ("pictures only", in_app_site("\t\t@img path /media/a/*.png /media/a/*.webp\n" + caddy_route(
                ASK + NO_DOWNLOAD, "handle @img", "/app")), []),
            ("pictures or pages", in_app_site("\t\t@img path /media/a/*.png /media/a/*.html\n" + caddy_route(
                ASK + NO_DOWNLOAD, "handle @img", "/app")), [ALL_THREE[2:]]),
            ("PDF only", in_app_site("\t\t@pdf path /media/reports/*.pdf\n" + caddy_route(
                ASK + SENT.splitlines(True)[0], "handle @pdf", "/app")), []),
            ("one picture", in_app_site(caddy_route("", "handle /favicon.ico", "/app/media/dlux/branding")), []),
            ("one page", in_app_site(caddy_route("", "handle /help.html", "/app/media/help")), [ALL_THREE]),
            ("a path the route took off", in_app_site(caddy_route(ASK + SENT.replace("header ", "header /files/* "))), [ALL_THREE]),
            ("a path a route line took off", in_app_site(
                "\t\troute /files/* {\n\t\t\turi strip_prefix /files\n" + ASK + SENT.replace("header ", "header /files/* ")
                + "\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n"), [ALL_THREE]),
            ("the path before it is taken off", in_app_site(
                "\t\troute /files/* {\n" + SENT.replace("header ", "header /files/* ") + "\t\t\turi strip_prefix /files\n" + ASK
                + "\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n"), []),
            ("a site's headers beside a path with no slash", PRIVATE_CADDY + "b.example.com {\n" + SENT.replace("header ", "header /files/* ")
             + caddy_route(ASK, "handle_path /files*") + "}\n", []),
            ("names with a colon", in_app_site(caddy_route(
                ASK + "\t\t\theader {\n\t\t\t\tX-Content-Type-Options: nosniff\n\t\t\t\tContent-Security-Policy: sandbox\n"
                "\t\t\t\tContent-Disposition: attachment\n\t\t\t}\n")), []),
            ("the app's headers, one of them", in_app_site(copied % " {\n\t\t\t\t\tinclude Content-Disposition\n\t\t\t\t}"), [ALL_THREE[:2]]),
            ("the app's headers", in_app_site(copied % ""), []),
            ("the folder above, another path", in_app_site(caddy_route("", "handle /static/*", "/app")), []),
        ):
            with self.subTest(name):
                self.assertEqual(self.missing(text), expected)

    def test_a_site_kept_in_a_snippet_is_the_generated_one_wherever_it_is_imported(self):
        bare = media_migration.migrate_caddyfile(LEGACY_CADDY)
        opening = "{$CADDY_SITE_ADDRESS::80} {"
        self.assertIn(opening + "\n", bare)
        for text in (bare, PRIVATE_CADDY):
            kept = text.replace(opening + "\n", "(the_app) {\n", 1) + "a.example.com {\n\timport the_app\n}\nb.example.com {\n\timport the_app\n}\n"
            self.assertEqual(self.missing(kept), [])
        own = in_app_site(caddy_route(ASK)).replace(opening + "\n", "(the_app) {\n", 1) + "a.example.com {\n\timport the_app\n}\n"
        entry, = media_migration.own_routes(own, "caddy")
        self.assertEqual(entry.where, "a.example.com")
        before = own.splitlines()[:entry.line]
        self.assertEqual((before[-1].strip(), before[-2].strip()), ("file_server", "root * /app/media"), "its line in the snippet")

    def test_nginx_locations(self):
        for name, location, expected in (
            ("no header", nginx_route(NGINX_ASK), [ALL_THREE]),
            ("every header", nginx_route(NGINX_ASK + NGINX_SENT), []),
            ("one header", nginx_route(NGINX_ASK + '        add_header X-Content-Type-Options "nosniff";\n'), [ALL_THREE[1:]]),
            ("another address", nginx_route(NGINX_ASK, "location /files/", "alias /app/media/;"), [ALL_THREE]),
            ("a folder mounted elsewhere", nginx_route(NGINX_ASK, "location /files/", "alias /srv/uploads/;"), [ALL_THREE]),
            ("another check", nginx_route("        auth_request /office;\n", "location /plans/", "alias /srv/plans/;"), []),
            ("static files", nginx_route("", "location /pictures/", "alias /app/staticfiles/;"), []),
            ("sent for the app", nginx_route("        internal;\n", "location /inner/", "alias /app/media/;"), [ALL_THREE[:2]]),
            ("sent for the app with what nginx drops", nginx_route(
                "        internal;\n        add_header X-Content-Type-Options $upstream_http_x_content_type_options;\n"
                "        add_header Content-Security-Policy $upstream_http_content_security_policy;\n", "location /inner/", "alias /app/media/;"), []),
            ("pictures only", nginx_route(NGINX_ASK + "".join(NGINX_SENT.splitlines(True)[:2]), r"location ~* ^/media/.*\.(png|jpe?g|webp)$"), []),
            ("pictures or pages", nginx_route(NGINX_ASK + "".join(NGINX_SENT.splitlines(True)[:2]), r"location ~* ^/media/.*\.(png|html?)$"), [ALL_THREE[2:]]),
            ("PDF only", nginx_route(NGINX_ASK + NGINX_SENT.splitlines(True)[0], r"location ~ ^/media/.*\.pdf$"), []),
            ("PDF or any other", nginx_route(NGINX_ASK + NGINX_SENT.splitlines(True)[0], r"location ~ ^/media/a/|\.pdf$"), [ALL_THREE[1:]]),
            ("one picture", nginx_route("", "location = /favicon.ico", "alias /app/media/dlux/branding/favicon.ico;"), []),
            ("a location inside another", nginx_route(
                NGINX_ASK + NGINX_SENT + "        location /files/open/ {\n            add_header Cache-Control no-store;\n        }\n",
                "location /files/", "alias /app/media/;"), [ALL_THREE]),
            ("refused to everyone", nginx_route("        deny all;\n", "location ~ /\\.", "root /app;"), []),
        ):
            with self.subTest(name):
                self.assertEqual(self.missing(in_server(location), "nginx"), expected)

    def test_nginx_takes_a_server_s_headers_only_where_the_location_sets_none(self):
        server = PRIVATE_NGINX.replace("server {\n", "server {\n" + NGINX_SENT, 1)
        self.assertNotEqual(server, PRIVATE_NGINX)
        for inner, expected in (("", []), ("        add_header Cache-Control no-store;\n", [ALL_THREE])):
            with self.subTest(inner):
                text = server.replace("    location / {", nginx_route(NGINX_ASK + inner) + "    location / {")
                self.assertEqual(self.missing(text, "nginx"), expected)

    def test_nginx_takes_the_server_s_check_unless_the_location_turns_it_off(self):
        server = PRIVATE_NGINX.replace("server {\n", "server {\n" + NGINX_ASK, 1)
        for inner, expected in (("", [ALL_THREE]), ("        auth_request off;\n", [])):
            with self.subTest(inner):
                location = nginx_route(inner, "location /files/", "alias /srv/uploads/;")
                self.assertEqual(self.missing(server.replace("    location / {", location + "    location / {"), "nginx"), expected)

    def test_a_snippet_that_imports_another_is_read_as_one_block(self):
        ask = "\t\tforward_auth web:8000 {\n\t\t\turi /sys/files/media-access/\n\t\t}\n"
        for brings, expected in (("dlux_media_headers", []), ("nothing", [ALL_THREE])):
            for order in itertools.permutations((ask, "\t\troot * /app/media\n", f"\t\timport {brings}\n")):
                with self.subTest(brings=brings, order=[line.split()[0] for line in order]):
                    text = (PRIVATE_CADDY + "(nothing) {\n\theader Cache-Control no-store\n}\n(files) {\n\thandle_path /files/* {\n"
                            + "".join(order) + "\t\tfile_server\n\t}\n}\nb.example.com {\n\timport files\n}\n")
                    self.assertEqual(self.missing(text), expected)
                    self.assertEqual(media_migration.open_routes(text, "caddy"), [], "it asks the app")

    def test_a_generated_route_that_never_reaches_its_headers_is_named_too(self):
        early = PRIVATE_CADDY.replace("\t\t\t\timport dlux_media_headers\n\t\t\t\tfile_server\n", "\t\t\t\tfile_server\n\t\t\t\timport dlux_media_headers\n")
        self.assertNotEqual(early, PRIVATE_CADDY)
        self.assertEqual((media_migration.serving_gaps(early, "caddy"), self.missing(early)), ([], [ALL_THREE]))

    def test_a_file_that_asks_the_app_and_shows_no_route_is_not_called_fine(self):
        text = "example.com {\n\timport media_from_elsewhere\n\t# below\n\trespond /sys/files/media-access/ 404\n}\n"
        entry, = media_migration.own_routes(text, "caddy")
        self.assertEqual((entry.where, entry.missing), ("", ALL_THREE))


class OwnRouteCheckTests(_Folder):
    def test_check_and_check_files_warn_with_the_file_the_line_and_the_headers(self):
        self.write(".proxy/Caddyfile", in_app_site(caddy_route(ASK + "\t\t\theader X-Content-Type-Options nosniff\n")))
        line = next(n for n, text in enumerate((self.root / ".proxy/Caddyfile").read_text().splitlines(), 1) if "handle_path /files/" in text)
        result = self.launcher._check_media_privacy()
        self.assertEqual(result["level"], WARN)
        for said in (f".proxy/Caddyfile line {line + 6}", "Content-Security-Policy", "Content-Disposition"):
            self.assertIn(said, result["message"])
        self.assertNotIn("X-Content-Type-Options", result["message"])
        self.assertIn("./start.sh restart caddy", result["fix"])
        self.assertNotIn("check --fix", result["fix"])
        found = [entry for entry in file_check.inspect(".") if entry["name"] == "stored-files"]
        self.assertEqual([entry["level"] for entry in found], [WARN])
        self.assertIn(f".proxy/Caddyfile line {line + 6}", found[0]["message"])

    def test_a_site_file_is_read_with_the_caddyfile_s_snippets(self):
        site = "files.example.com {\n" + caddy_route(ASK + "%s") + "}\n"
        self.write(".proxy/sites/files.caddy", site % "\t\t\timport dlux_media_headers\n")
        self.assertEqual(self.launcher._check_media_privacy()["level"], OK)
        self.write(".proxy/sites/files.caddy", site % "")
        result = self.launcher._check_media_privacy()
        self.assertEqual(result["level"], WARN)
        self.assertIn(".proxy/sites/files.caddy line 7 (files.example.com)", result["message"])

    def test_a_generated_route_copied_into_a_site_file_is_read(self):
        copied = "files.example.com {\n" + caddy_route(ASK + "%s", "handle /media/*", "/app") + "}\n"
        self.write(".proxy/sites/files.caddy", copied % "")
        self.assertEqual(self.launcher._check_media_privacy()["level"], WARN)
        self.write(".proxy/sites/files.caddy", copied % "\t\t\timport dlux_media_headers\n")
        self.assertEqual(self.launcher._check_media_privacy()["level"], OK)

    def test_a_gap_check_can_close_is_named_once(self):
        self.write(".proxy/Caddyfile", media_migration.migrate_caddyfile(LEGACY_CADDY))
        self.assertEqual(media_migration.inspect(self.root, ["compose.yml"])["own"], {})
        self.assertEqual(len([entry for entry in file_check.inspect(".") if entry["name"] == "stored-files"]), 1)

    def test_it_changes_neither_the_repairs_nor_the_schema(self):
        self.write(".proxy/Caddyfile", in_app_site(caddy_route(ASK)))
        state = media_migration.inspect(self.root, ["compose.yml"])
        self.assertEqual((state["gaps"], state["hardenable"], state["custom"], state["open"]), ({}, [], [], {}))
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
