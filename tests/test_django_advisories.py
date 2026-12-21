import subprocess
import sys
import unittest
from unittest.mock import patch

from composer import django_advisories as advisories
from composer.checkup import OK, WARN
from composer.launcher import DockerComposeLauncher


class AssessTests(unittest.TestCase):
    def test_every_supported_series(self):
        for (major, minor), fixed in advisories.FIXED_IN.items():
            target = f"{major}.{minor}.{fixed}"
            with self.subTest(target):
                self.assertEqual(advisories.assess(target), (advisories.CURRENT, target))
                self.assertEqual(advisories.assess(f"{major}.{minor}.{fixed + 3}"), (advisories.CURRENT, target))
                self.assertEqual(advisories.assess(f"{major}.{minor}.{fixed - 1}"), (advisories.BEHIND, target))
                self.assertEqual(advisories.assess(f"{major}.{minor}"), (advisories.BEHIND, target))
                self.assertEqual(advisories.assess(f"{major}.{minor}rc1"), (advisories.BEHIND, target))

    def test_a_series_without_fixes_any_more_names_the_oldest_supported_one(self):
        for version in ("5.1.15", "4.2.30", "3.2"):
            state, target = advisories.assess(version)
            self.assertEqual(state, advisories.ENDED)
            self.assertTrue(target.startswith("5.2."))

    def test_a_series_newer_than_the_list_is_not_accused(self):
        self.assertEqual(advisories.assess("6.2.0"), (advisories.CURRENT, ""))
        self.assertEqual(advisories.assess("2028.1"), (advisories.CURRENT, ""))

    def test_what_is_not_a_version_is_not_judged(self):
        for version in ("", "unknown", "5", "5.2.x"):
            self.assertIsNone(advisories.assess(version))

    def test_the_script_answers_with_and_without_django(self):
        for prefix in ("", "import sys; sys.modules['django'] = None\n"):
            out = subprocess.run([sys.executable, "-c", prefix + advisories.VERSION_SCRIPT], capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)


class CheckTests(unittest.TestCase):
    def finding(self, output):
        launcher = DockerComposeLauncher()
        launcher.services = ["web"]
        with patch.object(launcher, "_python_in_image", return_value=output):
            return launcher._check_django_advisories()

    def test_an_image_with_open_holes(self):
        found = self.finding("5.2.8\n")
        self.assertEqual(found["level"], WARN)
        self.assertIn("5.2.8", found["message"])
        self.assertIn("5.2.20", found["fix"])
        self.assertIn("rebuild", found["fix"].lower())

    def test_a_series_that_ended(self):
        found = self.finding("5.1.15\n")
        self.assertEqual(found["level"], WARN)
        self.assertIn("no longer gets security fixes", found["message"])

    def test_a_current_image(self):
        self.assertEqual(self.finding("noise on the first line\n6.0.11\n")["level"], OK)

    def test_an_image_without_django_or_that_cannot_be_read(self):
        for output in (None, "", "\n"):
            self.assertIsNone(self.finding(output))


if __name__ == "__main__":
    unittest.main()
