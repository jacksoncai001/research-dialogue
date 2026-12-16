import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from research_dialogue import papers, server
from research_dialogue.workspace import Workspace
from test_papers import _write_text_pdf


class ResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="多轮调研 ")
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.path = Path(tmp.name) / "文献.pdf"
        server.research_open(self.directory, "版本和交接")

    def test_replacement_and_deletion_do_not_return_stale_pages(self):
        _write_text_pdf(self.path)
        original = server.research_sync_pdfs(self.directory)["imported"][0]
        workspace = Workspace(self.directory)
        with workspace.edit() as state:
            state.pop("active_pdf_ids", None)  # Project saved before 0.1.3.

        writer = PdfWriter(clone_from=self.path)
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 14 Tf 72 720 Td (Optical spectroscopy.) Tj ET")
        writer.pages[0][NameObject("/Contents")] = writer._add_object(stream)
        writer.add_metadata({"/Title": "Optical spectroscopy", "/DOI": "10.1234/optical"})
        writer.write(self.path)
        writer.close()
        self.assertEqual(server.research_search_pdfs(self.directory, "Microchannel"), [])
        current = server.research_sync_pdfs(self.directory)["imported"][0]
        self.assertNotEqual(original["id"], current["id"])
        self.assertEqual(server.research_search_pdfs(self.directory, "Microchannel"), [])
        self.assertEqual(server.research_search_pdfs(self.directory, "spectroscopy")[0]["source_id"], current["id"])
        self.assertEqual([item["id"] for item in server.research_history(self.directory)["local_pdfs"]], [current["id"]])
        self.assertIn(original["id"], workspace.read()["pdfs"])
        self.path.unlink()
        server.research_sync_pdfs(self.directory)
        self.assertEqual(server.research_search_pdfs(self.directory, "spectroscopy"), [])
        self.assertEqual(server.research_history(self.directory)["local_pdfs"], [])
        server.research_log_web(self.directory, "材料核对", [], "unavailable", "暂时离线")
        with self.assertRaisesRegex(ValueError, "PDF"):
            server.research_record_answers(self.directory, [
                server.Answer(question="换热？", answer="旧结论", evidence_ids=[original["id"]]),
            ])

    def test_unidentified_download_must_confirm_title_even_with_requested_doi(self):
        _write_text_pdf(self.path)
        writer = PdfWriter(clone_from=self.path)
        writer.add_metadata({"/DOI": ""})
        writer.write(self.path)
        writer.close()
        candidate = {"title": "Unrelated optics", "doi": "10.1234/optical", "open_pdf_url": "https://example.org/p.pdf"}
        with patch.object(papers, "_fetch", return_value=self.path.read_bytes()):
            result = papers.download_paper(self.path.parent, candidate)
        self.assertEqual(result["status"], "needs_manual")
        self.assertEqual(list(self.path.parent.glob("*.pdf")), [self.path])

    def test_resuming_a_paraphrased_answer_resolves_only_the_selected_question(self):
        first = "我应该先用水还是加石蜡？"
        second = "需要多少时间？"
        opened = server.research_open(self.directory, questions=[first, second])
        task = opened["pending_question_items"][0]
        self.assertEqual(task["question"], first)
        resumed = server.research_history(self.directory)
        self.assertEqual(resumed["pending_question_items"][0], task)
        server.research_log_web(self.directory, "研究", [], "unavailable", "暂时离线")
        answer = server.Answer(question="优先用水吗？", question_id=task["id"], answer="先测纯水作对照。")
        for _ in range(2):
            saved = server.research_record_answers(self.directory, [answer])
            self.assertEqual(saved["pending_questions"], [second])
        history = server.research_history(self.directory)
        self.assertEqual([a["question"] for a in history["answers"]], [first])
        with self.assertRaisesRegex(ValueError, "question ID"):
            server.research_record_answers(self.directory, [answer.model_copy(update={"question_id": "q-unknown"})])

    def test_second_batch_needs_new_external_evidence_before_formal_questions(self):
        with patch.object(papers, "download_paper", return_value={"status": "needs_manual"}):
            for title in ("A paper", "Another paper"):
                server.research_acquire(self.directory, [server.Paper(title=title)])
                server.research_sync_pdfs(self.directory, finish_batch=True)
        for status in ("unavailable", "no_increment"):
            step = server.research_log_web(self.directory, "检索", [], status, "没有新证据")
            self.assertEqual(step["next_action"], "search_then_inquire")
            with self.assertRaisesRegex(ValueError, "fresh"):
                server.research_open_inquiry(self.directory, ["更关心什么？"])
        saved = server.research_record_answers(self.directory, [
            server.Answer(question="目前能判断什么？", answer="可先记录用水量，外部资料待查。"),
        ])
        self.assertEqual(saved["next_action"], "search_then_inquire")
        finding = server.WebFinding(title="外部研究", url="https://example.org/study", finding="取水流量会影响结果。")
        step = server.research_log_web(self.directory, "取水", [finding])
        self.assertEqual(step["next_action"], "inquiry_required")
        server.research_open_inquiry(self.directory, ["你更关心连续取水还是间歇取水？"])
        inquiry = Workspace(self.directory).read()["inquiries"][-1]
        self.assertEqual(inquiry["evidence_ids"], step["evidence_ids"])
