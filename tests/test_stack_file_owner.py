"""Rewrites of host stack files keep the host owner.

Composer runs as root in its container. A temp file renamed over
``compose.yml`` was owned by root, so the host's deploy user could no longer
overwrite its own ``compose.yml`` (an Eldorado ``deploy-prod`` failed at the
recipe copy after ``check --fix``).
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from composer import channel_config, image_pin, safe_files
from composer.agent_installer import _atomic_write
from composer.stack_cleanup import _stage_candidate

HOST_OWNER = (4242, 4343)
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


class _Project(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        self.compose = self.root / "compose.yml"
        self.compose.write_text("a: 1\n", encoding="utf-8")

    def stat_as_host_owner(self):
        """``os.stat`` (``Path.stat`` included) reporting the host owner inside the project."""
        real = os.stat

        def fake(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if Path(path).parent == self.root or Path(path) == self.root:
                values = list(info)
                values[4], values[5] = HOST_OWNER
                return os.stat_result(values)
            return info

        return fake


class OwnerKeptTests(_Project):
    """With ``chown`` mocked, every rewrite hands the new inode to the original's owner."""

    def owners_given(self, write):
        given = []
        with mock.patch.object(safe_files.os, "stat", self.stat_as_host_owner()), \
                mock.patch.object(safe_files.os, "chown", lambda path, uid, gid: given.append((uid, gid))), \
                mock.patch.object(safe_files.os, "fchown", lambda fd, uid, gid: given.append((uid, gid))):
            write()
        return given

    def test_the_resident_block_writer_keeps_the_compose_owner(self):
        self.assertEqual(self.owners_given(lambda: _atomic_write(self.compose, "a: 2\n")), [HOST_OWNER])
        self.assertEqual(self.compose.read_text(encoding="utf-8"), "a: 2\n")

    def test_a_staged_check_fix_candidate_keeps_the_compose_owner(self):
        given = self.owners_given(lambda: self.addCleanup(_stage_candidate(self.compose, "a: 2\n").unlink))
        self.assertEqual(given, [HOST_OWNER])

    def test_the_channel_file_keeps_the_owner_of_the_file_or_its_folder(self):
        self.assertEqual(self.owners_given(lambda: channel_config.write_channel("beta", self.root)), [HOST_OWNER])
        self.assertEqual(self.owners_given(lambda: channel_config.write_channel("stable", self.root)), [HOST_OWNER])
        self.assertEqual(channel_config.read_channel(self.root), "stable")

    def test_the_image_pin_keeps_the_owner_of_the_file_or_its_folder(self):
        pin = image_pin.Pin(version="1.11.1b1", digest="sha256:" + "a" * 64)
        self.assertEqual(self.owners_given(lambda: image_pin.write_lock(pin, self.root)), [HOST_OWNER])
        self.assertEqual(image_pin.read_lock(self.root), pin)

    def test_runtime_writes_are_not_handed_to_anyone(self):
        given = self.owners_given(lambda: safe_files.atomic_write_text(self.root / "state.json", "{}\n"))
        self.assertEqual(given, [])


class NotRootTests(_Project):
    """Without the right to give a file away, the rewrite still happens."""

    def test_a_refused_chown_does_not_fail_any_rewrite(self):
        refused = mock.Mock(side_effect=PermissionError(1, "Operation not permitted"))
        with mock.patch.object(safe_files.os, "chown", refused), \
                mock.patch.object(safe_files.os, "fchown", refused), \
                mock.patch.object(safe_files, "stack_file_owner", return_value=HOST_OWNER):
            _atomic_write(self.compose, "a: 2\n")
            self.addCleanup(_stage_candidate(self.compose, "a: 3\n").unlink)
            channel_config.write_channel("beta", self.root)
        self.assertTrue(refused.called)
        self.assertEqual(self.compose.read_text(encoding="utf-8"), "a: 2\n")
        self.assertEqual(channel_config.read_channel(self.root), "beta")

    def test_a_real_rewrite_keeps_the_callers_own_file(self):
        before = self.compose.stat()
        _atomic_write(self.compose, "a: 2\n")
        after = self.compose.stat()
        self.assertEqual((after.st_uid, after.st_gid), (before.st_uid, before.st_gid))


@unittest.skipUnless(IS_ROOT, "only root can give a file to another user")
class RootTests(_Project):
    def test_compose_yml_stays_the_host_users(self):
        os.chown(self.compose, *HOST_OWNER)
        _atomic_write(self.compose, "a: 2\n")
        info = self.compose.stat()
        self.assertEqual((info.st_uid, info.st_gid), HOST_OWNER)

    def test_a_new_channel_file_takes_the_folders_owner(self):
        os.chown(self.root, *HOST_OWNER)
        path = channel_config.write_channel("beta", self.root)
        info = path.stat()
        self.assertEqual((info.st_uid, info.st_gid), HOST_OWNER)


if __name__ == "__main__":
    unittest.main()
