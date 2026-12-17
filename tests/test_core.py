import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from core import authenticate, is_duplicate, merge_task, token_hash, validate_report


def report(**kw):
    base = {"task_id": "form-friday", "title": "繳交測試表單",
            "deadline": "2026-12-18", "status": "doing",
            "progress": "已填一半", "next": "明天送出", "blocker": "",
            "sources": ["email:alpha"]}
    base.update(kw)
    return validate_report(base)


class TestCore(unittest.TestCase):
    def test_two_agents_one_task_sources_unioned(self):
        t1 = merge_task(None, report(), "alpha", "2026-12-16T00:00:00+00:00")
        t2 = merge_task(t1, report(sources=["chat:dot"], progress="已送出",
                                   status="done"),
                        "dot", "2026-12-16T01:00:00+00:00")
        self.assertEqual(t2["task_id"], "form-friday")
        self.assertEqual(sorted(t2["sources"]), ["chat:dot", "email:alpha"])
        self.assertEqual(t2["status"], "done")
        self.assertEqual(t2["version"], 2)

    def test_earliest_deadline_wins(self):
        t1 = merge_task(None, report(), "alpha", "t")
        t2 = merge_task(t1, report(deadline="2026-12-25"), "dot", "t")
        self.assertEqual(t2["deadline"], "2026-12-18")

    def test_duplicate_repeat_is_deduped(self):
        last = merge_task(None, report(), "alpha", "t")
        self.assertTrue(is_duplicate(last, merge_task(last, report(), "alpha", "u")))
        self.assertFalse(is_duplicate(last, merge_task(last, report(), "dot", "u")))
        earlier = report(deadline="2026-12-17")
        self.assertFalse(is_duplicate(last, merge_task(last, earlier, "alpha", "u")))

    def test_deadline_timezone(self):
        a = report(deadline="2026-12-18T00:30:00+08:00")
        b = report(deadline="2026-12-17T20:00:00+00:00")
        self.assertEqual(merge_task(a, b, "a", "t")["deadline"], a["deadline"])
        for invalid in ["tomorrow", "2026-02-29", "2026-12-17T20:00"]:
            with self.assertRaises(ValueError):
                report(deadline=invalid)

    def test_auth_by_hash_only(self):
        hashes = {"alpha": token_hash("secret-a"), "dot": token_hash("secret-b")}
        self.assertEqual(authenticate("secret-b", hashes), "dot")
        self.assertIsNone(authenticate("wrong", hashes))
        self.assertIsNone(authenticate(None, hashes))

    def test_validation_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            report(status="whatever")
        with self.assertRaises(ValueError):
            report(task_id="bad id!")


if __name__ == "__main__":
    unittest.main()
