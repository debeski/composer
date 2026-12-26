"""Health-gated inline DjangoLux update.

The happy path is the least interesting case. What earns this design its keep is
the failure branch: when the new release does not come back healthy, the
deployment must end up back on the previous one, with the bad release out of
reach — and when even that fails, it must say so loudly instead of pretending.
"""

import contextlib
import errno
import io
import json
import shutil
import os
import sys
import threading
import unittest
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from composer.dlux_package_update import (
    PackageUpdateResult,
    apply_package_update,
    prune_releases,
    rollback_package_update,
)
from composer.dlux_package_update.eligibility import _releases_problem, release_floor
from composer import volume_files
from composer.dlux_runtime import DluxRuntime, releases


class _FakeSource:
    """Stands in for PyPI: hands back an already-unpacked release directory."""

    def __init__(self, root: Path, version="1.8.0", error=None):
        self.root = root
        self.version = version
        self.error = error
        self.calls = []

    def obtain(self, target_version="", *, workdir=None, **_kwargs):
        self.calls.append(target_version)
        if self.error:
            raise self.error
        version = target_version or self.version
        unpacked = self.root / f"unpacked-{version}"
        (unpacked / "dlux").mkdir(parents=True, exist_ok=True)
        (unpacked / "dlux" / "release-manifest.json").write_text(
            json.dumps({"schema_version": 1, "version": version, "inline_safe": True}),
            encoding="utf-8",
        )
        return _Candidate(version), unpacked


class _Candidate:
    def __init__(self, version):
        self.version = version
        self.filename = f"django_lux-{version}-py3-none-any.whl"


class _Ops:
    """Scriptable restart/health pair. Each call pops the next scripted result."""

    def __init__(self, restarts=None, healths=None):
        self.restarts = list(restarts or [(True, "")])
        self.healths = list(healths or [(True, "")])
        self.restart_calls = 0
        self.health_calls = 0

    def restart(self):
        self.restart_calls += 1
        return self.restarts.pop(0) if self.restarts else (True, "")

    def health(self):
        self.health_calls += 1
        return self.healths.pop(0) if self.healths else (True, "")


@contextlib.contextmanager
def _full_volume(*names):
    """Once the yielded function is called, writing a file with one of these names fails."""
    full = []
    write = volume_files.replace_file

    def write_or_fail(folder, name, data, **kwargs):
        if full and name in names:
            raise OSError(errno.ENOSPC, "No space left on device")
        write(folder, name, data, **kwargs)

    with (unittest.mock.patch.object(volume_files.files, "replace_file", write_or_fail),
          unittest.mock.patch.object(releases, "replace_file", write_or_fail)):
        yield lambda: full.append(True)


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = DluxRuntime(self.root / "dlux-runtime")
        self.source = _FakeSource(self.root)
        self.addCleanup(self._tmp.cleanup)

    def _stage(self, version):
        _candidate, unpacked = self.source.obtain(version)
        self.runtime.stage_release(version, unpacked)


class ReleasesTheImageShadowsTests(_Base):
    """`dlux update --version 1.19.0b2` on an image baking 1.19.0b3 said "1.19.0b2 is
    active" while the image's 1.19.0b3 kept running."""

    def _apply(self, version, baked, active=None):
        if active:
            self.runtime.write_active(active[0], source=active[1])
        ops = _Ops()
        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health, target_version=version,
            source=self.source, baked_version=lambda: baked,
        )
        return result, ops

    def _rollback(self, version):
        ops = _Ops()
        return rollback_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health, target_version=version,
            baked_version=lambda: "1.19.0b4"), ops

    def test_a_rollback_below_the_image_says_the_version_was_not_used(self):
        self.runtime.write_active("1.19.0b4", source="image")
        for version, ok in (("1.18.10", False), ("1.19.0b4", True), ("", True)):
            with self.subTest(version):
                result, ops = self._rollback(version)
                self.assertEqual((result.ok, ops.restart_calls), (ok, 0))
                self.assertEqual("1.18.10 was not used" in result.message, not ok)

    def test_a_broken_pointer_does_not_swallow_the_version(self):
        self.runtime.state_dir.mkdir(parents=True, exist_ok=True)
        (self.runtime.state_dir / "active.json").write_text("[]")
        result, ops = self._rollback("1.18.10")
        self.assertEqual((result.ok, ops.restart_calls), (False, 0))
        self.assertIn("without --version", result.message)
        self.assertTrue(self._rollback("")[0].ok)

    def test_a_named_release_below_the_image_is_refused(self):
        result, ops = self._apply("1.19.0b2", "1.19.0b3", active=("1.19.0b3", "image"))
        self.assertFalse(result.ok)
        self.assertIn("would never run", result.message)
        self.assertIn("deploy a project image that bakes 1.19.0b2 or older", result.message)
        self.assertEqual((ops.restart_calls, self.runtime.staged_versions()), (0, []))
        self.assertEqual(self.runtime.read_active()["source"], "image")

    def test_the_image_release_named_while_a_newer_one_runs_points_to_rollback(self):
        self._stage("1.19.0b4")
        self.runtime.activate("1.19.0b4")
        result, ops = self._apply("1.19.0b3", "1.19.0b3")
        self.assertFalse(result.ok)
        self.assertIn("dlux rollback --version 1.19.0b3", result.message)
        self.assertEqual((ops.restart_calls, self.runtime.read_active()["version"]), (0, "1.19.0b4"))

    def test_the_image_release_named_on_the_image_is_already_active(self):
        result, ops = self._apply("1.19.0b3", "1.19.0b3", active=("1.19.0b3", "image"))
        self.assertTrue(result.ok)
        self.assertIn("already the active release", result.message)
        self.assertEqual((ops.restart_calls, self.runtime.staged_versions()), (0, []))

    def test_an_unpinned_update_older_than_the_image_changes_nothing(self):
        ops = _Ops()
        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            source=self.source, baked_version=lambda: "1.9.0",
        )
        self.assertTrue(result.ok)
        self.assertIn("Nothing was changed", result.message)
        self.assertEqual((ops.restart_calls, self.runtime.staged_versions()), (0, []))

    def test_a_release_newer_than_the_image_goes_ahead(self):
        result, ops = self._apply("1.19.0b4", "1.19.0b3", active=("1.19.0b3", "image"))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.runtime.read_active()["version"], "1.19.0b4")
        self.assertEqual(ops.restart_calls, 1)


class ApplySuccessTests(_Base):
    def test_a_healthy_update_stays_active(self):
        ops = _Ops()
        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            target_version="1.8.0", source=self.source, workdir=self.root / "work",
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.version, "1.8.0")
        self.assertFalse(result.rolled_back)
        self.assertEqual(self.runtime.read_active()["version"], "1.8.0")
        self.assertEqual(ops.restart_calls, 1)

    def test_reapplying_the_active_release_is_a_no_op(self):
        ops = _Ops()
        apply_package_update(self.runtime, restart=ops.restart, health_check=ops.health,
                             target_version="1.8.0", source=self.source, workdir=self.root / "w1")
        again = apply_package_update(self.runtime, restart=ops.restart, health_check=ops.health,
                                     target_version="1.8.0", source=self.source,
                                     workdir=self.root / "w2")

        self.assertTrue(again.ok)
        self.assertIn("already the active release", again.message)
        self.assertEqual(ops.restart_calls, 1, "must not restart to re-apply what is running")


class ApplyFailureTests(_Base):
    def test_an_unhealthy_update_is_rolled_back_and_quarantined(self):
        self._stage("1.7.1")
        self.runtime.activate("1.7.1")
        ops = _Ops(restarts=[(True, ""), (True, "")], healths=[(False, "web unhealthy"), (True, "")])

        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            target_version="1.8.0", source=self.source, workdir=self.root / "work",
        )

        self.assertFalse(result.ok)
        self.assertTrue(result.rolled_back)
        self.assertFalse(result.critical)
        self.assertIn("web unhealthy", result.message)
        self.assertEqual(self.runtime.read_active()["version"], "1.7.1")
        self.assertNotIn("1.8.0", self.runtime.staged_versions())
        self.assertEqual(ops.restart_calls, 2, "restart the new release, then the restored one")

    def test_the_quarantined_release_records_why(self):
        self._stage("1.7.1")
        self.runtime.activate("1.7.1")
        ops = _Ops(restarts=[(True, ""), (True, "")], healths=[(False, "celery crashed"), (True, "")])

        apply_package_update(self.runtime, restart=ops.restart, health_check=ops.health,
                             target_version="1.8.0", source=self.source, workdir=self.root / "work")

        reason = (self.runtime.failed / "1.8.0" / "quarantine-reason.txt").read_text(encoding="utf-8")
        self.assertIn("celery crashed", reason)

    def test_a_first_ever_update_rolls_back_to_the_image_release(self):
        ops = _Ops(restarts=[(True, ""), (True, "")], healths=[(False, "boom"), (True, "")])

        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            target_version="1.8.0", source=self.source, workdir=self.root / "work",
        )

        self.assertTrue(result.rolled_back)
        self.assertEqual(self.runtime.read_active(), {}, "back to the image copy")

    def test_a_failed_restart_is_treated_as_unhealthy(self):
        self._stage("1.7.1")
        self.runtime.activate("1.7.1")
        ops = _Ops(restarts=[(False, "compose restart failed"), (True, "")], healths=[(True, "")])

        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            target_version="1.8.0", source=self.source, workdir=self.root / "work",
        )

        self.assertFalse(result.ok)
        self.assertTrue(result.rolled_back)
        self.assertIn("compose restart failed", result.message)
        self.assertEqual(self.runtime.read_active()["version"], "1.7.1")

    def test_a_rollback_that_is_also_unhealthy_is_reported_as_critical(self):
        """Nothing automatic can fix this; it must not be reported as a tidy failure."""
        self._stage("1.7.1")
        self.runtime.activate("1.7.1")
        ops = _Ops(restarts=[(True, ""), (True, "")],
                   healths=[(False, "new release broke"), (False, "old release broke too")])

        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            target_version="1.8.0", source=self.source, workdir=self.root / "work",
        )

        self.assertFalse(result.ok)
        self.assertTrue(result.rolled_back)
        self.assertTrue(result.critical)
        self.assertIn("new release broke", result.message)
        self.assertIn("old release broke too", result.message)

    def _fail_with_a_full_volume(self, *full):
        """An unhealthy update; from the rollback on, these files cannot be written."""
        self._stage("1.7.1")
        self.runtime.activate("1.7.1")
        self.said = []
        ops = _Ops(healths=[(False, "web unhealthy"), (True, "")])
        with _full_volume(*full) as fill:
            def health():
                fill()
                return ops.health()

            result = apply_package_update(
                self.runtime, restart=ops.restart, health_check=health,
                target_version="1.8.0", source=self.source, workdir=self.root / "work",
                progress=self.said.append,
            )
        return result, ops

    def test_a_pointer_that_cannot_be_restored_is_critical(self):
        result, ops = self._fail_with_a_full_volume("generation")
        self.assertTrue(result.critical)
        self.assertFalse(result.rolled_back)
        self.assertIn("web unhealthy", result.message)
        self.assertIn("No space left", result.message)
        self.assertEqual(ops.restart_calls, 1, "the pointer still names the new release")

    def test_a_quarantine_that_cannot_be_recorded_does_not_stop_the_rollback(self):
        result, ops = self._fail_with_a_full_volume("quarantine-reason.txt")
        self.assertFalse(result.ok)
        self.assertFalse(result.critical)
        self.assertTrue(result.rolled_back)
        self.assertIn("No space left", "\n".join(self.said))
        self.assertEqual(ops.restart_calls, 2)
        self.assertEqual(self.runtime.read_active()["version"], "1.7.1")

    def test_a_fetch_failure_never_touches_the_running_deployment(self):
        self._stage("1.7.1")
        self.runtime.activate("1.7.1")
        broken = _FakeSource(self.root, error=RuntimeError("attestation invalid"))
        ops = _Ops()

        result = apply_package_update(self.runtime, restart=ops.restart, health_check=ops.health,
                                      source=broken, workdir=self.root / "work")

        self.assertFalse(result.ok)
        self.assertIn("attestation invalid", result.message)
        self.assertEqual(ops.restart_calls, 0)
        self.assertEqual(self.runtime.read_active()["version"], "1.7.1")



class _ChannelRecordingSource(_FakeSource):
    """Remembers which channel each unpinned resolve was asked for."""

    def __init__(self, root: Path):
        super().__init__(root, version="1.9.4b1")
        self.channels = []

    def obtain(self, target_version="", *, workdir=None, channel=None, **kwargs):
        self.channels.append(channel)
        return super().obtain(target_version, workdir=workdir, **kwargs)


class ChannelTests(_Base):
    """An unpinned update resolves on the deployment's channel, as `dlux check` does.

    Before 1.5.3b2 the apply path passed no channel, so a beta-channel deployment
    that `dlux check` had just offered 1.9.4b1 installed the newest stable instead.
    """

    def _update(self, **kwargs):
        source = _ChannelRecordingSource(self.root)
        ops = _Ops()
        result = apply_package_update(self.runtime, restart=ops.restart, health_check=ops.health,
                                      source=source, workdir=self.root / "work", **kwargs)
        self.assertTrue(result.ok, result.message)
        return source.channels

    def _write_policy(self, text):
        self.runtime.state_dir.mkdir(parents=True, exist_ok=True)
        (self.runtime.state_dir / "channel-policy.json").write_text(text, encoding="utf-8")

    def test_a_beta_policy_resolves_on_the_beta_channel(self):
        self._write_policy(json.dumps({"schema_version": 1, "channel": "beta"}))
        self.assertEqual(self._update(), ["beta"])

    def test_no_policy_resolves_on_stable(self):
        self.assertEqual(self._update(), ["stable"])

    def test_a_malformed_policy_resolves_on_stable(self):
        self._write_policy("{not json")
        self.assertEqual(self._update(), ["stable"])

    def test_an_explicit_channel_wins_over_the_policy(self):
        self._write_policy(json.dumps({"schema_version": 1, "channel": "beta"}))
        self.assertEqual(self._update(channel="stable"), ["stable"])

class RollbackTests(_Base):
    def test_rolls_back_to_the_previous_staged_release(self):
        self._stage("1.7.1")
        self._stage("1.8.0")
        self.runtime.activate("1.8.0")
        ops = _Ops()

        result = rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)

        self.assertTrue(result.ok)
        self.assertEqual(self.runtime.read_active()["version"], "1.7.1")

    def test_rolls_back_to_the_image_when_nothing_else_is_staged(self):
        self._stage("1.8.0")
        self.runtime.activate("1.8.0")
        ops = _Ops()

        result = rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)

        self.assertTrue(result.ok)
        self.assertEqual(self.runtime.read_active(), {})

    def _lock_secrets(self, locked=True):
        self.runtime.state_dir.mkdir(parents=True, exist_ok=True)
        (self.runtime.state_dir / "secrets-key.json").write_text(json.dumps({
            "schema_version": 1, "locked_with_dlux_key": locked, "fingerprint": "f" * 32,
            "first_release": "1.19.0b1",
        }), encoding="utf-8")

    def test_secrets_locked_with_dlux_key_hold_a_rollback_below_1_19(self):
        for staged, baked, refused in (
            (("1.18.10", "1.19.0"), "1.18.9", True), (("1.19.0",), "1.18.10", True),
            (("1.19.0b1", "1.19.0"), "1.18.9", False), (("1.19.1",), "1.19.0", False), (("1.19.0",), "", False),
        ):
            for locked in (True, False):
                with self.subTest(staged=staged, baked=baked, locked=locked):
                    self.runtime.active_file.unlink(missing_ok=True)
                    for version in staged:
                        if version not in self.runtime.staged_versions():
                            self._stage(version)
                    for version in self.runtime.staged_versions():
                        if version not in staged:
                            shutil.rmtree(self.runtime.release_path(version))
                    self.runtime.activate(staged[-1])
                    self._lock_secrets(locked)
                    ops, backups = _Ops(), []
                    result = rollback_package_update(
                        self.runtime, restart=ops.restart, health_check=ops.health,
                        before_swap=lambda: backups.append(1) or (True, "backed up"), baked_version=lambda: baked,
                    )
                    self.assertEqual(result.ok, not (refused and locked), result.message)
                    if refused and locked:
                        self.assertIn("dlux_key revert", result.message)
                        self.assertEqual((ops.restart_calls, backups), (0, []))
                        self.assertEqual(self.runtime.read_active()["version"], staged[-1])

    def test_an_update_to_an_older_release_waits_for_the_secrets_too(self):
        """`dlux update --version 1.18.10` activated it while DLUX_KEY locked the stored secrets."""
        class NeverAsked:
            @staticmethod
            def obtain(*_args, **_kwargs):
                raise AssertionError("nothing is fetched for a refused release")

        self._stage("1.19.0")
        self.runtime.activate("1.19.0")
        self._lock_secrets()
        ops = _Ops()
        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health, target_version="1.18.10", source=NeverAsked)
        self.assertFalse(result.ok)
        self.assertIn("dlux_key revert", result.message)
        self.assertEqual((ops.restart_calls, self.runtime.read_active()["version"]), (0, "1.19.0"))
        self._lock_secrets(False)
        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health, target_version="1.18.10", source=NeverAsked)
        self.assertIn("nothing is fetched", result.message, "unlocked, it goes on to fetch the release")

    def test_force_rolls_back_over_locked_secrets(self):
        self._stage("1.18.10")
        self._stage("1.19.0")
        self.runtime.activate("1.19.0")
        self._lock_secrets()
        ops = _Ops()
        self.assertTrue(rollback_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health, force=True).ok)

    def test_on_the_image_release_there_is_nothing_to_roll_back(self):
        """No backup, no restart: the image's release is already the floor."""
        self._stage("1.8.0")
        for pointer in (None, "image"):
            if pointer:
                self.runtime.write_active("1.8.1", source="image")
            ops = _Ops()
            backups = []

            result = rollback_package_update(
                self.runtime, restart=ops.restart, health_check=ops.health,
                before_swap=lambda: backups.append(1) or (True, "backed up"),
                baked_version=lambda: self.fail("the baked version was read"),
            )

            self.assertTrue(result.ok, pointer)
            self.assertFalse(result.rolled_back)
            self.assertIn("Nothing to roll back", result.message)
            self.assertEqual((ops.restart_calls, ops.health_calls, backups), (0, 0, []))
            self.assertEqual(result.steps, ["nothing-to-roll-back"])
        self.assertEqual(self.runtime.read_active()["source"], "image")

    def test_a_two_digit_patch_is_ordered_by_number_not_by_string(self):
        """"1.8.10" sorts below "1.8.9" as a string, and did here."""
        self._stage("1.8.9")
        self._stage("1.8.10")
        self.runtime.activate("1.8.10")
        ops = _Ops()

        result = rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)

        self.assertTrue(result.ok)
        self.assertEqual(self.runtime.read_active()["version"], "1.8.9")

    def test_a_release_above_the_active_one_is_never_a_rollback_target(self):
        """Rolling back twice must not roll forward onto what was just left."""
        self._stage("1.8.9")
        self._stage("1.8.10")
        self.runtime.activate("1.8.9")
        ops = _Ops()

        result = rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)

        self.assertTrue(result.ok)
        self.assertEqual(self.runtime.read_active(), {}, "back to the image, not up to 1.8.10")

    def test_a_rollback_that_cannot_write_the_pointer_changes_nothing(self):
        for staged in (["1.7.1", "1.8.0"], ["1.8.0"]):
            with self.subTest(staged=staged), TemporaryDirectory() as root:
                self.runtime = DluxRuntime(Path(root) / "dlux-runtime")
                for version in staged:
                    self._stage(version)
                self.runtime.activate("1.8.0")
                ops = _Ops()
                with _full_volume("generation") as fill:
                    fill()
                    result = rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)
                self.assertFalse(result.ok)
                self.assertIn("No space left", result.message)
                self.assertEqual(ops.restart_calls, 0)
                self.assertEqual(self.runtime.read_active()["version"], "1.8.0")

    def test_an_unhealthy_rollback_is_critical(self):
        self._stage("1.7.1")
        self._stage("1.8.0")
        self.runtime.activate("1.8.0")
        ops = _Ops(healths=[(False, "still broken")])

        result = rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)

        self.assertFalse(result.ok)
        self.assertTrue(result.critical)


class RollbackBakedFloorTests(_Base):
    """A volume release runs only when it is newer than the image's own DjangoLux.

    DjangoLux's supervisor (`resolve_release`) ignores a volume release at or
    below the baked version. Seen on testbed-dlux: 1.16.0b2 active over an image
    baking 1.16.0b1, with 1.15.x releases still staged, and the rollback said
    "Activating DjangoLux 1.15.5b1" while 1.16.0b1 is what came up.
    """

    def _rollback(self, baked):
        ops = _Ops()
        said = []
        probes = []

        def baked_version():
            probes.append(baked)
            return baked

        result = rollback_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            progress=said.append, baked_version=baked_version,
        )
        return result, said, probes

    def test_staged_releases_below_the_baked_image_give_way_to_the_image(self):
        for version in ("1.15.4", "1.15.4b4", "1.15.5b1", "1.16.0b2"):
            self._stage(version)
        self.runtime.activate("1.16.0b2")

        result, said, _probes = self._rollback("1.16.0b1")

        self.assertTrue(result.ok)
        self.assertEqual(self.runtime.read_active(), {}, "back to the image, not onto 1.15.5b1")
        self.assertIn("restore-image", result.steps)
        self.assertNotIn("activating", result.steps)
        self.assertIn("Returning to the DjangoLux release baked into the image (1.16.0b1)", said)
        self.assertFalse([line for line in said if "1.15.5b1" in line])

    def test_the_release_equal_to_the_baked_one_is_not_a_target(self):
        self._stage("1.16.0b1")
        self._stage("1.16.0b2")
        self.runtime.activate("1.16.0b2")

        result, _said, _probes = self._rollback("1.16.0b1")

        self.assertTrue(result.ok)
        self.assertEqual(self.runtime.read_active(), {})

    def test_a_release_between_the_baked_and_active_ones_is_still_chosen(self):
        for version in ("1.15.5b1", "1.16.0b2", "1.16.0b3"):
            self._stage(version)
        self.runtime.activate("1.16.0b3")

        result, said, _probes = self._rollback("1.16.0b1")

        self.assertTrue(result.ok)
        self.assertEqual(self.runtime.read_active()["version"], "1.16.0b2")
        self.assertIn("Activating DjangoLux 1.16.0b2", said)

    def test_an_unknown_baked_version_keeps_the_newest_release_below_the_active_one(self):
        self._stage("1.15.5b1")
        self._stage("1.16.0b2")
        self.runtime.activate("1.16.0b2")

        result, said, _probes = self._rollback("")

        self.assertTrue(result.ok)
        self.assertEqual(self.runtime.read_active()["version"], "1.15.5b1")
        self.assertTrue([line for line in said if line.startswith("Could not read it")])

    def test_the_image_is_not_probed_when_nothing_is_staged_below_the_active_release(self):
        self._stage("1.16.0b2")
        self.runtime.activate("1.16.0b2")

        result, _said, probes = self._rollback("1.16.0b1")

        self.assertTrue(result.ok)
        self.assertEqual(probes, [])
        self.assertEqual(self.runtime.read_active(), {})


class BakedVersionProbeTests(unittest.TestCase):
    """`dlux rollback` reads the baked DjangoLux from the image, not the volume."""

    def _probe(self, result=None, error=None):
        from composer import dlux_package_cli
        from composer.launcher import DockerComposeLauncher

        calls = []
        launcher = DockerComposeLauncher()
        launcher.resolve_active_compose_files = lambda: None
        launcher.resolve_secrets = lambda: (True, "")

        def run_docker_compose(args, timeout=None):
            calls.append(list(args))
            if error:
                raise error
            return result

        launcher.run_docker_compose = run_docker_compose
        with unittest.mock.patch("composer.launcher.DockerComposeLauncher", return_value=launcher):
            return dlux_package_cli._baked_version_probe(_RestartArgs())(), calls

    def test_reads_the_version_from_a_fresh_web_container(self):
        version, calls = self._probe((True, "1.16.0b1\n", ""))

        self.assertEqual(version, "1.16.0b1")
        self.assertEqual(calls[0][:5], ["run", "--rm", "--no-deps", "--entrypoint", "python"])
        self.assertIn("web", calls[0])
        self.assertIn("DLUX_BAKED_VERSION", calls[0][-1])

    def test_a_failed_or_unreadable_probe_is_unknown(self):
        self.assertEqual(self._probe((False, "", "no such service: web"))[0], "")
        self.assertEqual(self._probe((True, "Traceback (most recent call last)\n", ""))[0], "")
        self.assertEqual(self._probe(error=OSError("docker is not running"))[0], "")

    def test_the_rollback_command_hands_the_probe_to_the_rollback(self):
        from composer import dlux_package_cli
        from composer.dlux_package_cli import parse_dlux_update_args, run_dlux_update

        with TemporaryDirectory() as tmp:
            DluxRuntime(tmp).state_dir.mkdir(parents=True)
            args = parse_dlux_update_args(
                ["--runtime-root", tmp, "--backup", "skip"], action="rollback"
            )
            done = PackageUpdateResult(ok=True, message="Rolled back.")
            with (
                unittest.mock.patch.object(dlux_package_cli.update_command, "_build_operations",
                                           return_value=(lambda: (True, ""), lambda: (True, ""))),
                unittest.mock.patch.object(dlux_package_cli.update_command, "rollback_package_update",
                                           return_value=done) as rollback,
            ):
                self.assertEqual(run_dlux_update(args, []), 0)

        self.assertTrue(callable(rollback.call_args.kwargs["baked_version"]))


class PruneTests(_Base):
    def test_prunes_oldest_but_never_the_active_or_protected_release(self):
        for version in ("1.5.0", "1.6.0", "1.7.0", "1.7.1", "1.8.0"):
            self._stage(version)
        self.runtime.activate("1.8.0")

        removed = prune_releases(self.runtime, keep=2, protected=["1.7.1"])

        remaining = self.runtime.staged_versions()
        self.assertIn("1.8.0", remaining, "the active release is never pruned")
        self.assertIn("1.7.1", remaining, "a protected release is never pruned")
        self.assertTrue(removed)
        self.assertNotIn("1.5.0", remaining)

    def test_the_newest_kept_releases_are_the_newest_by_version(self):
        for version in ("1.8.8", "1.8.9", "1.8.10", "1.8.11"):
            self._stage(version)
        self.runtime.activate("1.8.11")

        prune_releases(self.runtime, keep=1)

        remaining = self.runtime.staged_versions()
        self.assertIn("1.8.11", remaining, "the active release is never pruned")
        self.assertIn("1.8.10", remaining, "the newest spare is the highest version")
        self.assertNotIn("1.8.8", remaining)


if __name__ == "__main__":
    unittest.main()


class MigrationApplierRestartTests(unittest.TestCase):
    """A release carrying migrations must reach a stack that applies them.

    Compose runs `pre_start` on create only, so restarting the applier activates
    a release whose migrations nobody runs: web and the worker then wait for them
    for ever, and the health gate rolls the update back (seen on the decrees
    acceptance stack, DjangoLux 1.9.0b2 with its migration 0022).
    """

    secrets = True
    secrets_error = ""

    def _launcher(self, config, calls):
        from composer.launcher import DockerComposeLauncher

        launcher = DockerComposeLauncher()
        launcher.compose_config_json = lambda: config
        launcher.recreate_containers = lambda services: (calls.append(("recreate", list(services))) or (True, "", ""))
        launcher.restart_containers = lambda: (calls.append(("restart", list(launcher.restart_services))) or (True, "", ""))
        launcher.monitor_health = lambda: (True, "")
        launcher.resolve_secrets = lambda: (self.secrets, self.secrets_error)
        return launcher

    def _restart(self, config, services=("web", "celery", "caddy")):
        from composer import dlux_package_cli

        calls = []
        launcher = self._launcher(config, calls)
        with unittest.mock.patch("composer.launcher.DockerComposeLauncher", return_value=launcher):
            restart, _health = dlux_package_cli._build_operations(_RestartArgs(), list(services))
        ok, _detail = restart()
        self.assertTrue(ok)
        return calls

    def test_the_applier_is_recreated_and_the_rest_restarted(self):
        config = {"services": {
            "celery": {"pre_start": [{"command": ["sh", "-c", "python manage.py migrator"]}]},
            "web": {}, "caddy": {},
        }}
        calls = self._restart(config)
        self.assertEqual(calls[0], ("recreate", ["celery"]))
        self.assertEqual(calls[1], ("restart", ["web", "caddy"]))

    def test_a_stack_without_pre_start_hooks_is_restarted_as_before(self):
        calls = self._restart({"services": {"web": {}, "celery": {}, "caddy": {}}})
        self.assertEqual(calls, [("recreate", []), ("restart", ["web", "celery", "caddy"])])

    def test_without_secrets_the_applier_is_not_recreated_on_compose_defaults(self):
        # A recreated container is built from the interpolated config: without
        # the secrets it would come up on compose defaults and a placeholder
        # SECRET_KEY, and its pre_start migrate step dies (seen live).
        self.secrets, self.secrets_error = False, ".secrets/.env is missing variables."
        self.addCleanup(lambda: setattr(self, "secrets", True))
        config = {"services": {"celery": {"pre_start": [{"command": "python manage.py migrator"}]}}}
        calls = []
        launcher = self._launcher(config, calls)
        from composer import dlux_package_cli

        with unittest.mock.patch("composer.launcher.DockerComposeLauncher", return_value=launcher):
            restart, _health = dlux_package_cli._build_operations(_RestartArgs(), ["web", "celery"])
        ok, detail = restart()
        self.assertFalse(ok)
        self.assertIn("Refusing to recreate celery", detail)
        self.assertIn("not activated", detail)
        self.assertEqual(calls, [])

    def _run_command(self, action, config, *, target="1.8.0"):
        """`dlux update` or `dlux rollback` on a volume with 1.7.1 below the active 1.7.2."""
        from composer import dlux_package_cli, dlux_release_source

        with TemporaryDirectory() as tmp:
            runtime = DluxRuntime(Path(tmp) / "dlux-runtime")
            source = _FakeSource(Path(tmp))
            for version in ("1.7.1", "1.7.2"):
                runtime.stage_release(version, source.obtain(version)[1])
                runtime.activate(version)
            generation = runtime.read_generation()
            args = dlux_package_cli.parse_dlux_update_args(
                ["--runtime-root", str(runtime.root), "--backup", "skip"], action=action)
            launcher = self._launcher(config, calls := [])
            with (
                unittest.mock.patch("composer.launcher.DockerComposeLauncher", return_value=launcher),
                unittest.mock.patch.object(dlux_package_cli.image_version, "_baked_version_probe",
                                           return_value=lambda: ""),
                unittest.mock.patch.object(dlux_release_source, "obtain",
                                           side_effect=lambda *_a, **_k: source.obtain(target)),
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as said,
            ):
                code = dlux_package_cli.run_dlux_update(args, [])
            untouched = (runtime.read_generation() == generation and calls == []
                         and not runtime.quarantined_versions())
            return code, untouched, said.getvalue()

    def test_missing_secrets_are_noticed_before_the_swap(self):
        self.secrets, self.secrets_error = False, ".secrets/.env is missing variables."
        applier = {"services": {"web": {}, "worker": {"pre_start": [{"command": "python manage.py migrator"}]}}}
        for action in ("update", "rollback"):
            with self.subTest(action=action):
                code, untouched, said = self._run_command(action, applier)
                self.assertEqual(code, 1, said)
                self.assertTrue(untouched)
                self.assertIn("Nothing was changed", said)
                self.assertIn(self.secrets_error, said)

    def test_missing_secrets_do_not_stop_a_run_that_recreates_nothing(self):
        self.secrets = False
        for action in ("update", "rollback"):
            with self.subTest(action=action):
                self.assertEqual(self._run_command(action, {"services": {"web": {}}})[:2], (0, False))
        applier = {"services": {"web": {}, "worker": {"pre_start": [{"command": "python manage.py migrator"}]}}}
        self.assertEqual(self._run_command("update", applier, target="1.7.2")[:2], (0, True), "already active")

    def test_missing_secrets_that_make_the_compose_files_unreadable_are_noticed_too(self):
        # `${VAR:?}`: the services cannot be read, and `docker compose -f … restart` fails too, also with a project name.
        self.secrets, self.secrets_error = False, ".secrets/.env is missing variables."
        with TemporaryDirectory() as project, contextlib.chdir(project), \
                unittest.mock.patch.dict(os.environ, {"COMPOSE_PROJECT_NAME": "shop"}):
            for action in ("update", "rollback"):
                with self.subTest(action=action):
                    code, untouched, said = self._run_command(action, None)
                    self.assertEqual(code, 1, said)
                    self.assertTrue(untouched)
                    self.assertIn("Nothing was changed: the Compose files cannot be read", said)
                    self.assertIn(self.secrets_error, said)

    def test_an_applier_outside_the_restart_set_is_left_alone(self):
        config = {"services": {"migrator-only": {"pre_start": [{"command": "python manage.py migrate"}]}}}
        calls = self._restart(config)
        self.assertEqual(calls[0], ("recreate", []))

    def _restart_defaults(self, config, launcher=None, calls=None):
        from composer import dlux_package_cli

        services, explicit = dlux_package_cli._restart_services(_RestartArgs())
        self.assertFalse(explicit)
        if launcher is None:
            launcher = self._launcher(config, calls := [])
        with unittest.mock.patch("composer.launcher.DockerComposeLauncher", return_value=launcher):
            restart, _health = dlux_package_cli._build_operations(
                _RestartArgs(), services, only_defined=not explicit)
        ok, _detail = restart()
        self.assertTrue(ok)
        return calls

    def test_on_schema_5_worker_applies_and_web_restarts(self):
        """A stack generated on stack schema 5 has no celery to restart."""
        config = {"services": {
            "worker": {"pre_start": [{"command": ["sh", "-c", "python manage.py migrator"]}]},
            "web": {}, "caddy": {},
        }}
        self.assertEqual(self._restart_defaults(config), [("recreate", ["worker"]), ("restart", ["web"])])

    def test_a_migrated_stack_restarts_its_project_celery_too(self):
        config = {"services": {
            "worker": {"pre_start": [{"command": "python manage.py migrator"}]},
            "celery": {}, "web": {},
        }}
        self.assertEqual(
            self._restart_defaults(config), [("recreate", ["worker"]), ("restart", ["web", "celery"])]
        )

    def test_a_schema_4_stack_keeps_celery_as_the_applier(self):
        config = {"services": {
            "celery": {"pre_start": [{"command": "python manage.py migrator"}]}, "web": {},
        }}
        self.assertEqual(self._restart_defaults(config), [("recreate", ["celery"]), ("restart", ["web"])])

    def test_a_compose_file_that_requires_a_secret_is_read_with_the_secrets(self):
        """`${VAR:?}` makes `docker compose config` fail until the secrets are loaded."""
        config = {"services": {
            "worker": {"pre_start": [{"command": "python manage.py migrator"}]}, "web": {},
        }}
        launcher = self._launcher(config, calls := [])
        loaded = []
        launcher.resolve_secrets = lambda: (loaded.append(True) or (True, ""))
        launcher.compose_config_json = lambda: config if loaded else None
        self.assertEqual(
            self._restart_defaults(config, launcher, calls), [("recreate", ["worker"]), ("restart", ["web"])]
        )

    def test_an_operator_list_is_used_as_given(self):
        from composer import dlux_package_cli

        with unittest.mock.patch.dict("os.environ", {"COMPOSER_DLUX_RESTART_SERVICES": "web,metrics"}):
            self.assertEqual(dlux_package_cli._restart_services(_RestartArgs()), (["web", "metrics"], True))


class _RestartArgs:
    file = None
    dev = False
    restart_services = None


class PublishedAvailabilityTests(unittest.TestCase):
    def _read(self, payload, channel="beta"):
        from types import SimpleNamespace

        from composer.dlux_package_update import _published_availability

        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            if payload is not None:
                (state / "package-available.json").write_text(
                    payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8"
                )
            return _published_availability(SimpleNamespace(state_dir=state), channel)

    def test_only_an_available_release_on_the_same_channel_counts(self):
        self.assertEqual(self._read({"available": True, "version": "1.11.0b2", "channel": "beta"}), "1.11.0b2")
        self.assertEqual(self._read({"available": True, "version": "1.11.0b2", "channel": "beta"}, "stable"), "")
        self.assertEqual(self._read({"available": False, "version": "1.11.0b2", "channel": "beta"}), "")
        self.assertEqual(self._read({"available": True, "version": "1.11.0b2", "channel": "nightly"}), "")
        self.assertEqual(self._read("not json"), "")
        self.assertEqual(self._read(None), "")


class OperationLockTests(_Base):
    """Two updates started a second apart (stress run 2026-11-14): one ran, the
    other found the unpacked release gone ("Staged directory does not contain a
    'dlux' package"). The CLI and the executor share the volume, not a process."""

    def setUp(self):
        super().setUp()
        self._stage("1.7.1")
        self.runtime.activate("1.7.1")

    def _apply(self, version="1.8.0", ops=None, **kwargs):
        ops = ops or _Ops()
        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            target_version=version, source=self.source, workdir=self.root / f"w-{version}",
            **kwargs,
        )
        return result, ops

    def _volume(self):
        return (
            self.runtime.active_file.read_text(encoding="utf-8"),
            self.runtime.read_generation(),
            self.runtime.staged_versions(),
            sorted(path.name for path in self.runtime.root.rglob("*")),
        )

    def assertLockFree(self):
        try:
            with self.runtime.package_operation_lock():
                pass
        except Exception as exc:  # pragma: no cover - the failure message is the point
            self.fail(f"the operation lock was left held: {exc}")

    def test_an_update_and_a_rollback_make_the_volumes_folders_again(self):
        names = ("staging", "downloads", "failed")

        def plant():
            for name in names:
                shutil.rmtree(self.runtime.root / name, ignore_errors=True)
                (self.runtime.root / name).symlink_to("nowhere")

        def rollback():
            ops = _Ops()
            return rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)

        for run in (lambda: self._apply()[0], rollback):
            plant()
            result = run()
            self.assertTrue(result.ok, result.message)
            for name in names:
                self.assertTrue((self.runtime.root / name).is_dir() and not (self.runtime.root / name).is_symlink(), name)

    def test_a_linked_folder_of_quarantined_releases_keeps_them_out(self):
        elsewhere = self.runtime.root / "kept"
        (elsewhere / "1.8.0").mkdir(parents=True)
        shutil.rmtree(self.runtime.failed, ignore_errors=True)
        self.runtime.failed.symlink_to(elsewhere)
        self.assertFalse(self._apply()[0].ok)
        self.assertEqual(_releases_problem(self.runtime), "")
        self.assertEqual(self.runtime.quarantined_versions(), ["1.8.0"])

    def test_a_folder_that_cannot_be_made_does_not_stop_a_rollback(self):
        self.assertTrue(self._apply()[0].ok)
        self.runtime.staging.symlink_to("nowhere")
        ops, make = _Ops(), os.mkdir

        def full(name, *args, **kwargs):
            if name == "staging":
                raise OSError(errno.ENOSPC, "No space left on device")
            return make(name, *args, **kwargs)

        with unittest.mock.patch("os.mkdir", full), \
             unittest.mock.patch("builtins.print") as said:
            result = rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.runtime.read_active()["version"], "1.7.1")
        self.assertIn("No space left on device", str(said.call_args_list))

    def test_an_update_is_refused_while_another_operation_runs(self):
        backup = unittest.mock.Mock(return_value=(True, "backup taken"))

        with self.runtime.package_operation_lock():
            before = self._volume()
            result, ops = self._apply(before_swap=backup)

        self.assertFalse(result.ok)
        self.assertFalse(result.rolled_back)
        self.assertEqual(
            result.message,
            "Another DjangoLux update or rollback is already running; nothing was changed.",
        )
        self.assertEqual(self.source.calls, ["1.7.1"], "nothing fetched or unpacked")
        backup.assert_not_called()
        self.assertEqual(ops.restart_calls, 0)
        self.assertEqual(self._volume(), before)

    def test_a_rollback_is_refused_while_another_operation_runs(self):
        self._apply("1.8.0")
        ops = _Ops()

        with self.runtime.package_operation_lock():
            before = self._volume()
            result = rollback_package_update(self.runtime, restart=ops.restart,
                                             health_check=ops.health)

        self.assertFalse(result.ok)
        self.assertIn("already running; nothing was changed", result.message)
        self.assertEqual(ops.restart_calls, 0)
        self.assertEqual(self._volume(), before)

    def test_the_lock_is_released_after_a_successful_update(self):
        result, _ops = self._apply()
        self.assertTrue(result.ok, result.message)
        self.assertLockFree()

    def test_the_lock_is_released_after_a_failed_update(self):
        result, _ops = self._apply(ops=_Ops(healths=[(False, "web unhealthy"), (True, "")]))
        self.assertTrue(result.rolled_back)
        self.assertLockFree()

        self.source.error = RuntimeError("PyPI is down")
        result, _ops = self._apply("1.9.0")
        self.assertFalse(result.ok)
        self.assertLockFree()

    def test_the_lock_is_released_after_an_exception(self):
        def explode():
            raise RuntimeError("docker went away")

        with self.assertRaises(RuntimeError):
            apply_package_update(self.runtime, restart=explode, health_check=_Ops().health,
                                 target_version="1.8.0", source=self.source,
                                 workdir=self.root / "w")
        self.assertLockFree()

        with self.assertRaises(RuntimeError):
            rollback_package_update(self.runtime, restart=explode, health_check=_Ops().health)
        self.assertLockFree()

    def test_the_lock_is_released_after_a_rollback(self):
        self._apply("1.8.0")
        ops = _Ops()
        result = rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health)
        self.assertTrue(result.ok, result.message)
        self.assertLockFree()

    def test_a_pipe_never_holds_an_operation(self):
        """At the lock's name, and in place of the manifest of the release being applied."""
        lock = self.runtime.state_dir / "package-operation.lock"
        os.mkfifo(lock)
        unpacked = self.root / "unpacked"
        (unpacked / "dlux").mkdir(parents=True)
        os.mkfifo(unpacked / "dlux" / "release-manifest.json")
        ops, done = _Ops(), []
        waiting = threading.Thread(daemon=True, target=lambda: done.extend((
            rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health), release_floor(unpacked))))
        waiting.start()
        waiting.join(5)
        self.assertEqual(len(done), 2, "it waits for ever")
        self.assertIn("not a regular file", done[0].message)
        self.assertEqual(done[1], "")

    def test_neither_an_update_nor_a_rollback_goes_on_without_its_releases_folder(self):
        self.runtime.releases.rename(self.runtime.root / "releases-before")
        self.runtime.releases.symlink_to(self.runtime.root / "releases-before")
        generation, ops, backups = self.runtime.read_generation(), _Ops(), []
        before = lambda: backups.append(1) or (True, "")
        for result in (
            self._apply(ops=ops, before_swap=before)[0],
            rollback_package_update(self.runtime, restart=ops.restart, health_check=ops.health, before_swap=before),
        ):
            self.assertFalse(result.ok)
            self.assertIn("Nothing was changed", result.message)
        self.assertEqual((self.runtime.read_generation(), backups), (generation, []))


class QuarantineTests(_Base):
    """A release that failed its health check stayed on offer, and asking for it
    again cost another backup, restart and rollback (stress run 2026-11-14)."""

    def setUp(self):
        super().setUp()
        self._stage("1.7.1")
        self.runtime.activate("1.7.1")
        result = self._apply(ops=_Ops(healths=[(False, "web unhealthy"), (True, "")]))[0]
        self.assertTrue(result.rolled_back)
        self.source.calls.clear()

    def _apply(self, version="1.8.0", ops=None, **kwargs):
        ops = ops or _Ops()
        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health,
            target_version=version, source=self.source, workdir=self.root / f"w-{version}",
            **kwargs,
        )
        return result, ops

    def test_a_quarantined_release_is_refused_with_nothing_changed(self):
        backup = unittest.mock.Mock(return_value=(True, "backup taken"))
        generation = self.runtime.read_generation()

        result, ops = self._apply(before_swap=backup)

        self.assertFalse(result.ok)
        self.assertFalse(result.rolled_back)
        self.assertEqual(result.steps, ["quarantined"])
        self.assertIn("DjangoLux 1.8.0 is quarantined", result.message)
        self.assertIn("(web unhealthy)", result.message)
        self.assertIn("Nothing was changed.", result.message)
        self.assertIn("--version 1.8.0 --retry-quarantined", result.message)
        self.assertEqual(self.source.calls, [], "refused before anything is fetched")
        backup.assert_not_called()
        self.assertEqual(ops.restart_calls, 0)
        self.assertEqual(self.runtime.read_active()["version"], "1.7.1")
        self.assertEqual(self.runtime.read_generation(), generation)
        self.assertEqual(self.runtime.quarantined_versions(), ["1.8.0"])

    def test_an_unpinned_resolve_onto_it_is_refused_too(self):
        result, ops = self._apply(version="")
        self.assertFalse(result.ok)
        self.assertIn("1.8.0 is quarantined", result.message)
        self.assertEqual(ops.restart_calls, 0)

    def test_a_retry_applies_it_and_keeps_the_record_aside(self):
        result, _ops = self._apply(retry_quarantined=True)

        self.assertTrue(result.ok, result.message)
        self.assertIn("quarantine-cleared", result.steps)
        self.assertEqual(self.runtime.read_active()["version"], "1.8.0")
        self.assertEqual(self.runtime.quarantined_versions(), [])
        kept = list(self.runtime.failed.glob("1.8.0.retried-*"))
        self.assertEqual(len(kept), 1)
        self.assertIn("web unhealthy", (kept[0] / "quarantine-reason.txt").read_text(encoding="utf-8"))

    def test_a_retry_that_fails_again_is_quarantined_again(self):
        result, _ops = self._apply(
            retry_quarantined=True, ops=_Ops(healths=[(False, "still broken"), (True, "")]),
        )

        self.assertTrue(result.rolled_back)
        self.assertEqual(self.runtime.read_active()["version"], "1.7.1")
        self.assertIn("still broken", self.runtime.quarantined_reason("1.8.0"))
        kept = list(self.runtime.failed.glob("1.8.0.retried-*"))
        self.assertEqual(len(kept), 1, "the first failure's record is kept")
        self.assertIn("web unhealthy", (kept[0] / "quarantine-reason.txt").read_text(encoding="utf-8"))

    def test_other_releases_are_not_affected(self):
        result, _ops = self._apply("1.8.1")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.runtime.quarantined_versions(), ["1.8.0"])

    def test_an_unpinned_update_skips_it(self):
        from composer import dlux_release_source

        self.runtime.state_dir.joinpath("package-available.json").write_text(
            json.dumps({"available": True, "version": "1.8.0", "channel": "stable"}), encoding="utf-8",
        )
        seen = {}

        def obtain(target_version="", **kwargs):
            seen.update(kwargs)
            return self.source.obtain("1.7.2")

        with unittest.mock.patch.object(dlux_release_source, "obtain", side_effect=obtain):
            result = apply_package_update(self.runtime, restart=_Ops().restart,
                                          health_check=_Ops().health, workdir=self.root / "w")

        self.assertTrue(result.ok, result.message)
        self.assertEqual(seen["exclude"], ["1.8.0"])
        self.assertNotIn("expected", seen, "no stale-index wait for a release it will skip")

    def test_an_unpinned_update_says_what_is_installed(self):
        """So a stack on a release that was yanked since is not moved to an older one."""
        from composer import dlux_release_source

        self._stage("1.7.1")
        self.runtime.activate("1.7.1")
        with unittest.mock.patch.object(
            dlux_release_source, "obtain", side_effect=lambda *_a, **_k: self.source.obtain("1.7.1"),
        ) as obtain:
            apply_package_update(self.runtime, restart=_Ops().restart, health_check=_Ops().health)
        self.assertEqual(obtain.call_args.kwargs["installed"], "1.7.1")


class RetryQuarantinedFlagTests(unittest.TestCase):
    def test_only_update_takes_the_flag(self):
        from composer.dlux_package_cli import parse_dlux_update_args

        self.assertTrue(parse_dlux_update_args(
            ["--version", "1.8.0", "--retry-quarantined"]).retry_quarantined)
        self.assertFalse(parse_dlux_update_args([]).retry_quarantined)
        self.assertFalse(parse_dlux_update_args([], action="rollback").retry_quarantined)
        self.assertFalse(parse_dlux_update_args([], action="check").retry_quarantined)
        with self.assertRaises(SystemExit), unittest.mock.patch("sys.stderr"):
            parse_dlux_update_args(["--retry-quarantined"], action="rollback")

    def _run(self, argv):
        from composer import dlux_package_cli
        from composer.dlux_package_cli import parse_dlux_update_args, run_dlux_update

        with TemporaryDirectory() as tmp:
            DluxRuntime(tmp).state_dir.mkdir(parents=True)
            args = parse_dlux_update_args(["--runtime-root", tmp, "--backup", "skip", *argv])
            done = PackageUpdateResult(ok=True, message="DjangoLux 1.8.0 is active.")
            with (
                unittest.mock.patch.object(dlux_package_cli.update_command, "_build_operations",
                                           return_value=(lambda: (True, ""), lambda: (True, ""))),
                unittest.mock.patch.object(dlux_package_cli.update_command, "apply_package_update",
                                           return_value=done) as apply,
                unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"),
            ):
                code = run_dlux_update(args, [])
        return code, apply

    def test_the_flag_reaches_the_update(self):
        code, apply = self._run(["--version", "1.8.0", "--retry-quarantined"])
        self.assertEqual(code, 0)
        self.assertTrue(apply.call_args.kwargs["retry_quarantined"])

        code, apply = self._run(["--version", "1.8.0"])
        self.assertFalse(apply.call_args.kwargs["retry_quarantined"])

    def test_a_retry_must_name_the_release(self):
        code, apply = self._run(["--retry-quarantined"])
        self.assertEqual(code, 2)
        apply.assert_not_called()


class AvailabilitySkipsQuarantineTests(unittest.TestCase):
    """`dlux check` kept publishing a release that had already failed here, so
    DjangoLux's Updates card kept offering it."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runtime = DluxRuntime(Path(self._tmp.name) / "dlux-runtime")
        self.runtime.state_dir.mkdir(parents=True)
        record = self.runtime.failed / "1.9.0"
        record.mkdir(parents=True)
        (record / "quarantine-reason.txt").write_text("web unhealthy\n", encoding="utf-8")

    def _describe(self, version):
        described = {"version": version, "inline_safe": True, "reason": "", "manifest": {}}
        return unittest.mock.patch("composer.dlux_release_source.describe", return_value=described)

    def test_the_newest_release_choice_skips_it(self):
        from composer.dlux_package_cli import build_availability_payload

        with self._describe("1.8.1") as describe:
            payload = build_availability_payload(runtime=self.runtime)

        self.assertEqual(describe.call_args.kwargs["exclude"], ["1.9.0"])
        self.assertEqual(payload["version"], "1.8.1")
        self.assertTrue(payload["inline_safe"])
        self.assertEqual(payload["quarantined"], ["1.9.0"])

    def test_the_resident_check_skips_it_too(self):
        from composer.dlux_package_cli import build_availability_payload

        with self._describe("1.8.1") as describe:
            build_availability_payload(state_dir=self.runtime.state_dir)

        self.assertEqual(describe.call_args.kwargs["exclude"], ["1.9.0"])

    def test_a_composer_floor_refusal_is_reported_with_its_code(self):
        from composer.dlux_package_cli import build_availability_payload
        from composer.dlux_release_source import ComposerFloorError

        refusal = ComposerFloorError("1.17.1", ">=1.12.1b1", "1.12.0")
        with unittest.mock.patch("composer.dlux_release_source.describe", side_effect=refusal):
            payload = build_availability_payload(runtime=self.runtime)

        self.assertFalse(payload["available"])
        self.assertEqual(
            payload["error"],
            "DjangoLux 1.17.1 requires Composer >=1.12.1b1; this deployment is running 1.12.0.",
        )
        self.assertEqual(payload["error_code"], "composer_floor")
        self.assertEqual(payload["error_params"],
                         {"release": "1.17.1", "requires": ">=1.12.1b1", "running": "1.12.0"})

    def test_other_check_failures_carry_no_code(self):
        from composer.dlux_package_cli import build_availability_payload
        from composer.dlux_release_source import ReleaseSourceError

        with unittest.mock.patch("composer.dlux_release_source.describe",
                                 side_effect=ReleaseSourceError("attestation is invalid")):
            payload = build_availability_payload(runtime=self.runtime)

        self.assertNotIn("error_code", payload)
        self.assertNotIn("error_params", payload)

    def test_a_pinned_check_reports_it_as_not_installable(self):
        from composer.dlux_package_cli import availability_summary, build_availability_payload

        with self._describe("1.9.0") as describe:
            payload = build_availability_payload("1.9.0", runtime=self.runtime)

        self.assertEqual(describe.call_args.kwargs["exclude"], ())
        self.assertFalse(payload["inline_safe"])
        self.assertIn("1.9.0 is quarantined", payload["reason"])
        self.assertIn("--retry-quarantined", payload["reason"])
        self.assertIn("1.9.0 is quarantined", availability_summary(payload, "1.8.0"))

    def test_nothing_left_is_reported_as_none_available(self):
        from composer.dlux_package_cli import build_availability_payload
        from composer.dlux_release_source import ReleaseCandidate

        index = [ReleaseCandidate("1.9.0", "django_lux-1.9.0-py3-none-any.whl",
                                  "https://files.pythonhosted.org/x.whl", "a" * 64)]
        with (
            unittest.mock.patch("composer.dlux_release_source.release_index.fetch_index", return_value=index),
            unittest.mock.patch("composer.dlux_release_source.release_index.fetch_release", return_value=None),
        ):
            payload = build_availability_payload(runtime=self.runtime)

        self.assertFalse(payload["available"])
        self.assertIn("No DjangoLux release is available", payload["error"])
        self.assertIn("skipped quarantined 1.9.0", payload["error"])

    def test_a_retried_release_is_offered_again(self):
        from composer.dlux_package_cli import build_availability_payload

        self.runtime.set_aside_quarantine("1.9.0")
        with self._describe("1.9.0") as describe:
            payload = build_availability_payload(runtime=self.runtime)

        self.assertEqual(describe.call_args.kwargs["exclude"], [])
        self.assertTrue(payload["inline_safe"])


class DryRunTests(unittest.TestCase):
    """A dry run previews what `dlux update` would do, under the same lock."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runtime = DluxRuntime(Path(self._tmp.name) / "dlux-runtime")
        self.runtime.state_dir.mkdir(parents=True)
        (self.runtime.failed / "1.9.0").mkdir(parents=True)
        self.source = _FakeSource(Path(self._tmp.name))

    def _run(self, argv):
        from composer import dlux_release_source
        from composer.dlux_package_cli import parse_dlux_update_args, run_dlux_update

        args = parse_dlux_update_args(["--runtime-root", str(self.runtime.root), "--dry-run", *argv])
        with (
            unittest.mock.patch.object(dlux_release_source, "obtain",
                                       side_effect=self.source.obtain) as obtain,
            unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"),
        ):
            return run_dlux_update(args, []), obtain

    def test_a_quarantined_release_is_refused_unless_retried(self):
        self.assertEqual(self._run(["--version", "1.9.0"])[0], 1)
        self.assertEqual(self._run(["--version", "1.9.0", "--retry-quarantined"])[0], 0)

    def test_the_unpacked_copy_is_removed(self):
        unpacked = []
        obtain = self.source.obtain

        def keep(*args, **kwargs):
            found = obtain(*args, **kwargs)
            unpacked.append(found[1])
            return found

        self.source.obtain = keep
        self.assertEqual(self._run(["--version", "1.8.0"])[0], 0)
        self.assertEqual(len(unpacked), 1)
        self.assertFalse(unpacked[0].exists())

    def test_an_unpinned_dry_run_skips_it(self):
        code, obtain = self._run([])
        self.assertEqual(code, 0)
        self.assertEqual(obtain.call_args.kwargs["exclude"], ["1.9.0"])

    def test_it_is_refused_while_an_update_runs(self):
        with self.runtime.package_operation_lock():
            code, obtain = self._run(["--version", "1.8.0"])
        self.assertEqual(code, 1)
        obtain.assert_not_called()

        self.assertEqual(self._run(["--version", "1.8.0"])[0], 0)
