import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ci.compare_runs import compare
from research_dialogue.workspace import ARCHIVE


class CompareRunsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="PRIVATE # ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_data(self, label, question, answer, start="2026-01-01T00:00:00+00:00", **extra):
        root = self.root / label
        (root / ARCHIVE).mkdir(parents=True)
        state = {
            "events": [
                {"kind": "question", "detail": f"待回答 · {question}", "time": start},
                {"kind": "web", "detail": "PRIVATE"},
                {"kind": "answer", "detail": f"已回答 · {question}", "time": "2026-01-01T00:00:05+00:00"},
                {"kind": "web", "detail": "PRIVATE"},
                {"kind": "answer", "detail": f"已回答 · {question}", "time": "2026-01-01T00:00:10+00:00"},
            ],
            "answers": [{"question": question, "answer": answer, "evidence_ids": ["web-1"], **extra}],
            "web": {"web-1": {"finding": "只测了静置冷却。", "basis": "abstract"}},
        }
        with closing(sqlite3.connect(root / ARCHIVE / ".state.sqlite3")) as db:
            db.execute("CREATE TABLE workspace(id INTEGER, state TEXT)")
            db.execute("INSERT INTO workspace VALUES(1, ?)", (json.dumps(state),))
            db.commit()
        return root

    def test_only_first_answer_window_is_counted_and_inputs_stay_unchanged(self):
        q = "PRIVATE · 能多出多少水？"
        old = self.run_data("old", q, "一定能多出5升水。")
        new = self.run_data("new", q, "无法确定。\n来源：[PRIVATE](https://example.org)", "invalid")
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        result = compare(old, new)
        self.assertEqual(before, snapshot())
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertEqual(result["matched"], 1)
        pair = result["pairs"][0]
        self.assertEqual((pair["old"]["seconds"], pair["old"]["web_events"]), (5, 1))
        self.assertIn("unsupported_number", pair["old"]["issues"])
        self.assertIsNone(pair["new"]["seconds"])
        self.assertEqual(pair["new"]["issues"], [])
        self.assertLess(pair["new"]["body_char_count"], pair["new"]["char_count"])

    def test_check_final_text_when_available_without_exposing_it(self):
        old = self.run_data("old", "能多出多少水？", "无法确定。")
        new = self.run_data("new", "能多出多少水？", "无法确定。",
                            displayed_answer="PRIVATE 一定能多出5升水。", display_status="changed")
        result = compare(old, new)
        self.assertEqual(result["displayed"], {"old": 0, "new": 1})
        pair, = result["pairs"]
        self.assertIsNone(pair["old"]["display_matches_reply"])
        self.assertFalse(pair["new"]["display_matches_reply"])
        self.assertIn("unsupported_number", pair["new"]["issues"])
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_punctuation_difference_is_not_a_match(self):
        result = compare(self.run_data("old", "为什么？", "答。"), self.run_data("new", "为什么", "答。"))
        self.assertEqual(result["matched"], 0)
        self.assertFalse(result["pairs"])
        self.assertIn("No identical", result["notice"])

    def test_quote_style_match_must_be_explicit_and_preserve_signs(self):
        old = self.run_data("old", '“熔化”是什么意思？', "冰变成水。")
        new = self.run_data("new", '"熔化"是什么意思？', "冰吸热变成水。")
        self.assertEqual(compare(old, new)["matched"], 0)
        self.assertEqual(compare(old, new, ignore_quote_style=True)["matched"], 1)
        changed = self.run_data("other", '"熔化"是什么意思', "冰变成水。")
        self.assertEqual(compare(old, changed, ignore_quote_style=True)["matched"], 0)
        self.assertNotIn("熔化", str(compare(old, new, ignore_quote_style=True)))
