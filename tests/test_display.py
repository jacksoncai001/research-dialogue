"""End-to-end checks for the local DSH receipt and evidence boundaries."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from research_dialogue import server
from research_dialogue.display import record_display
from research_dialogue.workspace import HISTORY, REPORT, Workspace


class DisplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="DSH 入门 ")
        self.addCleanup(directory.cleanup)
        self.root = str(Path(directory.name).resolve())
        self.q = "换一种窗户就一定节能吗？"
        server.research_open(self.root, "窗户", questions=[self.q])
        self.ws = Workspace(self.root)
        self.source = server.research_log_web(self.root, "窗户", [server.WebFinding(
            title="数值模拟研究", url="https://example.org/test", study_type="experiment",
            finding="在相同条件下模拟耗能降低。", basis="abstract",
        )])["web_evidence"][0]

    def submit(self, body="模拟中耗能降低，实际效果还需要验证。"):
        return server.research_record_answers(self.root, [server.Answer(
            question=self.q, answer=body, evidence_ids=["web-1"], answer_kind="mixed",
        )])

    def payload(self):
        result = self.submit()
        return {"workspace": self.root, "receipt": result["display_receipt"], "text": result["reply_text"]}

    def test_exact_round_trip_via_stdio_is_one_use_and_private(self):
        data = self.payload()
        self.assertIn("模拟研究", data["text"])
        self.assertNotIn(data["receipt"], str(self.ws.read()))
        self.assertNotIn("pending_display", str(server.research_history(self.root)))
        run = subprocess.run(
            [sys.executable, "-B", "-m", "research_dialogue.display"],
            input=json.dumps(data, ensure_ascii=False).encode(), capture_output=True, timeout=10,
        )
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b"", b""))
        with self.assertRaises(ValueError):
            record_display(data)
        state = self.ws.read()
        self.assertNotIn("pending_display", state)
        answer, = state["answers"]
        self.assertEqual(answer["display_status"], "exact")
        self.assertEqual(answer["displayed_answer"], data["text"])
        self.assertEqual(answer["answer_kind"], "mixed")
        self.assertNotIn(data["receipt"], (self.ws.archive / HISTORY).read_text("utf8"))

    def test_source_spacing_does_not_duplicate_history_or_hide_url_changes(self):
        data = self.payload()
        record_display(dict(data, text=data["text"].replace(" [", "[")))
        self.assertEqual(self.ws.read()["answers"][0]["display_status"], "formatting")
        self.assertNotIn("提交稿", (self.ws.archive / HISTORY).read_text("utf8"))
        data = self.payload()
        record_display(dict(data, text=data["text"].replace("org/test", "org/other")))
        self.assertEqual(self.ws.read()["answers"][0]["display_status"], "changed")

    def test_changed_text_is_preserved_separately_and_not_recommended(self):
        data = self.payload()
        data["text"] = "实验测得能耗下降。"
        record_display(data)
        history = (self.ws.archive / HISTORY).read_text("utf8")
        answer, = server.research_history(self.root)["answers"]
        self.assertEqual(answer["display_status"], "changed")
        self.assertIn(answer["answer"], history)
        self.assertIn(data["text"], history)
        self.assertNotIn(data["text"], answer["answer"])
        resumed = server.research_open(self.root, prepare=True)
        self.assertEqual(resumed["recent_answers"], [])
        self.assertEqual(resumed["recent_sources"][0]["study_type"], "simulation")
        self.submit()
        self.assertNotIn("displayed_answer", self.ws.read()["answers"][0])

    def test_wrong_workspace_stale_internal_and_expired_messages_rejected(self):
        data = self.payload()
        current = self.payload()
        missing = Path(self.root) / "unrelated"
        with tempfile.TemporaryDirectory() as folder:
            other = Workspace(folder, "Unrelated")
            for bad in (data, dict(current, text="<think>draft</think>"), dict(current, text=""),
                        dict(current, workspace=folder), dict(current, workspace=str(missing)),
                        dict(current, text=current["receipt"]), dict(current, receipt="x")):
                with self.assertRaises(ValueError):
                    record_display(bad)
            self.assertFalse(missing.exists())
            self.assertEqual(other.read()["answers"], [])
        with patch("research_dialogue.display.time.time", return_value=10**12), self.assertRaises(ValueError):
            record_display(current)
        self.assertNotIn("displayed_answer", self.ws.read()["answers"][0])
        server.research_open(self.root, questions=["新问题"])
        with self.assertRaises(ValueError):
            record_display(current)

    def test_multi_answer_has_no_receipt(self):
        server.research_open(self.root, questions=["另一问"])
        replies = [server.Answer(question=q, answer="只有模拟结果。", evidence_ids=["web-1"])
                   for q in (self.q, "另一问")]
        self.assertNotIn("display_receipt", server.research_record_answers(self.root, replies))

    def test_misclassified_method_stops_bad_draft_and_report(self):
        self.assertEqual(self.source["study_type"], "simulation")
        bad = "实验测得能耗下降。"
        result = self.submit(bad)
        self.assertTrue(result["revise_required"])
        self.assertNotIn("display_receipt", result)
        self.assertEqual(self.ws.read()["answers"], [])
        self.assertEqual(self.ws.read()["pending_questions"], [self.q])
        self.submit()
        server.research_decide_report(self.root, "accept", explicit_request=True)
        check = server.research_write_report(self.root, "窗户", bad, ["web-1"])
        self.assertIn("simulation_as_measurement", check["report_review"]["issues"])
        self.assertFalse((self.ws.archive / REPORT).exists())
        server.research_write_report(self.root, "窗户", "模拟表明能耗可能下降。", ["web-1"])
        self.assertIn("摘要 · 模拟研究", (self.ws.archive / REPORT).read_text("utf8"))
