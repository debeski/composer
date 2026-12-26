"""One way to write a host stack file, and the heal for files 1.11.0 left root-owned.

Composer runs as root in its container. Up to 1.11.1 a rewrite by rename gave
the file a new inode owned by root, so a deploy user could no longer overwrite
its own ``compose.yml`` (an Eldorado ``deploy-prod`` failed at the recipe copy).
Every stack file is now rewritten in place, except the wrappers and the secrets
file, which are replaced by rename with the owner ``safe_files.owner_for``
gives; ``check --fix`` gives root-owned stack files back to the folder's owner.

``RootMatrixTests`` need root and a filesystem with real owners: run them in
the Composer image on a Linux volume, with ``COMPOSER_TEST_STACK_ROOT`` set to a
folder on it (docs/stack-files.md, "Testing").
"""

import errno
import json
import os
import stat
import struct
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from composer import channel_config, downgrade_guard, guidance, image_pin, safe_files, stack_owner, stack_schema
from composer.agent_installer import _write_compose
from composer.checkup import OK, WARN
from composer.launcher import DockerComposeLauncher
from composer.relay_cli import run_relay

DEPLOY = (1000, 1000)
OTHER = (2000, 2000)
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
ACL_XATTR = "system.posix_acl_access"


@contextmanager
def _in(directory):
    previous = os.getcwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(previous)


class _Project(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(dir=os.environ.get("COMPOSER_TEST_STACK_ROOT") or None)
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()

    def write(self, name, data, mode=0o644):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        path.chmod(mode)
        return path


class RewriteInPlaceTests(_Project):
    def test_the_file_stays_the_same_file(self):
        path = self.write("compose.yml", "a: 1\n", mode=0o640)
        link = self.root / ".xclude" / "hard-link"
        link.parent.mkdir()
        os.link(path, link)
        before = path.stat()

        safe_files.rewrite_stack_file(path, "a: 2\n", root=self.root)

        after = path.stat()
        self.assertEqual((after.st_ino, after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode), after.st_nlink),
                         (before.st_ino, before.st_uid, before.st_gid, 0o640, 2))
        self.assertEqual(link.read_text(), "a: 2\n", "a hard link sees the new content")

    def test_crlf_stays_crlf_and_cr_stays_cr(self):
        crlf = self.write("compose.yml", b"a: 1\r\nb: 2\r\n")
        cr = self.write(".proxy/Caddyfile", b":80 {\r}\r")
        safe_files.rewrite_stack_file(crlf, "a: 1\nb: 3\n")
        safe_files.rewrite_stack_file(cr, ":81 {\n}\n")
        self.assertEqual(crlf.read_bytes(), b"a: 1\r\nb: 3\r\n")
        self.assertEqual(cr.read_bytes(), b":81 {\r}\r")

    def test_a_shorter_text_leaves_no_tail(self):
        path = self.write("compose.yml", "a: 123456789\n")
        safe_files.rewrite_stack_file(path, "a: 1\n")
        self.assertEqual(path.read_bytes(), b"a: 1\n")

    def test_the_same_content_is_not_written(self):
        path = self.write("compose.yml", "a: 1\n")
        with mock.patch.object(safe_files.host_files, "_write_all") as write:
            safe_files.rewrite_stack_file(path, "a: 1\n")
        write.assert_not_called()

    def test_a_link_is_refused_and_its_target_untouched(self):
        target = self.write("elsewhere.yml", "secret: 1\n")
        link = self.root / "compose.yml"
        link.symlink_to(target)
        with self.assertRaises(OSError) as caught:
            safe_files.rewrite_stack_file(link, "a: 2\n")
        self.assertEqual(caught.exception.errno, errno.ELOOP)
        self.assertIn("symbolic link", str(caught.exception))
        self.assertEqual(target.read_text(), "secret: 1\n")

    def test_a_folder_is_refused(self):
        (self.root / "compose.yml").mkdir()
        with self.assertRaises(OSError):
            safe_files.rewrite_stack_file(self.root / "compose.yml", "a: 2\n")

    def test_a_failed_write_puts_the_old_bytes_back(self):
        path = self.write("compose.yml", "services:\n  web: {}\n")
        real_write = os.write
        calls = []

        def half_then_fail(descriptor, data):
            calls.append(len(data))
            if len(calls) == 1:
                real_write(descriptor, bytes(data[: len(data) // 2]))
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(descriptor, data)

        with mock.patch.object(safe_files.file_owner.os, "write", side_effect=half_then_fail):
            with self.assertRaises(OSError):
                safe_files.rewrite_stack_file(path, "services:\n  web: {}\n  worker: {}\n")
        self.assertEqual(path.read_text(), "services:\n  web: {}\n")

    def test_a_failed_first_write_leaves_no_file(self):
        target = self.root / ".composer-image"
        with mock.patch.object(safe_files.host_files, "_write_all", side_effect=OSError(errno.ENOSPC, "No space left")):
            with self.assertRaises(OSError):
                safe_files.rewrite_stack_file(target, "x\n", root=self.root)
        self.assertFalse(os.path.lexists(target))

    def test_a_missing_file_is_created_with_the_mode_asked(self):
        path = safe_files.rewrite_stack_file(self.root / ".composer-channel", "beta\n", root=self.root)
        self.assertEqual(path.read_text(), "beta\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)


class OwnerForTests(_Project):
    def stats(self, owners):
        real = os.lstat, os.stat

        def fake(which):
            def call(path, *args, **kwargs):
                info = which(path, *args, **kwargs)
                owner = owners.get("." if Path(path) == self.root else Path(path).name)
                if owner is None:
                    return info
                values = list(info)
                values[4], values[5] = owner
                return os.stat_result(values)
            return call

        return mock.patch.multiple(safe_files.file_owner.os, lstat=fake(real[0]), stat=fake(real[1]))

    def test_a_file_keeps_its_owner(self):
        path = self.write("compose.yml", "a: 1\n")
        with self.stats({"compose.yml": OTHER, ".": DEPLOY}):
            self.assertEqual(safe_files.owner_for(path, self.root), OTHER)

    def test_root_inside_a_folder_root_does_not_own_becomes_the_folders_owner(self):
        path = self.write("compose.yml", "a: 1\n")
        with self.stats({"compose.yml": (0, 0), ".": DEPLOY}):
            self.assertEqual(safe_files.owner_for(path, self.root), DEPLOY)

    def test_root_stays_root_in_a_folder_root_owns(self):
        path = self.write("compose.yml", "a: 1\n")
        with self.stats({"compose.yml": (0, 0), ".": (0, 0)}):
            self.assertEqual(safe_files.owner_for(path, self.root), (0, 0))

    def test_a_new_file_takes_its_folders_owner(self):
        with self.stats({".": DEPLOY}):
            self.assertEqual(safe_files.owner_for(self.root / ".composer-image", self.root), DEPLOY)


class WritersTests(_Project):
    """Each writer of a host stack file rewrites it in place and archives the old copy."""

    def assert_same_file(self, path, before, text):
        after = path.stat()
        self.assertEqual((after.st_ino, after.st_mode, after.st_uid, after.st_gid),
                         (before.st_ino, before.st_mode, before.st_uid, before.st_gid))
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_the_resident_block_and_pin_edit(self):
        path = self.write("compose.yml", "a: 1\n", mode=0o664)
        before = path.stat()
        backup = _write_compose(self.root, path, "a: 2\n")
        self.assert_same_file(path, before, "a: 2\n")
        self.assertEqual((backup / "compose.yml").read_text(), "a: 1\n")

    def test_the_migrations(self):
        compose = self.write("compose.yml", "a: 1\n")
        caddy = self.write(".proxy/Caddyfile", ":80 {\n}\n")
        before = {compose: compose.stat(), caddy: caddy.stat()}
        backup = self.root / ".xclude" / "composer-check" / "stamp"
        stack_schema.write_updates(self.root, {compose: "a: 2\n", caddy: ":81 {\n}\n"}, backup)
        self.assert_same_file(compose, before[compose], "a: 2\n")
        self.assert_same_file(caddy, before[caddy], ":81 {\n}\n")
        self.assertEqual((backup / ".proxy" / "Caddyfile").read_text(), ":80 {\n}\n")

    def test_the_pin_and_the_channel(self):
        lock = self.write(".composer-image", "debeski/composer:v1.11.0@sha256:" + "1" * 64 + "\n")
        channel = self.write(".composer-channel", "stable\n")
        before = {lock: lock.stat(), channel: channel.stat()}
        pin = image_pin.Pin(version="1.11.2b1", digest="sha256:" + "2" * 64)
        image_pin.write_lock(pin, self.root)
        channel_config.write_channel("beta", self.root)
        self.assert_same_file(lock, before[lock], pin.ref + "\n")
        self.assert_same_file(channel, before[channel], "beta\n")

    def test_the_deploy_record(self):
        record = self.write(".xclude/composer-deploy/deployed.json", "{}\n")
        before = record.stat()
        self.assertIsNone(downgrade_guard.write_record({"web": "2.0.0"}, "shop/web:2", replace=True, root=self.root))
        self.assertEqual(record.stat().st_ino, before.st_ino)
        self.assertIn('shop/web:2', record.read_text())

    def test_the_relay_lock_goes_to_its_owner(self):
        # New: its folder's owner. Existing: its own. Root's: the project folder's.
        owners = {self.root: DEPLOY, self.root / "relay": OTHER}
        self.write("relay/operations.json", "{}")
        operations = self.root / "relay/operations.json"
        lock = self.root / "relay/operations.lock"
        given = []
        for path, lock_owner, expected in (("/a/", None, OTHER), ("/b/", DEPLOY, DEPLOY), ("/c/", (0, 0), DEPLOY)):
            operations.write_text(json.dumps({"schema_version": 1, "operations": [
                {"name": "rates.page", "url": f"https://rates.example.com{path}", "response": {"type": "text"}},
            ]}))
            if lock_owner:
                owners[lock] = lock_owner
            with self.subTest(path), _in(self.root), \
                 mock.patch("composer.safe_files.file_owner._owner_of",
                            side_effect=lambda target, follow: owners[self.root / target]), \
                 mock.patch("composer.safe_files.file_owner.os.chown",
                            side_effect=lambda target, uid, gid, **_: given.append((uid, gid))), \
                 mock.patch("builtins.print"):
                self.assertEqual(run_relay("approve", []), 0)
                self.assertEqual(given[-1:], [expected])
                self.assertIn("rates.page", lock.read_text())

    def test_the_obsolete_services_cleanup(self):
        from tests.test_stack_cleanup import COMPOSE, _successful_lifecycle
        from composer.stack_cleanup import remove_obsolete_services

        path = self.write("compose.yml", COMPOSE, mode=0o640)
        before = path.stat()
        with mock.patch("composer.stack_cleanup.obsolete_services.shutil.which", return_value="/usr/bin/docker"):
            result = remove_obsolete_services(
                str(self.root), ["compose.yml"], command_runner=mock.Mock(side_effect=_successful_lifecycle())
            )
        self.assertTrue(result["applied"])
        after = path.stat()
        self.assertEqual((after.st_ino, after.st_mode), (before.st_ino, before.st_mode))
        self.assertNotIn("  pgadmin:", path.read_text())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".xclude", "compose.yml"], "no candidate left")


class SecretsFileTests(_Project):
    """The secrets file is replaced by rename: 0600, its owner, never half written, never copied."""

    def test_written_by_rename_0600(self):
        path = self.write(".secrets/.env", "A=1\nB=2\n", mode=0o600)
        before = path.stat()
        guidance.set_secret_values(self.root, {"B": "3"})
        after = path.stat()
        self.assertNotEqual(after.st_ino, before.st_ino)
        self.assertEqual((stat.S_IMODE(after.st_mode), after.st_uid, after.st_gid), (0o600, before.st_uid, before.st_gid))
        self.assertEqual(path.read_text(), "A=1\nB=3\n")
        self.assertFalse((self.root / ".xclude").exists())

    def test_a_crash_before_the_rename_leaves_the_old_file_and_no_temp(self):
        path = self.write(".secrets/.env", "A=1\n", mode=0o600)
        with mock.patch.object(safe_files.file_owner.os, "replace", side_effect=OSError(errno.EIO, "I/O error")):
            with self.assertRaises(OSError):
                guidance.set_secret_values(self.root, {"A": "2"})
        self.assertEqual(path.read_text(), "A=1\n")
        self.assertEqual(list(path.parent.iterdir()), [path])


class OwnerCannotBeKeptTests(_Project):
    """Root without CAP_CHOWN (composer-executor) may not give files away: a rename that would take one is refused."""

    def test_the_rename_is_refused_and_nothing_changes(self):
        path = self.write(".secrets/.env", "A=1\n", mode=0o600)
        with mock.patch.object(safe_files.host_files, "owner_for", return_value=OTHER), \
                mock.patch.object(safe_files.host_files, "keep_owner"):
            with self.assertRaises(PermissionError) as caught:
                safe_files.replace_stack_file(path, b"A=2\n", mode=0o600)
        self.assertIn("./start.sh", str(caught.exception))
        self.assertEqual(path.read_text(), "A=1\n")
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_a_migration_with_the_secrets_file_changes_nothing(self):
        compose = self.write("compose.yml", "a: 1\n")
        secrets = self.write(".secrets/.env", "A=1\n", mode=0o600)
        backup = self.root / ".xclude" / "composer-check" / "s"
        with mock.patch.object(safe_files, "replace_keeps_owner", return_value=False):
            with self.assertRaises(PermissionError):
                stack_schema.write_updates(self.root, {compose.resolve(): "a: 2\n", secrets.resolve(): "A=2\n"}, backup)
        self.assertEqual((compose.read_text(), secrets.read_text()), ("a: 1\n", "A=1\n"))
        self.assertFalse(backup.exists())

    def test_in_place_needs_no_chown(self):
        path = self.write("compose.yml", "a: 1\n")
        with mock.patch.object(safe_files.file_owner.os, "fchown", side_effect=PermissionError), \
                mock.patch.object(safe_files.file_owner.os, "chown", side_effect=PermissionError):
            safe_files.rewrite_stack_file(path, "a: 2\n")
        self.assertEqual(path.read_text(), "a: 2\n")

    def test_root_without_cap_chown_cannot_heal(self):
        status = "Name:\tpython\nCapEff:\t0000000000000002\n"
        with mock.patch.object(safe_files.file_owner.os, "geteuid", return_value=0), \
                mock.patch("builtins.open", mock.mock_open(read_data=status)):
            self.assertFalse(safe_files.can_chown())
        with mock.patch.object(safe_files.file_owner.os, "geteuid", return_value=0), \
                mock.patch("builtins.open", mock.mock_open(read_data="CapEff:\t00000000a80425fb\n")):
            self.assertTrue(safe_files.can_chown())


class _FakeOwners:
    """``os.lstat``/``os.stat`` reporting chosen owners and link counts by relative name; chown recorded."""

    def __init__(self, root, owners, links=None):
        self.root, self.owners, self.links = root, owners, links or {}
        self.chowned = []
        self.real_lstat, self.real_stat = os.lstat, os.stat

    def _name(self, path):
        path = Path(os.path.abspath(path))
        if path == self.root:
            return "."
        return str(path.relative_to(self.root)) if path.is_relative_to(self.root) else None

    def _fake(self, real):
        def call(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            name = self._name(path)
            values = list(info)
            if name is not None:
                # Whoever runs the test, an entry not named is the deploy user's.
                values[4], values[5] = self.owners.get(name, DEPLOY)
            if name in self.links:
                values[3] = self.links[name]
            return os.stat_result(values)
        return call

    def chown(self, path, uid, gid, *, follow_symlinks=True):
        self.chowned.append((self._name(path), uid, gid, follow_symlinks))

    @contextmanager
    def active(self, root_user=True):
        # can_heal reads the real process (euid, CapEff in /proc): the fake decides it instead.
        with mock.patch.multiple(stack_owner.os, lstat=self._fake(self.real_lstat), stat=self._fake(self.real_stat),
                                 chown=self.chown), \
                mock.patch.object(stack_owner, "can_heal", return_value=root_user):
            yield self


class HealTests(_Project):
    def setUp(self):
        super().setUp()
        self.compose = self.write("compose.yml", "a: 1\n")
        self.write(".composer-image", "x\n")
        self.write("start.sh", "#!/bin/sh\n", mode=0o755)
        self.write(".xclude/composer-check/20261128T000000Z/original/compose.yml", "a: 0\n")

    def test_a_root_owned_file_with_no_change_is_found_and_given_back(self):
        archived = ".xclude/composer-check/20261128T000000Z"
        owners = {".": DEPLOY, "compose.yml": (0, 0), ".composer-image": DEPLOY, "start.sh": DEPLOY,
                  ".xclude": DEPLOY, ".xclude/composer-check": (0, 0), archived: (0, 0),
                  f"{archived}/original": (0, 0), f"{archived}/original/compose.yml": (0, 0)}
        with _FakeOwners(self.root, owners).active() as fake:
            found = stack_owner.root_owned(self.root)
            healed, skipped = stack_owner.heal(self.root, found)
        self.assertIn("compose.yml", healed)
        self.assertIn(f"{archived}/original/compose.yml", healed)
        self.assertNotIn(".composer-image", healed)
        self.assertEqual(skipped, [])
        self.assertTrue(all(call[1:] == (*DEPLOY, False) for call in fake.chowned), "lchown, to the folder's owner")
        self.assertEqual(self.compose.read_text(), "a: 1\n", "the content is untouched")

    def test_another_users_file_is_left_alone(self):
        with _FakeOwners(self.root, {".": DEPLOY, "compose.yml": OTHER}).active() as fake:
            self.assertEqual(stack_owner.root_owned(self.root), [])
        self.assertEqual(fake.chowned, [])

    def test_a_link_is_not_followed(self):
        target = self.write("outside/real.yml", "a: 1\n")
        self.compose.rename(self.root / "compose.old")
        (self.root / "compose.yml").symlink_to(target)
        owners = {".": DEPLOY, "compose.yml": (0, 0), "outside/real.yml": (0, 0)}
        with _FakeOwners(self.root, owners).active() as fake:
            found = stack_owner.root_owned(self.root)
            stack_owner.heal(self.root, found)
        self.assertNotIn("compose.yml", [entry.relative for entry in found])
        self.assertEqual(fake.chowned, [])

    def test_a_linked_parent_folder_is_not_followed(self):
        elsewhere = self.write("elsewhere/Caddyfile", ":80 {\n}\n")
        (self.root / ".proxy").symlink_to(elsewhere.parent)
        owners = {".": DEPLOY, "elsewhere/Caddyfile": (0, 0)}
        with _FakeOwners(self.root, owners).active() as fake:
            found = stack_owner.root_owned(self.root)
        self.assertEqual([entry.relative for entry in found], [])
        self.assertEqual(fake.chowned, [])

    def test_a_hard_linked_file_is_reported_and_left_alone(self):
        owners = {".": DEPLOY, "compose.yml": (0, 0)}
        with _FakeOwners(self.root, owners, links={"compose.yml": 2}).active() as fake:
            found = stack_owner.root_owned(self.root)
            healed, skipped = stack_owner.heal(self.root, found)
        self.assertEqual(healed, [])
        self.assertEqual(skipped, ["compose.yml (it has 2 hard links)"])
        self.assertEqual(fake.chowned, [])

    def test_nothing_is_given_away_without_root(self):
        with _FakeOwners(self.root, {".": DEPLOY, "compose.yml": (0, 0)}).active(root_user=False) as fake:
            found = stack_owner.root_owned(self.root)
            self.assertEqual([entry.relative for entry in found], ["compose.yml"])
            self.assertEqual(stack_owner.heal(self.root, found), ([], []))
        self.assertEqual(fake.chowned, [])

    def test_a_root_owned_project_folder_reports_nothing(self):
        with _FakeOwners(self.root, {".": (0, 0), "compose.yml": (0, 0)}).active():
            self.assertEqual(stack_owner.root_owned(self.root), [])


class CheckTests(_Project):
    def setUp(self):
        super().setUp()
        self.write("compose.yml", "services:\n  web: {}\n")
        self.launcher = DockerComposeLauncher()
        self.launcher.active_compose_files = ["compose.yml"]

    def test_check_warns_and_names_the_fix(self):
        with _in(self.root), _FakeOwners(self.root, {".": DEPLOY, "compose.yml": (0, 0)}).active():
            entry = self.launcher._check_stack_owners()
        self.assertEqual((entry["level"], entry["name"]), (WARN, "stack-file-owner"))
        self.assertIn("compose.yml", entry["message"])
        self.assertIn("check --fix", entry["fix"])

    def test_check_is_ok_when_every_file_is_the_folders_owners(self):
        with _in(self.root), _FakeOwners(self.root, {".": DEPLOY, "compose.yml": DEPLOY}).active():
            entry = self.launcher._check_stack_owners()
        self.assertEqual(entry["level"], OK)

    def test_the_operations_preview_lists_the_files_an_apply_gives_back(self):
        from composer import ops

        with _in(self.root), _FakeOwners(self.root, {".": DEPLOY, "compose.yml": (0, 0)}).active():
            entries = ops._stack_owner_repair(self.launcher)
        self.assertEqual([(entry["name"], entry["files"]) for entry in entries], [("stack-file-owner", ["compose.yml"])])
        self.assertIn("1000:1000", entries[0]["note"])

    def test_check_fix_plans_the_heal_even_with_nothing_else_to_do(self):
        args = SimpleNamespace(file="", fix=True, yes=True, json=False, deep=False)
        with _in(self.root), _FakeOwners(self.root, {".": DEPLOY, "compose.yml": (0, 0)}).active() as fake:
            plan = self.launcher._fix_plan(args, [])
            self.assertTrue(plan["pending"])
            self.assertEqual([entry.relative for entry in plan["owner_heal"]], ["compose.yml"])
            entry = self.launcher._heal_stack_owners(plan["owner_heal"])
        self.assertEqual((entry["level"], entry["name"]), (OK, "fix:stack-file-owner"))
        self.assertEqual(fake.chowned, [("compose.yml", *DEPLOY, False)])


def _acl_with_user(uid):
    """A POSIX access ACL (xattr form) granting ``uid`` read, beside the owner/group/other entries."""
    undefined = 0xFFFFFFFF
    entries = [(0x01, 6, undefined), (0x02, 4, uid), (0x04, 4, undefined), (0x10, 4, undefined), (0x20, 4, undefined)]
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, perm, ident) for tag, perm, ident in entries)


@unittest.skipUnless(IS_ROOT and safe_files.can_chown(), "needs root with CAP_CHOWN (./start.sh's deployer), "
                     "on a filesystem with real owners")
class RootMatrixTests(_Project):
    """As root on a stack a non-root deploy user owns: every writer keeps the file as it was."""

    def setUp(self):
        super().setUp()
        os.chown(self.root, *DEPLOY)

    def owned(self, name, data, mode=0o644, owner=DEPLOY):
        path = self.write(name, data, mode)
        for part in [path, *path.parents]:
            if part == self.root:
                break
            os.chown(part, *owner)
        return path

    def acl(self, path):
        try:
            os.setxattr(path, ACL_XATTR, _acl_with_user(OTHER[0]))
        except OSError as exc:
            if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                return None
            raise
        return os.getxattr(path, ACL_XATTR)

    def prepared(self, name, data, mode=0o664):
        path = self.owned(name, data, mode)
        acl = self.acl(path)
        link = self.root / ".links" / name.replace("/", "_")
        link.parent.mkdir(exist_ok=True)
        os.link(path, link)
        return path, path.stat(), acl, link

    def assert_kept(self, path, before, acl, link):
        after = path.stat()
        self.assertEqual((after.st_ino, after.st_uid, after.st_gid, after.st_mode, after.st_nlink),
                         (before.st_ino, before.st_uid, before.st_gid, before.st_mode, 2), path.name)
        if acl is not None:
            self.assertEqual(os.getxattr(path, ACL_XATTR), acl, f"{path.name} keeps its ACL")
        self.assertEqual(link.read_bytes(), path.read_bytes(), f"{path.name}'s hard link")

    def test_every_writer_keeps_inode_owner_group_mode_acl_and_hard_links(self):
        compose = self.prepared("compose.yml", "a: 1\n")
        caddy = self.prepared(".proxy/Caddyfile", ":80 {\n}\n")
        lock = self.prepared(".composer-image", "debeski/composer:v1.11.0@sha256:" + "1" * 64 + "\n")
        channel = self.prepared(".composer-channel", "stable\n")
        record = self.prepared(".xclude/composer-deploy/deployed.json", "{}\n")

        backup = _write_compose(self.root, compose[0], "a: 2\n")
        stack_schema.write_updates(self.root, {caddy[0]: ":81 {\n}\n"}, self.root / ".xclude" / "composer-check" / "s")
        image_pin.write_lock(image_pin.Pin(version="1.11.2b1", digest="sha256:" + "2" * 64), self.root)
        channel_config.write_channel("beta", self.root)
        downgrade_guard.write_record({"web": "2.0.0"}, "shop/web:2", replace=True, root=self.root)

        for prepared in (compose, caddy, lock, channel, record):
            self.assert_kept(*prepared)
        self.assertIn("1.11.2b1", lock[0].read_text())
        self.assertIsNotNone(compose[2], "the filesystem holds ACLs, so they were checked")
        for folder, _dirs, files in os.walk(self.root / ".xclude"):
            for name in [folder, *(os.path.join(folder, f) for f in files)]:
                self.assertEqual(os.lstat(name).st_uid, DEPLOY[0], f"{name} is the deploy user's")
        self.assertTrue((backup / "compose.yml").is_file())

    def test_new_files_and_the_deploy_record_take_the_folders_owner(self):
        channel = channel_config.write_channel("beta", self.root)
        downgrade_guard.write_record({"web": "2.0.0"}, "shop/web:2", replace=True, root=self.root)
        for path in (channel, self.root / ".xclude", self.root / ".xclude" / "composer-deploy",
                     self.root / downgrade_guard.RECORD):
            self.assertEqual((os.lstat(path).st_uid, os.lstat(path).st_gid), DEPLOY, str(path))

    def test_composers_own_records_and_lock_take_the_folders_owner(self):
        from composer import check_lock, stack_lifecycle

        record = stack_lifecycle.record_pending(self.root, {"web": "abc"})
        with check_lock.hold(self.root):
            lock = self.root / check_lock.LOCK_PATH
            self.assertEqual(os.lstat(lock).st_uid, DEPLOY[0])
        for path in (record, record.parent, record.parent.parent):
            self.assertEqual((os.lstat(path).st_uid, os.lstat(path).st_gid), DEPLOY, str(path))

    def test_a_new_file_takes_the_folders_group_even_when_root_owns_the_folder(self):
        os.chown(self.root, 0, DEPLOY[1])
        channel = channel_config.write_channel("beta", self.root)
        self.assertEqual((os.lstat(channel).st_uid, os.lstat(channel).st_gid), (0, DEPLOY[1]))

    def test_the_secrets_file_is_0600_and_stays_the_deploy_users(self):
        path = self.owned(".secrets/.env", "A=1\n", mode=0o600)
        guidance.set_secret_values(self.root, {"A": "2"})
        info = path.stat()
        self.assertEqual((stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid), (0o600, *DEPLOY))

    def baked(self):
        baked = self.root / "baked"
        baked.mkdir()
        (baked / "start.sh").write_text("# composer-wrapper: 9\necho new\n")
        return baked

    def test_a_wrapper_replaced_by_rename_stays_the_deploy_users(self):
        from composer import wrappers

        baked = self.baked()
        path = self.owned("start.sh", "# composer-wrapper: 3\necho old\n", mode=0o755)
        with open(path, "rb") as running:
            wrappers.install_wrapper(self.root, "start.sh", baked, self.root / ".xclude" / "composer-check" / "w")
            self.assertIn(b"echo old", running.read(), "a running shell keeps its script")
        info = path.stat()
        self.assertEqual((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)), (*DEPLOY, 0o755))

    def test_a_root_owned_wrapper_is_healed_by_its_replacement(self):
        from composer import wrappers

        baked = self.baked()
        path = self.owned("start.sh", "# composer-wrapper: 3\n", mode=0o755, owner=(0, 0))
        wrappers.install_wrapper(self.root, "start.sh", baked, None)
        self.assertEqual(path.stat().st_uid, DEPLOY[0])

    def test_check_fix_gives_back_what_1_11_0_left_and_nothing_else(self):
        compose = self.owned("compose.yml", "services:\n  web: {}\n", owner=(0, 0))
        archive = self.owned(".xclude/composer-check/old/original/compose.yml", "a: 0\n", owner=(0, 0))
        other = self.owned(".composer-channel", "beta\n", owner=OTHER)
        outside = Path(tempfile.mkdtemp(dir=self.root.parent))
        target = outside / "target"
        target.write_text("keep\n")
        self.addCleanup(lambda: (target.unlink(), outside.rmdir()))
        (self.root / ".composer-image").symlink_to(target)
        linked = self.owned(".proxy/Caddyfile", ":80 {\n}\n", owner=(0, 0))
        os.link(linked, self.root / ".proxy" / "Caddyfile.hardlink")
        launcher = DockerComposeLauncher()
        launcher.active_compose_files = ["compose.yml"]

        with _in(self.root):
            warned = launcher._check_stack_owners()
            plan = launcher._fix_plan(SimpleNamespace(file="", fix=True, yes=True, json=False, deep=False), [])
            fixed = launcher._heal_stack_owners(plan["owner_heal"])
            after = launcher._check_stack_owners()

        self.assertEqual(warned["level"], WARN)
        self.assertEqual((compose.stat().st_uid, archive.stat().st_uid), (DEPLOY[0], DEPLOY[0]))
        self.assertEqual(compose.read_text(), "services:\n  web: {}\n")
        self.assertEqual(other.stat().st_uid, OTHER[0], "another user's file is left alone")
        self.assertEqual(os.stat(target).st_uid, 0, "a link is not followed")
        self.assertEqual(linked.stat().st_uid, 0, "a hard-linked file is left alone")
        self.assertEqual(fixed["level"], WARN)
        self.assertIn(".proxy/Caddyfile (it has 2 hard links)", fixed["message"])
        self.assertEqual(after["level"], WARN)
        self.assertIn("1 stack file is", after["message"])

    def test_the_deploy_user_can_overwrite_compose_after_a_pin_edit(self):
        compose = self.owned("compose.yml", "a: 1\n")
        _write_compose(self.root, compose, "a: 2\n")
        child = os.fork()
        if child == 0:  # the deploy user's `cp` in eldorado-deploy
            try:
                os.setgid(DEPLOY[1])
                os.setuid(DEPLOY[0])
                with open(compose, "w") as stream:
                    stream.write("a: 3\n")
                os._exit(0)
            except BaseException:
                os._exit(1)
        _pid, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        self.assertEqual(compose.read_text(), "a: 3\n")


if __name__ == "__main__":
    unittest.main()
