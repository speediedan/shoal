"""The protocol skill stays one page: eleven rules (docs/decisions.md), and the brief adds no second copy of them."""

import selftest_env  # noqa: F401
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(ROOT, "plugins", "shoal-skills", "skills", "shoal-protocol")
MAX_RULES_BYTES = 3700  # the rules' section today is about 3.1 KB: a new rule replaces or joins one, it is not appended


def rules() -> str:
    with open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8") as fh:
        return fh.read().split("## The eleven rules", 1)[1].split("\n## ", 1)[0]


class ProtocolCore(unittest.TestCase):
    def test_eleven_rules_on_one_page(self):
        text = rules()
        self.assertEqual([int(n) for n in re.findall(r"^(\d+)\. \*\*", text, re.M)], list(range(1, 12)))
        self.assertLess(len(text.encode()), MAX_RULES_BYTES, "the core grew: see docs/decisions.md, 'The protocol is eleven rules'")

    def test_every_reference_named_exists_and_is_listed(self):
        with open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8") as fh:
            listed = set(re.findall(r"`references/([a-z-]+\.md)`", fh.read()))
        self.assertEqual(listed, set(os.listdir(os.path.join(SKILL, "references"))))


if __name__ == "__main__":
    unittest.main()
