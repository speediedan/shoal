#!/usr/bin/env python3
"""`next` marks all unread mail read, so it hides none of it (found 2026-12-17: a role with seven unread messages was shown
five; a lead's request was one of the two left out, marked read and never seen, and a GPU stood idle until another seat asked).
Covers worker.mail_lines; selftest_h4.sh covers the request that stays listed, through the CLI, until it is answered."""

import selftest_env  # noqa: F401
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shoal"))
import worker  # noqa: E402


def msg(i, by="peer", text=None, **k):
    return {"id": f"id{i:02d}", "ts": f"2026-01-01T00:{i:02d}:00Z", "by": by, "to": "r", "kind": "info",
            "text": text or f"text-{i:02d}", **k}


class MailLines(unittest.TestCase):
    def test_every_message_has_a_line(self):
        out = worker.mail_lines([msg(i) for i in range(7)], set(), "r")
        self.assertEqual(len(out), 7)
        for i in range(7):
            self.assertIn(f"text-{i:02d}", out[i])

    def test_an_older_request_prints_in_full_with_its_id(self):
        long = "ORDER " + "word " * 200 + "END-OF-ORDER"
        mail = [msg(0, text=long, kind="request", ack=True)] + [msg(i, text="x" * 400) for i in range(1, 9)]
        out = worker.mail_lines(mail, {"id00"}, "r")
        self.assertIn("END-OF-ORDER (NEEDS AN ACK: `msg --re id00`)", out[0])
        self.assertLess(len(out[1]), 220)      # an older info: one short line that says it is cut and how to find it
        self.assertIn("(cut; id id01)", out[1])
        self.assertGreater(len(out[-1]), 300)  # one of the newest five

    def test_a_long_backlog_is_counted_never_dropped_in_silence(self):
        mail = [msg(0, by="user", text="MAINTAINER " * 50), msg(1, kind="request", ack=True)] + [msg(i) for i in range(2, 50)]
        out = worker.mail_lines(mail, {"id01"}, "r")
        self.assertIn("18 older message(s) NOT listed here", out[0])
        self.assertEqual(len(out), 1 + 2 + worker.MAIL_LINES)
        self.assertIn(("MAINTAINER " * 50).strip(), out[1])
        self.assertIn("id01", out[2])

    def test_the_maintainers_answer_lines_follow_their_message(self):
        out = worker.mail_lines([msg(0, by="user"), msg(1)], set(), "r", lambda m: ["  names ask 1"])
        self.assertEqual(out[1], "  names ask 1")
        self.assertEqual(len(out), 3)


if __name__ == "__main__":
    unittest.main()
