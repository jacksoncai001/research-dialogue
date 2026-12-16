import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from research_dialogue import papers, server
from research_dialogue.workspace import Workspace
from test_papers import _write_text_pdf


class TurnTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="简短回复 ")
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.root = Path(tmp.name)
        self.question = "这个实验说明什么？请用两句话说清楚。"

    def initial(self):
        return server.research_open(self.directory, "通俗解释", questions=[self.question])

    def lookup(self):
        finding = server.WebFinding(
            title="Test results", url="https://example.org/paper",
            finding="样机在实验条件下放水时间较长。", basis="abstract",
        )
        return server.research_log_web(self.directory, "放水", [finding])["evidence_ids"]

    def test_open_combines_intake_and_sync_and_followup_is_local(self):
        with patch.object(papers, "_fetch", side_effect=AssertionError("open must remain local")):
            view = self.initial()
            self.assertTrue(view["pdfs_synced"])
            self.assertEqual(view["search_policy"], "first_lookup")
            self.assertEqual(view["pending_questions"], [self.question])
            ids = self.lookup()
            server.research_record_answers(self.directory, [server.Answer(
                question=self.question, answer="实验里热水用得久一些。你家未必一样。", evidence_ids=ids,
            )])
            followup = server.research_open(self.directory, questions=["那我家也一样吗？"])
            self.assertEqual(followup["search_policy"], "reuse_first")
            self.assertEqual(followup["recent_answers"][0]["question"], self.question)
            self.assertEqual(followup["recent_sources"][0]["id"], ids[0])
            self.assertEqual(followup["recent_sources"][0]["basis"], "abstract")
            self.assertEqual(len(Workspace(self.root).read()["searches"]), 1)

    def test_failed_lookup_or_mandatory_inquiry_never_uses_shortcut(self):
        self.initial()
        server.research_log_web(self.directory, "检索", [], "unavailable", "离线")
        self.assertEqual(server.research_open(self.directory, prepare=True)["search_policy"], "first_lookup")
        self.lookup()
        for title in ("One", "Two"):
            server.research_acquire(self.directory, [server.Paper(title=title)])
            server.research_sync_pdfs(self.directory, finish_batch=True)
        view = server.research_open(self.directory, prepare=True)
        self.assertEqual(view["next_action"], "search_then_inquire")
        self.assertEqual(view["search_policy"], "new_evidence_required")

    def test_reuse_excludes_missing_pdf_and_its_old_answer(self):
        file = self.root / "材料.pdf"
        _write_text_pdf(file)
        view = self.initial()
        paper = view["imported"][0]["id"]
        self.lookup()
        result = server.research_record_answers(self.directory, [server.Answer(
            question=self.question, answer="文中研究了微通道换热。", evidence_ids=[paper],
            evidence_locators={paper: "PDF 第1页"},
        )])
        self.assertNotIn("unverified_pdf_page", result["answer_reviews"][0]["issues"])
        before = server.research_open(self.directory, prepare=True)
        self.assertIn(paper, [s["id"] for s in before["recent_sources"]])
        file.unlink()
        after = server.research_open(self.directory, questions=["还能用吗？"])
        self.assertEqual(after["recent_answers"], [])
        self.assertNotIn(paper, str(after["recent_sources"]))
        self.assertIn(paper, str(server.research_history(self.directory)["answers"]))

    def test_pdf_page_reference_must_resolve_in_the_current_page_cache(self):
        _write_text_pdf(self.root / "文献.pdf")
        task = self.initial()
        paper = task["imported"][0]["id"]
        self.lookup()
        item = server.Answer(question=self.question, answer="实测放出了60升。", evidence_ids=[paper],
                             evidence_locators={paper: "PDF page 88"})
        saved = server.research_record_answers(self.directory, [item])
        self.assertIn("unverified_pdf_page", saved["answer_reviews"][0]["issues"])
        self.assertIn("unsupported_number", saved["answer_reviews"][0]["issues"])
        self.assertEqual(server.research_open(self.directory, prepare=True)["recent_answers"], [])

    def test_quality_feedback_revises_same_answer_without_inflating_count(self):
        task = self.initial()["pending_question_items"][0]
        ids = self.lookup()
        item = server.Answer(question="测试", question_id=task["id"], answer="放水时间更长。多出一倍。我家一定能多放出80升热水。", evidence_ids=ids)
        result = server.research_record_answers(self.directory, [item])
        report = result["answer_reviews"][0]
        self.assertIn("too_many_sentences", report["issues"])
        self.assertIn("unsupported_number", report["issues"])
        self.assertIn("review_guidance", result)
        revised = item.model_copy(update={"answer": "样机放水时间更长。你家能多放多少还不确定。"})
        result = server.research_record_answers(self.directory, [revised])
        self.assertEqual(result["answer_reviews"][0]["issues"], [])
        state = Workspace(self.root).read()
        self.assertEqual(len(state["answers"]), 1)
        self.assertEqual(state["answers"][0]["quality"]["sentence_count"], 2)
        self.assertNotIn("too_many_sentences", (self.root / "调研记录" / "历史.md").read_text("utf-8"))
        self.assertFalse(state["pending_questions"])

    def test_quick_paper_lookup_is_explicit(self):
        self.initial()
        with patch.object(papers, "discover_papers", return_value={"papers": []}) as lookup:
            server.research_find_papers(self.directory, "heat", quick=True)
            lookup.assert_called_once_with("heat", 6, quick=True)
