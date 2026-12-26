"""The access list of the secrets file: what `check` says about it, and that a rewrite keeps whom it let in."""

import errno
import os
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import file_acl, safe_files
from composer.checkup import WARN
from composer.launcher import DockerComposeLauncher

OWNER, NOBODY = (0x01, 6, 0xFFFFFFFF), 0xFFFFFFFF


def _list(*named, group=0, others=0, mask=4):
    # The kernel takes a list only in the order of the tags.
    return sorted([OWNER, *named, (file_acl.GROUP_OBJ, group, NOBODY), (file_acl.MASK, mask, NOBODY), (file_acl.OTHER, others, NOBODY)])


EXECUTOR = (file_acl.USER, 4, 231072)


class LooseModeTests(unittest.TestCase):
    """`setfacl` for the executor, then `chmod 600`, then `setfacl` again: each run undid the one before."""

    def _check(self, mode, entries=(), access=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "env"
            path.touch()
            path.chmod(mode)
            with patch.object(file_acl, "read", return_value=list(entries)):
                return DockerComposeLauncher._loose_secrets_mode(path, access)

    def test_a_file_that_lets_in_only_named_users_is_fine_whatever_its_mode_shows(self):
        self.assertIsNone(self._check(0o640, _list(EXECUTOR)))

    def test_an_open_group_or_other_users_still_warn_and_the_advice_keeps_the_list(self):
        for entries in (_list(EXECUTOR, group=4), _list(EXECUTOR, (file_acl.GROUP, 4, 50)), _list(EXECUTOR, others=4)):
            with self.subTest(entries=entries):
                result = self._check(0o644, entries)
                self.assertEqual(result["level"], WARN)
                self.assertIn("sudo setfacl -m g::---,", result["manual"])
                self.assertIn(",o::---,m::r-- ", result["manual"])
                self.assertNotIn("Run 'chmod 600", result["fix"])

    def test_the_mask_counts(self):
        self.assertIsNone(self._check(0o600, _list(EXECUTOR, group=4, mask=0)))

    def test_an_executor_that_reads_only_as_another_user_is_let_in_before_the_rest_is_shut(self):
        access = {"private": False, "host_uid": 231072}
        for entries in ((), _list((file_acl.USER, 4, 1005), others=4)):
            with self.subTest(entries=entries):
                self.assertIn("setfacl -m u:231072:r--,g::---,o::---", self._check(0o644, entries, access)["manual"])

    def test_an_executor_that_keeps_reading_or_did_not_say_gets_the_chmod(self):
        for access in ({"private": True, "host_uid": 0}, {"private": None}, {}, None):
            with self.subTest(access=access):
                self.assertTrue(self._check(0o644, (), access)["manual"].startswith("chmod 600 "))


class AdviceTests(unittest.TestCase):
    """What the printed command leaves: a finding that comes back after it, or a right it gives back, is no advice."""

    def test_a_named_group_is_shut_too(self):
        self.assertEqual(file_acl.closing(_list(EXECUTOR, (file_acl.GROUP, 4, 50))), "g::---,g:50:---,o::---,m::r--")

    def test_a_right_the_mask_took_away_does_not_come_back(self):
        writer = (file_acl.USER, 6, 1005)
        self.assertEqual(file_acl.closing(_list(writer, others=4, mask=4)), "g::---,o::---,m::r--")
        self.assertEqual(file_acl.closing(_list(writer, others=4, mask=6)), "g::---,o::---,m::rw-")

    def test_a_reader_gets_past_a_mask_that_lets_nobody_in(self):
        self.assertEqual(file_acl.closing(_list(others=4, mask=0), 231072), "u:231072:r--,g::---,o::---,m::r--")
        self.assertEqual(file_acl.closing([], 231072), "u:231072:r--,g::---,o::---")


class AccessListTests(unittest.TestCase):
    def test_a_list_nobody_can_read_is_no_list(self):
        for raw in (b"", b"\x02", struct.pack("<I", 3), struct.pack("<I", 2) + b"123"):
            with self.subTest(raw=raw), patch.object(os, "getxattr", return_value=raw, create=True):
                self.assertEqual(file_acl.read("x"), [])
        with patch.object(os, "getxattr", side_effect=OSError(errno.ENODATA, "none"), create=True):
            self.assertEqual(file_acl.read("x"), [])

    def test_a_rewrite_keeps_the_named_users_and_shuts_everybody_else_out(self):
        if not hasattr(os, "setxattr"):
            self.skipTest("this system has no access lists")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "env"
            path.write_text("A=1\n")
            wrapper = Path(folder) / "start.sh"
            wrapper.write_text("#!/bin/sh\n")
            packed = struct.pack("<I", 2) + b"".join(
                struct.pack("<HHI", *entry) for entry in _list(EXECUTOR, (file_acl.GROUP, 4, 50), group=4, others=4))
            try:
                for target in (path, wrapper):
                    os.setxattr(target, file_acl.ATTRIBUTE, packed)
            except OSError as exc:
                if exc.errno not in (errno.EOPNOTSUPP, errno.EPERM):
                    raise
                self.skipTest(f"no access lists here: {exc}")
            safe_files.replace_stack_file(path, "A=2\n", mode=0o600)
            safe_files.replace_stack_file(wrapper, "#!/bin/sh\n", mode=0o755)

            kept = file_acl.read(path)
            self.assertIn(EXECUTOR, kept)
            self.assertEqual(file_acl.opens_to(kept), (False, False))
            self.assertFalse(os.stat(path).st_mode & 0o007)
            self.assertEqual(file_acl.read(wrapper), [])
            self.assertEqual(stat.S_IMODE(os.stat(wrapper).st_mode), 0o755)


if __name__ == "__main__":
    unittest.main()
