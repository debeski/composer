import unittest
from pathlib import Path

from composer import yaml_faults

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class FaultTests(unittest.TestCase):
    def test_a_key_given_twice_and_a_tab(self):
        for text, line, word in (
            ("a:\n  b: 1\n  c: 2\n  b: 3\n", 4, "'b'"),
            ("a:\n  - b: 1\n    b: 2\n", 3, "'b'"),
            ("services:\n  web:\n    image: x\n  'web':\n    image: y\n", 4, "'web'"),
            ("a:\n\tb: 1\n", 2, "tab"),
            ("a: |\n  b: 1\n  b: 1\na: 2\n", 4, "'a'"),
        ):
            with self.subTest(text):
                (found,) = yaml_faults.find(text)
                self.assertEqual(found[0], line)
                self.assertIn(word, found[1])

    def test_what_yaml_allows(self):
        for text in (
            "a:\n  - b: 1\n  - b: 2\nc:\n  b: 1\n",
            "a: |\n  b: 1\n  b: 1\nd: >-\n   b: 1\n   b: 1\n",
            "a: \"one\n  b: 1\n  b: 2\"\nc: {b: 1,\n  d: 1}\ne: [1,\n\t2]\n",
            "a: 1\n---\na: 2\n",
            "# a: 1\n\t# tab before a comment\na: 'it''s: a: b'\nurl: http://x:80\n",
            "x:\n  <<: *a\n  <<: *b\n",
            "a:\r\n  b: 1\r\nc:\r\n  b: 1\r\n",
        ):
            with self.subTest(text):
                self.assertEqual(yaml_faults.find(text), [])

    def test_the_stacks_of_the_other_tests_have_none(self):
        files = list(FIXTURES.rglob("compose*.yml"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(str(path)):
                self.assertEqual(yaml_faults.find(path.read_text(encoding="utf-8")), [])


if __name__ == "__main__":
    unittest.main()
