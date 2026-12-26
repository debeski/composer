"""Fetching a DjangoLux release — every failure path must be closed.

These tests deliberately spend most of their weight on refusals rather than the
happy path: an updater that accepts an unverified, oversized, mis-digested or
path-traversing artifact is worse than one that does not run at all.
"""

import contextlib
import hashlib
import io
import json
import os
import sys
import unittest
import urllib.error
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from composer import dlux_release_source as source
from composer.dlux_release_source import ReleaseCandidate, ReleaseSourceError


def _wheel_bytes(
    version="1.8.0", *, manifest_version=None, inline_safe=True, manifest=None, extra=None
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("dlux/__init__.py", "")
        archive.writestr(
            "dlux/release-manifest.json",
            json.dumps(manifest or {
                "schema_version": 1,
                "version": manifest_version or version,
                "inline_safe": inline_safe,
            }),
        )
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
    return buffer.getvalue()


class _Response(io.BytesIO):
    def __init__(self, payload: bytes, url: str, headers=None):
        super().__init__(payload)
        self._url = url
        self.headers = headers or {}

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _opener_for(payload: bytes, url="https://files.pythonhosted.org/x.whl", headers=None):
    def opener(request, timeout=None):
        return _Response(payload, url, headers)
    return opener


def _index(entries) -> bytes:
    links = "".join(
        f'<a href="https://files.pythonhosted.org/{name}#sha256={digest}">{name}</a>\n'
        for name, digest in entries
    )
    return f"<html><body>{links}</body></html>".encode("utf-8")


class IndexTests(unittest.TestCase):
    def test_parses_wheels_with_digests(self):
        payload = _index([
            ("django_lux-1.7.1-py3-none-any.whl", "a" * 64),
            ("django_lux-1.8.0-py3-none-any.whl", "b" * 64),
        ])
        found = source.fetch_index(opener=_opener_for(payload, PYPI := source.PYPI_SIMPLE_URL))

        self.assertEqual([c.version for c in found], ["1.7.1", "1.8.0"])
        self.assertEqual(found[1].sha256, "b" * 64)

    def test_ignores_entries_without_a_usable_digest(self):
        payload = ('<a href="https://files.pythonhosted.org/django_lux-1.8.0-py3-none-any.whl">'
                   'django_lux-1.8.0-py3-none-any.whl</a>').encode()
        self.assertEqual(source.fetch_index(opener=_opener_for(payload, source.PYPI_SIMPLE_URL)), [])

    def test_ignores_downloads_from_unapproved_hosts(self):
        payload = ('<a href="https://evil.example.com/django_lux-1.8.0-py3-none-any.whl#sha256='
                   + "c" * 64 + '">django_lux-1.8.0-py3-none-any.whl</a>').encode()
        self.assertEqual(source.fetch_index(opener=_opener_for(payload, source.PYPI_SIMPLE_URL)), [])

    def test_refuses_an_oversized_index(self):
        huge = b"<html>" + b"x" * (source.MAX_INDEX_BYTES + 10)
        with self.assertRaises(ReleaseSourceError):
            source.fetch_index(opener=_opener_for(huge, source.PYPI_SIMPLE_URL))


class SelectionTests(unittest.TestCase):
    @staticmethod
    def _candidates(*versions):
        return [
            ReleaseCandidate(v, f"django_lux-{v}-py3-none-any.whl",
                             f"https://files.pythonhosted.org/{v}.whl", "a" * 64)
            for v in versions
        ]

    def test_picks_the_newest_stable_release(self):
        chosen = source.select_candidate(self._candidates("1.7.1", "1.8.0", "1.9.0rc1"))
        self.assertEqual(chosen.version, "1.8.0")

    def test_pins_an_explicit_target(self):
        chosen = source.select_candidate(self._candidates("1.7.1", "1.8.0"), "1.7.1")
        self.assertEqual(chosen.version, "1.7.1")

    def test_unknown_target_is_an_error_not_a_silent_fallback(self):
        with self.assertRaises(ReleaseSourceError):
            source.select_candidate(self._candidates("1.8.0"), "9.9.9")

    def test_no_releases_is_an_error(self):
        with self.assertRaises(ReleaseSourceError):
            source.select_candidate([])

    def test_a_quarantined_release_gives_way_to_the_next_newest(self):
        candidates = self._candidates("1.7.1", "1.8.0", "1.8.1b1")
        self.assertEqual(source.select_candidate(candidates, exclude=["1.8.0"]).version, "1.7.1")
        chosen = source.select_candidate(candidates, channel="beta", exclude=["1.8.1b1"])
        self.assertEqual(chosen.version, "1.8.0")

    def test_a_pin_ignores_the_quarantine(self):
        chosen = source.select_candidate(self._candidates("1.8.0"), "1.8.0", exclude=["1.8.0"])
        self.assertEqual(chosen.version, "1.8.0")

    def test_nothing_left_after_the_quarantine_is_none_available(self):
        with self.assertRaises(ReleaseSourceError) as raised:
            source.select_candidate(self._candidates("1.8.0", "1.9.0b1"), exclude=["1.8.0"])
        self.assertIn("No DjangoLux release is available to install on the stable channel",
                      str(raised.exception))
        self.assertIn("skipped quarantined 1.8.0", str(raised.exception))


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _candidate(self, payload):
        return ReleaseCandidate(
            "1.8.0", "django_lux-1.8.0-py3-none-any.whl",
            "https://files.pythonhosted.org/django_lux-1.8.0-py3-none-any.whl",
            hashlib.sha256(payload).hexdigest(),
        )

    def test_downloads_and_verifies_the_digest(self):
        payload = _wheel_bytes()
        path = source.download_wheel(self._candidate(payload), self.root / "w.whl",
                                     opener=_opener_for(payload))
        self.assertEqual(path.read_bytes(), payload)

    def test_refuses_a_wheel_whose_digest_does_not_match(self):
        payload = _wheel_bytes()
        candidate = ReleaseCandidate("1.8.0", "w.whl",
                                     "https://files.pythonhosted.org/w.whl", "f" * 64)
        with self.assertRaises(ReleaseSourceError):
            source.download_wheel(candidate, self.root / "w.whl", opener=_opener_for(payload))
        self.assertFalse((self.root / "w.whl").exists())

    def test_refuses_a_redirect_to_an_unapproved_host(self):
        payload = _wheel_bytes()
        opener = _opener_for(payload, url="https://evil.example.com/w.whl")
        with self.assertRaises(ReleaseSourceError):
            source.download_wheel(self._candidate(payload), self.root / "w.whl", opener=opener)


    def test_a_stalled_transfer_is_tried_again(self):
        payload = _wheel_bytes()
        calls, sleeps = [], []

        def opener(request, timeout=None):
            calls.append(timeout)
            if len(calls) < 3:
                raise TimeoutError("The read operation timed out")
            return _Response(payload, "https://files.pythonhosted.org/x.whl", None)

        path = source.download_wheel(self._candidate(payload), self.root / "w.whl",
                                     opener=opener, sleep=sleeps.append)
        self.assertEqual(path.read_bytes(), payload)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, list(source.RETRY_DELAYS))

    def test_a_download_that_never_completes_says_why(self):
        def opener(request, timeout=None):
            raise TimeoutError("The read operation timed out")

        with self.assertRaises(ReleaseSourceError) as ctx:
            source.download_wheel(self._candidate(b"x"), self.root / "w.whl",
                                  opener=opener, sleep=lambda _s: None)
        self.assertIn("timed out", str(ctx.exception))
        self.assertIn("Try again", str(ctx.exception))

    def test_a_digest_mismatch_is_never_tried_again(self):
        payload = _wheel_bytes()
        calls = []

        def opener(request, timeout=None):
            calls.append(1)
            return _Response(payload, "https://files.pythonhosted.org/x.whl", None)

        candidate = ReleaseCandidate("1.8.0", "w.whl", "https://files.pythonhosted.org/w.whl", "f" * 64)
        with self.assertRaises(ReleaseSourceError):
            source.download_wheel(candidate, self.root / "w.whl", opener=opener, sleep=lambda _s: None)
        self.assertEqual(len(calls), 1)

    def test_obtain_verifies_the_downloaded_wheel(self):
        """Download once (digest-checked), then verify that file: no second download."""
        payload = _wheel_bytes()
        candidate = self._candidate(payload)
        order = []

        def verify(candidate_, wheel=None, **_kwargs):
            order.append(("verify", Path(wheel).name if wheel else None, Path(wheel).exists() if wheel else False))
            raise ReleaseSourceError("stop here")

        real_download = source.download_wheel

        def download(candidate_, destination, **kwargs):
            order.append(("download",))
            return real_download(candidate_, destination, opener=_opener_for(payload), sleep=kwargs.get("sleep"))

        with (
            patch.object(source.fetching, "resolve_candidate", return_value=candidate),
            patch.object(source.fetching, "download_wheel", side_effect=download),
            patch.object(source.fetching, "verify_attestation", side_effect=verify),
        ):
            with self.assertRaises(ReleaseSourceError):
                source.obtain("1.8.0", workdir=self.root / "work", sleep=lambda _s: None)
        self.assertEqual(order, [("download",), ("verify", candidate.filename, True)])

    def test_an_index_read_that_fails_is_tried_again(self):
        payload = _index([("django_lux-1.8.0-py3-none-any.whl", "a" * 64)])
        calls, sleeps = [], []

        def opener(request, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("Name or service not known")
            return _Response(payload, source.PYPI_SIMPLE_URL, None)

        found = source.fetch_index(opener=opener, sleep=sleeps.append)
        self.assertEqual([c.version for c in found], ["1.8.0"])
        self.assertEqual(sleeps, [source.RETRY_DELAYS[0]])


class WaitingIsToldTests(unittest.TestCase):
    """Every wait for PyPI says why, and for how long, before it starts."""

    CANDIDATE = ReleaseCandidate("1.8.0", "django_lux-1.8.0-py3-none-any.whl", "https://files.pythonhosted.org/x.whl", "a" * 64)

    def setUp(self):
        self.told = []

    def waits(self, act, **kwargs):
        """What ``act`` said and did, in order; the refusal at its end does not matter here."""
        self.told.clear()
        with contextlib.suppress(ReleaseSourceError):
            act(sleep=self.told.append, say=self.told.append, **kwargs)
        return list(self.told)

    @staticmethod
    def unanswered(_request, timeout=None):
        raise OSError("Name or service not known")

    def expected(self, why, delays=source.RETRY_DELAYS):
        return [entry for delay in delays for entry in (f"{why}. Trying again in {delay} seconds", delay)]

    def test_the_index_and_the_wheel(self):
        reason = "(OSError: Name or service not known)"
        self.assertEqual(self.waits(source.fetch_index, opener=self.unanswered),
                         self.expected(f"Could not read the DjangoLux release index {reason}"))
        with TemporaryDirectory() as tmp:
            self.assertEqual(
                self.waits(lambda **kw: source.download_wheel(self.CANDIDATE, Path(tmp) / "x.whl", **kw), opener=self.unanswered),
                self.expected(f"Could not download the DjangoLux update wheel {reason}"))

    def test_the_attestation(self):
        def failed(*_args, **_kwargs):
            return type("Completed", (), {"returncode": 1, "stdout": "", "stderr": "Error downloading file: Read timed out.\n"})()

        def late(*_args, **_kwargs):
            raise source.attestation.subprocess.TimeoutExpired("pypi_attestations", 120)

        for runner, why in ((failed, " (Error downloading file: Read timed out.)"), (late, ": the verifier did not finish in time")):
            with self.subTest(why), patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
                self.assertEqual(self.waits(lambda **kw: source.verify_attestation(self.CANDIDATE, runner=runner, **kw)),
                                 self.expected(f"Could not check the wheel's PyPI attestation{why}"))

    def test_a_list_that_lags_behind(self):
        lagging = _PyPI(["1.16.5"], published=[]).opener
        self.assertEqual(self.waits(lambda **kw: source.resolve_candidate("1.16.6", opener=lagging, **kw)),
                         self.expected("PyPI does not list DjangoLux 1.16.6 yet", source.INDEX_RETRY_DELAYS))
        self.assertEqual(self.waits(lambda **kw: source.resolve_candidate(expected="1.16.6", opener=lagging, **kw)),
                         self.expected("PyPI does not list DjangoLux 1.16.6 yet, which the last check found", source.INDEX_RETRY_DELAYS))

    def test_both_journeys_pass_it_on_to_every_step(self):
        given = {}
        steps = {"resolve_candidate": self.CANDIDATE, "download_wheel": "x.whl", "verify_attestation": None}
        for journey in (source.describe, source.obtain):
            with contextlib.ExitStack() as patched, contextlib.suppress(ReleaseSourceError):
                for name, answer in steps.items():
                    patched.enter_context(patch.object(
                        source.fetching, name, side_effect=lambda *_a, _n=name, _r=answer, **kw: given.update({_n: kw["say"]}) or _r))
                journey("1.8.0", say=self.told.append)
            self.assertEqual(given, dict.fromkeys(steps, self.told.append))
            given.clear()

    def test_nobody_waits_for_a_listed_release_the_channel_does_not_allow(self):
        """`dlux check --version` on stable publishes the beta it was asked for."""
        listed = _PyPI(["1.19.4", "1.20.0b1"], published=[]).opener
        self.assertEqual(self.waits(lambda **kw: source.resolve_candidate(expected="1.20.0b1", opener=listed, **kw)), [])

    def test_a_console_that_is_gone_ends_nothing(self):
        index = _index([("django_lux-1.8.0-py3-none-any.whl", "a" * 64)])
        for gone in (BrokenPipeError("Broken pipe"), ValueError("I/O operation on closed file")):
            answers = [OSError("reset"), _Response(index, source.PYPI_SIMPLE_URL)]
            opener = unittest.mock.Mock(side_effect=answers)
            found = source.fetch_index(opener=opener, sleep=lambda _s: None, say=unittest.mock.Mock(side_effect=gone))
            self.assertEqual([candidate.version for candidate in found], ["1.8.0"])

    def test_an_answer_at_once_says_nothing(self):
        index = _index([("django_lux-1.8.0-py3-none-any.whl", "a" * 64)])
        self.assertEqual(self.waits(source.fetch_index, opener=lambda *_a, **_k: _Response(index, source.PYPI_SIMPLE_URL)), [])


class TemporaryFolderTests(unittest.TestCase):
    """The agent checks every 15 minutes: each check left a 4 MB wheel in /tmp
    (5.7 GB in one container, 2026-12-18)."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.temp = self.root / "tmp"
        self.temp.mkdir()
        self.payload = _wheel_bytes()

    def _run(self, call, *, payload=None, attestation=None, opener=None, **kwargs):
        candidate = ReleaseCandidate(
            "1.8.0", "django_lux-1.8.0-py3-none-any.whl",
            "https://files.pythonhosted.org/django_lux-1.8.0-py3-none-any.whl",
            hashlib.sha256(self.payload).hexdigest(),
        )
        self.seen = []

        def verify(_candidate, wheel, **_kwargs):
            self.seen.append(Path(wheel))
            self.assertTrue(Path(wheel).is_file())
            if attestation:
                raise attestation

        with (
            patch("tempfile.tempdir", str(self.temp)),
            patch.object(source.fetching, "resolve_candidate", return_value=candidate),
            patch.object(source.fetching, "verify_attestation", side_effect=verify),
        ):
            return call("1.8.0", opener=opener or _opener_for(self.payload if payload is None else payload),
                        sleep=lambda _s: None, **kwargs)

    def _left(self):
        return sorted(path.name for path in self.temp.iterdir())

    def test_a_successful_check_leaves_no_folder(self):
        self.assertEqual(self._run(source.describe)["version"], "1.8.0")
        self.assertEqual(self.seen[0].parent.parent, self.temp)
        self.assertEqual(self._left(), [])

    def test_a_failed_download_leaves_no_folder(self):
        with self.assertRaises(ReleaseSourceError):
            self._run(source.describe, payload=b"not the published wheel")
        self.assertEqual(self._left(), [])

    def test_a_failed_attestation_leaves_no_folder(self):
        with self.assertRaises(ReleaseSourceError):
            self._run(source.describe, attestation=ReleaseSourceError("invalid"))
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(self._left(), [])

    def test_an_unreadable_manifest_leaves_no_folder(self):
        self.payload = _wheel_bytes(manifest_version="1.7.0")
        with self.assertRaises(ReleaseSourceError):
            self._run(source.describe)
        self.assertEqual(self._left(), [])

    def test_a_callers_workdir_is_kept(self):
        work = self.root / "downloads"
        self._run(source.describe, workdir=work)
        wheel = work / "django_lux-1.8.0-py3-none-any.whl"
        self.assertEqual(wheel.read_bytes(), self.payload)
        with self.assertRaises(ReleaseSourceError):
            self._run(source.describe, workdir=work, attestation=ReleaseSourceError("invalid"))
        self.assertTrue(wheel.is_file())
        self.assertEqual(self._left(), [])

    def _offline(self, *_args, **_kwargs):
        raise AssertionError("downloaded again")

    def test_an_unchanged_release_is_not_downloaded_again(self):
        memory = source.WheelMemory()
        first = self._run(source.describe, memory=memory)
        self.assertEqual(self._run(source.describe, memory=memory, opener=self._offline), first)
        self.assertEqual(self.seen, [])

    def test_another_digest_is_downloaded_and_verified(self):
        memory = source.WheelMemory()
        self._run(source.describe, memory=memory)
        self.payload = _wheel_bytes(extra={"dlux/new.py": ""})
        self._run(source.describe, memory=memory)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(len(memory.verified), 1)

    def test_a_failed_check_is_not_remembered(self):
        memory = source.WheelMemory()
        with self.assertRaises(ReleaseSourceError):
            self._run(source.describe, memory=memory, attestation=ReleaseSourceError("invalid"))
        self.assertEqual(memory.verified, {})

    def test_a_probed_manifest_never_stands_in_for_a_verified_one(self):
        memory = source.WheelMemory()
        self._run(source.describe, memory=memory)
        memory.probed, memory.verified = memory.verified, {}
        self._run(source.describe, memory=memory)
        self.assertEqual(len(self.seen), 1)

    def test_a_remembered_release_is_judged_again_for_this_stack(self):
        self.payload = _wheel_bytes(manifest={
            "schema_version": 2, "version": "1.8.0", "requires": {"services": {"composer": ">=1.0"}},
            "migrations": {"effect": "none", "rollback_compatible": True}, "install": {"inline": "allowed"},
        })
        memory = source.WheelMemory()
        with patch.object(source.release_manifest, "read_composer_version", return_value="1.12.0"):
            self.assertTrue(self._run(source.describe, memory=memory)["inline_safe"])
        with patch.object(source.release_manifest, "read_composer_version", return_value="0.9.0"):
            with self.assertRaises(source.ComposerFloorError):
                self._run(source.describe, memory=memory, opener=self._offline)

    def test_a_callers_workdir_always_gets_a_verified_wheel(self):
        memory = source.WheelMemory()
        self._run(source.describe, memory=memory)
        work = self.root / "downloads"
        self._run(source.describe, memory=memory, workdir=work)
        self.assertEqual(len(self.seen), 1)
        self.assertTrue((work / "django_lux-1.8.0-py3-none-any.whl").is_file())

    def test_obtain_leaves_only_the_unpacked_release(self):
        _candidate, unpacked = self._run(source.obtain)
        self.assertTrue((unpacked / "dlux" / "__init__.py").is_file())
        self.assertEqual(self._left(), [unpacked.name])

    def test_a_failed_obtain_leaves_no_folder(self):
        with self.assertRaises(ReleaseSourceError):
            self._run(source.obtain, attestation=ReleaseSourceError("invalid"))
        self.assertEqual(self._left(), [])
        self.payload = _wheel_bytes(extra={"sitecustomize.py": ""})
        with self.assertRaises(ReleaseSourceError):
            self._run(source.obtain)
        self.assertEqual(self._left(), [])

    def test_obtain_keeps_a_callers_workdir(self):
        work = self.root / "work"
        _candidate, unpacked = self._run(source.obtain, workdir=work)
        self.assertEqual(unpacked, work / "unpacked")
        self.assertTrue((work / "django_lux-1.8.0-py3-none-any.whl").is_file())


class AttestationTests(unittest.TestCase):
    CANDIDATE = ReleaseCandidate(
        "1.8.0", "django_lux-1.8.0-py3-none-any.whl",
        "https://files.pythonhosted.org/django_lux-1.8.0-py3-none-any.whl", "a" * 64,
    )

    def setUp(self):
        self.sleeps = []

    def test_missing_verifier_refuses_rather_than_passes(self):
        """Fail closed: no verifier must never mean 'unsigned is fine'."""
        with patch.object(source.attestation.importlib.util, "find_spec", return_value=None):
            with self.assertRaises(ReleaseSourceError) as ctx:
                source.verify_attestation(self.CANDIDATE)
        self.assertIn("unverified", str(ctx.exception).lower())

    def test_a_failing_verification_is_refused(self):
        class _Completed:
            returncode = 1
            stdout = stderr = ""

        with patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
            with self.assertRaises(ReleaseSourceError):
                source.verify_attestation(self.CANDIDATE, sleep=self.sleeps.append, runner=lambda *a, **k: _Completed())

    def _refusal(self, stderr):
        class _Completed:
            returncode = 1
            stdout = ""

        _Completed.stderr = stderr
        with patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
            with self.assertRaises(ReleaseSourceError) as ctx:
                source.verify_attestation(self.CANDIDATE, sleep=self.sleeps.append, runner=lambda *a, **k: _Completed())
        return str(ctx.exception)

    def test_a_download_failure_is_not_called_an_invalid_attestation(self):
        message = self._refusal(
            "Error downloading file: HTTPSConnectionPool(host='files.pythonhosted.org', "
            "port=443): Read timed out. (read timeout=None)\n"
        )
        self.assertIn("Could not check", message)
        self.assertNotIn("invalid", message)
        self.assertIn("Read timed out", message)

    def test_a_rejected_attestation_says_invalid_and_why(self):
        message = self._refusal(
            "Verification failed for django_lux-1.8.0-py3-none-any.whl: "
            "Certificate's Build Config URI does not match\n"
        )
        self.assertIn("attestation is invalid", message)
        self.assertIn("Build Config URI", message)

    def test_missing_provenance_is_an_invalid_attestation(self):
        message = self._refusal('Provenance for file "django_lux-1.8.0-py3-none-any.whl" was not found\n')
        self.assertIn("attestation is invalid", message)

    def test_an_unexplained_failure_still_refuses_with_the_last_line(self):
        message = self._refusal("Traceback (most recent call last):\n  ...\nOSError: [Errno 30] Read-only file system\n")
        self.assertIn("Could not check", message)
        self.assertIn("Read-only file system", message)
        self.assertIn("nothing was installed", message)

    def test_a_verifier_timeout_says_so(self):
        def runner(*_a, **_k):
            raise source.attestation.subprocess.TimeoutExpired("pypi_attestations", 120)

        with patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
            with self.assertRaises(ReleaseSourceError) as ctx:
                source.verify_attestation(self.CANDIDATE, sleep=self.sleeps.append, runner=runner)
        self.assertIn("did not finish in time", str(ctx.exception))

    def test_a_passing_verification_is_accepted(self):
        class _Completed:
            returncode = 0
            stdout = stderr = ""

        with patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
            source.verify_attestation(self.CANDIDATE, sleep=self.sleeps.append, runner=lambda *a, **k: _Completed())


    def _scripted(self, *outcomes):
        """A runner that answers each call with the next (returncode, stderr)."""
        calls = []

        def runner(command, **_kwargs):
            calls.append(command[-1])
            code, stderr = outcomes[len(calls) - 1]
            return type("Completed", (), {"returncode": code, "stdout": "", "stderr": stderr})()
        return runner, calls

    def test_a_check_that_could_not_run_is_tried_again(self):
        runner, calls = self._scripted(
            (1, "Error downloading file: Read timed out.\n"),
            (1, "Error trying to get information for 'django-lux' from PyPI: 503\n"),
            (0, "OK: django_lux-1.8.0-py3-none-any.whl\n"),
        )
        with patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
            source.verify_attestation(self.CANDIDATE, runner=runner, sleep=self.sleeps.append)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleeps, list(source.RETRY_DELAYS))

    def test_an_invalid_attestation_is_never_tried_again(self):
        runner, calls = self._scripted((1, "Verification failed for x.whl: wrong repository\n"))
        with patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
            with self.assertRaises(ReleaseSourceError) as ctx:
                source.verify_attestation(self.CANDIDATE, runner=runner, sleep=self.sleeps.append)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertIn("attestation is invalid", str(ctx.exception))

    def test_a_check_that_never_runs_refuses_after_the_last_try(self):
        runner, calls = self._scripted(*[(1, "Error downloading file: Read timed out.\n")] * 3)
        with patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
            with self.assertRaises(ReleaseSourceError) as ctx:
                source.verify_attestation(self.CANDIDATE, runner=runner, sleep=self.sleeps.append)
        self.assertEqual(len(calls), 3)
        self.assertIn("Could not check", str(ctx.exception))

    def test_a_downloaded_wheel_is_verified_from_disk(self):
        """The verifier must not fetch the wheel a second time over a slow link (C3)."""
        runner, calls = self._scripted((0, ""))
        wheel = Path("/tmp/django_lux-1.8.0-py3-none-any.whl")
        with patch.object(source.attestation.importlib.util, "find_spec", return_value=object()):
            source.verify_attestation(self.CANDIDATE, wheel, runner=runner, sleep=self.sleeps.append)
        self.assertEqual(calls, [str(wheel)])


class AssessAndUnpackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, payload) -> Path:
        path = self.root / "w.whl"
        path.write_bytes(payload)
        return path

    @staticmethod
    def _candidate(version="1.8.0"):
        return ReleaseCandidate(version, f"django_lux-{version}-py3-none-any.whl",
                                f"https://files.pythonhosted.org/{version}.whl", "a" * 64)

    def test_accepts_an_inline_safe_release(self):
        manifest = source.assess(self._candidate(), self._write(_wheel_bytes()))
        self.assertTrue(manifest["inline_safe"])

    def test_refuses_a_release_that_requires_an_image_rebuild(self):
        """`inline_safe` is the release's call; composer honours it."""
        wheel = self._write(_wheel_bytes(inline_safe=False))
        with self.assertRaises(ReleaseSourceError) as ctx:
            source.assess(self._candidate(), wheel)
        self.assertIn("image rebuild", str(ctx.exception))

    def test_accepts_a_compatible_schema_two_release(self):
        wheel = self._write(_wheel_bytes(manifest={
            "schema_version": 2,
            "version": "1.8.0",
            "requires": {"services": {"composer": ">=1.3.8"}},
            "migrations": {
                "effect": "additive",
                "rollback_compatible": True,
            },
            "install": {"inline": "allowed"},
        }))

        manifest = source.assess(self._candidate(), wheel)

        self.assertTrue(manifest["inline_safe"])
        self.assertEqual(manifest["required_services"], {"composer": ">=1.3.8"})

    def test_refuses_an_unsafe_schema_two_migration(self):
        wheel = self._write(_wheel_bytes(manifest={
            "schema_version": 2,
            "version": "1.8.0",
            "requires": {},
            "migrations": {
                "effect": "destructive",
                "rollback_compatible": False,
            },
            "install": {"inline": "allowed"},
        }))

        with self.assertRaises(ReleaseSourceError) as ctx:
            source.assess(self._candidate(), wheel)
        self.assertIn("image rebuild", str(ctx.exception))

    def test_refuses_a_schema_two_release_requiring_newer_composer(self):
        wheel = self._write(_wheel_bytes(manifest={
            "schema_version": 2,
            "version": "1.8.0",
            "requires": {"services": {"composer": ">=9.0.0"}},
            "migrations": {
                "effect": "none",
                "rollback_compatible": True,
            },
            "install": {"inline": "allowed"},
        }))

        with self.assertRaises(ReleaseSourceError) as ctx:
            source.assess(self._candidate(), wheel)
        self.assertIn("requires Composer >=9.0.0", str(ctx.exception))
        self.assertEqual(ctx.exception.code, "composer_floor")
        self.assertEqual(ctx.exception.params["release"], "1.8.0")
        self.assertEqual(ctx.exception.params["requires"], ">=9.0.0")
        self.assertTrue(ctx.exception.params["running"])
        self.assertRegex(
            str(ctx.exception),
            r"^DjangoLux 1\.8\.0 requires Composer >=9\.0\.0; this deployment is running \S+\.$",
            "the wording DjangoLux 1.17.0 and older read",
        )

    def test_refuses_a_wheel_whose_manifest_names_another_version(self):
        wheel = self._write(_wheel_bytes(manifest_version="9.9.9"))
        with self.assertRaises(ReleaseSourceError):
            source.assess(self._candidate(), wheel)

    def test_refuses_a_wheel_without_a_manifest(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("dlux/__init__.py", "")
        with self.assertRaises(ReleaseSourceError):
            source.assess(self._candidate(), self._write(buffer.getvalue()))

    def test_unpacks_into_a_fresh_directory(self):
        target = source.unpack(self._write(_wheel_bytes()), self.root / "unpacked")
        self.assertTrue((target / "dlux" / "release-manifest.json").exists())

    def test_refuses_a_wheel_with_a_path_that_escapes_the_target(self):
        payload = _wheel_bytes(extra={"../../etc/evil": "x"})
        with self.assertRaises(ReleaseSourceError) as ctx:
            source.unpack(self._write(payload), self.root / "unpacked")
        self.assertIn("unsafe path", str(ctx.exception))


class StackSchemaRequirementTests(unittest.TestCase):
    """`requires.stack_schema` (DjangoLux 1.16): the stack stamp a release needs.

    `check --fix` migrates a stack; an inline update cannot. Below the floor the
    release is reported but not installed inline, with the reason saying so.
    """

    @staticmethod
    def _manifest(requirement=">=5", inline="allowed"):
        return {
            "schema_version": 2,
            "version": "1.16.1",
            "requires": {"stack_schema": requirement},
            "migrations": {"effect": "none", "rollback_compatible": True},
            "install": {"inline": inline},
        }

    def _normalize(self, stamp, **kwargs):
        with patch("composer.stack_schema.deployment_schema", return_value=stamp):
            return source.normalize_manifest(self._manifest(**kwargs), "1.16.1")

    def test_the_key_is_understood(self):
        self.assertIn("stack_schema", source.KNOWN_REQUIREMENT_KEYS)

    def test_a_stack_at_the_floor_installs_inline(self):
        manifest = self._normalize(5)
        self.assertTrue(manifest["inline_safe"])
        self.assertEqual(manifest["minimum_stack_schema"], 5)
        self.assertNotIn("stack_schema_reason", manifest)

    def test_an_older_stack_is_sent_to_check_fix(self):
        manifest = self._normalize(4)
        self.assertFalse(manifest["inline_safe"])
        self.assertIn("needs stack schema 5 (this stack is on 4)", manifest["stack_schema_reason"])
        self.assertIn("check --fix", manifest["stack_schema_reason"])

    def test_an_unstamped_stack_is_below_every_floor(self):
        manifest = self._normalize(None)
        self.assertFalse(manifest["inline_safe"])
        self.assertIn("unstamped", manifest["stack_schema_reason"])

    def test_a_release_that_forbids_inline_says_to_rebuild_after(self):
        manifest = self._normalize(4, inline="forbidden")
        self.assertIn("then rebuild the project image", manifest["stack_schema_reason"])

    def test_a_bare_number_is_a_floor_too(self):
        self.assertTrue(self._normalize(5, requirement=5)["inline_safe"])

    def test_an_invalid_requirement_is_refused(self):
        for requirement in ("five", ">=0"):
            with self.assertRaises(ReleaseSourceError):
                self._normalize(5, requirement=requirement)

    def test_assess_refuses_with_the_reason(self):
        with TemporaryDirectory() as tmp:
            wheel = Path(tmp) / "w.whl"
            wheel.write_bytes(_wheel_bytes(manifest=self._manifest()))
            candidate = ReleaseCandidate("1.16.1", wheel.name, "https://files.pythonhosted.org/w.whl", "a" * 64)
            with patch("composer.stack_schema.deployment_schema", return_value=4), \
                    self.assertRaises(ReleaseSourceError) as ctx:
                source.assess(candidate, wheel)
        self.assertIn("stack schema 5", str(ctx.exception))

    def test_the_stamp_is_read_from_the_project_compose_file(self):
        from composer import stack_schema

        with TemporaryDirectory() as tmp:
            self.assertIsNone(stack_schema.deployment_schema(tmp))
            (Path(tmp) / "compose.yml").write_text('x-environment: &de\n  DLUX_STACK_SCHEMA: "5"\n')
            self.assertEqual(stack_schema.deployment_schema(tmp), 5)




class StaleIndexRetryTests(unittest.TestCase):
    """PyPI's CDN served an index without a just-published beta to alternate
    requests, so an unpinned update settled for the release before it."""

    class _Selected(Exception):
        pass

    def _resolve(self, indexes, **kwargs):
        chosen = []
        stale = iter(indexes)

        def capture(candidate, destination, **_kwargs):
            chosen.append(candidate.version)
            raise self._Selected()

        sleeps = []
        with (
            patch.object(source.release_index, "fetch_index", side_effect=lambda **_k: next(stale)),
            patch.object(source.release_index, "fetch_release", return_value=None),
            patch.object(source.fetching, "download_wheel", side_effect=capture),
        ):
            with self.assertRaises(self._Selected):
                source.obtain(channel="beta", sleep=sleeps.append, **kwargs)
        return chosen[0], sleeps

    def test_rereads_a_stale_index_until_the_expected_release_appears(self):
        old = SelectionTests._candidates("1.11.0b1")
        new = SelectionTests._candidates("1.11.0b1", "1.11.0b2")
        chosen, sleeps = self._resolve([old, old, new], expected="1.11.0b2")
        self.assertEqual(chosen, "1.11.0b2")
        self.assertEqual(sleeps, [3, 6])

    def test_settles_for_what_the_index_offers_after_the_retries(self):
        old = SelectionTests._candidates("1.11.0b1")
        chosen, sleeps = self._resolve([old] * 4, expected="1.11.0b2")
        self.assertEqual(chosen, "1.11.0b1")
        self.assertEqual(sleeps, list(source.INDEX_RETRY_DELAYS))

    def test_an_unpinned_obtain_skips_a_quarantined_release(self):
        index = SelectionTests._candidates("1.11.0b1", "1.11.0b2")
        self.assertEqual(self._resolve([index], exclude=["1.11.0b2"]), ("1.11.0b1", []))

    def test_no_retry_when_current_or_pinned(self):
        new = SelectionTests._candidates("1.11.0b2")
        self.assertEqual(self._resolve([new], expected="1.11.0b2"), ("1.11.0b2", []))
        old = SelectionTests._candidates("1.11.0b1", "1.10.1")
        self.assertEqual(self._resolve([old], expected="1.11.0b2", target_version="1.10.1"), ("1.10.1", []))


def _release_page(version, digest="d" * 64, *, yanked=False, host="files.pythonhosted.org"):
    filename = f"django_lux-{version}-py3-none-any.whl"
    return json.dumps({
        "info": {"version": version},
        "urls": [
            {"filename": f"django_lux-{version}.tar.gz", "url": f"https://{host}/x.tar.gz",
             "digests": {"sha256": "e" * 64}, "yanked": False},
            {"filename": filename, "url": f"https://{host}/{filename}",
             "digests": {"sha256": digest}, "yanked": yanked},
        ],
    }).encode("utf-8")


class _PyPI:
    """A fake PyPI whose index lags behind its per-release pages."""

    def __init__(self, index_versions, published):
        self.index = SelectionTests._candidates(*index_versions)
        self.published = set(published)
        self.requested = []

    def opener(self, request, timeout=None):
        import urllib.error
        url = request.full_url
        self.requested.append(url)
        if url == source.PYPI_SIMPLE_URL:
            return _Response(_index([(c.filename, c.sha256) for c in self.index]), url)
        version = url.rstrip("/").split("/")[-2]
        if version in self.published:
            return _Response(_release_page(version), url)
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)


class CdnLagTests(unittest.TestCase):
    """2026-11-25: for minutes after 1.16.6 was published the index still ended
    at 1.16.6b1/1.16.5, while /pypi/django-lux/1.16.6/json was already fresh."""

    def test_a_pin_reads_its_own_release_page_when_the_index_lags(self):
        pypi = _PyPI(["1.16.5", "1.16.6b1"], published=["1.16.6"])
        sleeps = []
        found = source.resolve_candidate("1.16.6", opener=pypi.opener, sleep=sleeps.append)
        self.assertEqual(found.version, "1.16.6")
        self.assertEqual(found.sha256, "d" * 64)
        self.assertEqual(sleeps, [])

    def test_a_pin_retries_before_saying_not_published(self):
        pypi = _PyPI(["1.16.5"], published=[])
        sleeps = []
        with self.assertRaisesRegex(ReleaseSourceError, "1.16.6 is not published"):
            source.resolve_candidate("1.16.6", opener=pypi.opener, sleep=sleeps.append)
        self.assertEqual(sleeps, list(source.INDEX_RETRY_DELAYS))

    def test_a_pin_found_on_a_retry(self):
        pypi = _PyPI(["1.16.5"], published=[])
        sleeps = []

        def sleep(delay):
            sleeps.append(delay)
            pypi.published.add("1.16.6")

        found = source.resolve_candidate("1.16.6", opener=pypi.opener, sleep=sleep)
        self.assertEqual((found.version, sleeps), ("1.16.6", [3]))

    def test_an_unpinned_check_finds_the_final_of_the_newest_beta(self):
        pypi = _PyPI(["1.16.5", "1.16.6b1"], published=["1.16.6"])
        found = source.resolve_candidate(channel="stable", opener=pypi.opener, sleep=lambda _d: None)
        self.assertEqual(found.version, "1.16.6")

    def test_an_unpinned_check_finds_the_next_patch(self):
        pypi = _PyPI(["1.16.5"], published=["1.16.6"])
        found = source.resolve_candidate(channel="stable", opener=pypi.opener, sleep=lambda _d: None)
        self.assertEqual(found.version, "1.16.6")

    def test_stable_never_probes_or_picks_a_beta(self):
        pypi = _PyPI(["1.16.5"], published=["1.16.6b1", "1.17.0b1"])
        found = source.resolve_candidate(channel="stable", opener=pypi.opener, sleep=lambda _d: None)
        self.assertEqual(found.version, "1.16.5")
        self.assertFalse([u for u in pypi.requested if "b1/json" in u])

    def test_beta_probes_the_next_beta(self):
        pypi = _PyPI(["1.16.5", "1.16.6b1"], published=["1.16.6b2"])
        found = source.resolve_candidate(channel="beta", opener=pypi.opener, sleep=lambda _d: None)
        self.assertEqual(found.version, "1.16.6b2")

    def test_the_expected_release_is_read_directly(self):
        pypi = _PyPI(["1.11.0b1"], published=["1.11.0b4"])
        found = source.resolve_candidate(channel="beta", expected="1.11.0b4", opener=pypi.opener,
                                         sleep=lambda _d: None)
        self.assertEqual(found.version, "1.11.0b4")

    def test_a_quarantined_probe_result_is_still_skipped(self):
        pypi = _PyPI(["1.16.5"], published=["1.16.6"])
        found = source.resolve_candidate(channel="stable", exclude=["1.16.6"], opener=pypi.opener,
                                         sleep=lambda _d: None)
        self.assertEqual(found.version, "1.16.5")

    def test_probe_failures_do_not_fail_the_check(self):
        def opener(request, timeout=None):
            if request.full_url == source.PYPI_SIMPLE_URL:
                return _Response(_index([(c.filename, c.sha256) for c in SelectionTests._candidates("1.16.5")]),
                                 request.full_url)
            raise OSError("connection reset")
        found = source.resolve_candidate(channel="stable", opener=opener, sleep=lambda _d: None)
        self.assertEqual(found.version, "1.16.5")


class YankedReleaseTests(unittest.TestCase):
    """PyPI keeps a yanked release in the index and marks it `data-yanked` (PEP 592)."""

    def _resolve(self, *args, yanked="1.8.1", **kwargs):
        index = _index([(c.filename, c.sha256) for c in SelectionTests._candidates("1.8.0", "1.8.1")]).decode()
        link = f'<a href="https://files.pythonhosted.org/django_lux-{yanked}-py3-none-any.whl'
        self.assertIn(link, index)
        for mark in ('data-yanked="corrupted migration"', 'data-yanked=""', "data-yanked"):
            page = index.replace(link, link.replace("<a ", f'<a {mark} data-requires-python="&gt;=3.12" ')).encode()

            def opener(request, timeout=None):
                if request.full_url != source.PYPI_SIMPLE_URL:
                    raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
                return _Response(page, request.full_url)

            self.slept = []
            yield mark, source.resolve_candidate(*args, opener=opener, sleep=self.slept.append, **kwargs).version

    def test_the_newest_release_choice_skips_it(self):
        for mark, version in self._resolve():
            with self.subTest(mark=mark):
                self.assertEqual(version, "1.8.0")

    def test_the_last_check_named_it_and_nobody_waits_for_it(self):
        for mark, version in self._resolve(expected="1.8.1"):
            with self.subTest(mark=mark):
                self.assertEqual((version, self.slept), ("1.8.0", []))

    def test_a_pin_still_finds_it(self):
        for mark, version in self._resolve("1.8.1"):
            with self.subTest(mark=mark):
                self.assertEqual(version, "1.8.1")

    def test_a_stack_that_runs_it_is_not_moved_to_an_older_release(self):
        for mark, version in self._resolve(installed="1.8.1"):
            with self.subTest(mark=mark):
                self.assertEqual(version, "1.8.1")


class ReleasePageTests(unittest.TestCase):
    def _fetch(self, payload, url="https://pypi.org/pypi/django-lux/1.16.6/json"):
        return source.release_index.fetch_release("1.16.6", opener=_opener_for(payload, url))

    def test_reads_the_wheel_and_its_digest(self):
        found = self._fetch(_release_page("1.16.6"))
        self.assertEqual(found.filename, "django_lux-1.16.6-py3-none-any.whl")

    def test_a_yanked_wheel_is_absent(self):
        self.assertIsNone(self._fetch(_release_page("1.16.6", yanked=True)))

    def test_a_wheel_on_an_unapproved_host_is_absent(self):
        self.assertIsNone(self._fetch(_release_page("1.16.6", host="evil.example.com")))

    def test_a_wheel_for_another_version_is_absent(self):
        self.assertIsNone(self._fetch(_release_page("1.16.5")))

    def test_a_bad_digest_is_absent(self):
        self.assertIsNone(self._fetch(_release_page("1.16.6", digest="xyz")))

    def test_a_redirect_off_pypi_is_refused(self):
        with self.assertRaises(ReleaseSourceError):
            self._fetch(_release_page("1.16.6"), url="https://evil.example.com/json")


if __name__ == "__main__":
    unittest.main()
