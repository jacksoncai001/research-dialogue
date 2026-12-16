import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter

from research_dialogue import papers, workflow
from research_dialogue.server import Paper, research_acquire, research_sync_pdfs
from research_dialogue.workspace import Workspace
from test_papers import _write_text_pdf


class MaterialTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="补充资料 ")
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name
        self.root = Path(self.directory)
        self.workspace = Workspace(self.root, "论文核对")
        self.target = Paper(title="Microchannel test paper", doi="10.1234/test")

    def test_invalid_and_misnamed_pdfs_stay_pending_until_verified(self):
        research_acquire(self.directory, [self.target])
        source = self.root / f"{self.target.title}.pdf"
        source.write_text("<html>Sign in</html>", encoding="utf-8")
        invalid = research_sync_pdfs(self.directory)
        self.assertTrue(invalid["conversion_issues"])
        self.assertEqual(invalid["next_action"], "wait_for_pdfs")
        self.assertEqual(invalid["pending_papers"][0]["title"], self.target.title)

        _write_text_pdf(source)
        writer = PdfWriter(clone_from=source)
        writer.metadata = {"/Title": "A different paper"}
        writer.write(source)
        writer.close()
        wrong = research_sync_pdfs(self.directory)
        self.assertEqual(wrong["conversion_issues"], [])
        self.assertEqual(wrong["next_action"], "wait_for_pdfs")
        self.assertFalse(self.workspace.read()["batches"][0]["papers"][0]["received"])

        _write_text_pdf(source)
        with patch.object(papers, "_convert_markdown", side_effect=ValueError("MarkItDown failed")):
            failed = research_sync_pdfs(self.directory)
        self.assertEqual(failed["next_action"], "wait_for_pdfs")
        self.assertEqual(failed["conversion_issues"][0]["reason"], "MarkItDown failed")
        recovered = research_sync_pdfs(self.directory)
        self.assertFalse(recovered["pending_papers"])
        self.assertEqual(self.workspace.read()["batches"][0]["papers"][0]["status"], "converted")

    def test_matched_paper_keeps_real_title_over_word_export_name(self):
        research_acquire(self.directory, [self.target])
        source = self.root / "下载.pdf"
        _write_text_pdf(source)
        writer = PdfWriter(clone_from=source)
        writer.add_metadata({"/Title": "Microsoft Word - draft.docx", "/DOI": self.target.doi})
        writer.write(source)
        writer.close()
        view = research_sync_pdfs(self.directory)
        self.assertEqual(view["imported"][0]["title"], self.target.title)
        research_sync_pdfs(self.directory)
        record = self.workspace.read()["pdfs"][view["imported"][0]["id"]]
        self.assertEqual(record["title"], self.target.title)
        self.assertEqual(record["pdf_title"], "Microsoft Word - draft.docx")

    def test_identity_requires_pdf_content_or_metadata(self):
        expected = {"title": "Microchannel heat transfer", "auto_filename": "paper.pdf"}
        self.assertFalse(workflow._match_paper(expected, {
            "filename": "paper.pdf", "pdf_title": "Battery materials", "frontmatter": "Unrelated",
        }))
        self.assertFalse(workflow._match_paper(expected, {
            "filename": "Microchannel heat transfer.pdf", "title": expected["title"], "pdf_title": None,
        }))
        self.assertTrue(workflow._match_paper(expected, {
            "filename": "arbitrary.pdf", "frontmatter": "Microchannel\nheat transfer. Author et al.",
        }))
        self.assertTrue(workflow._match_paper(expected, {
            "filename": "arbitrary.pdf", "pdf_title": expected["title"],
        }))
        self.assertFalse(workflow._match_paper(self.target.model_dump(), {
            "filename": "arbitrary.pdf", "pdf_title": self.target.title, "doi": "10.1234/wrong",
        }))

    def test_late_first_page_title_and_older_cache_exclude_reference_section(self):
        source = self.root / "collection.pdf"
        _write_text_pdf(source)
        writer = PdfWriter(clone_from=source)
        writer.metadata = {"/Title": "Typesetting template"}
        body = "Long column of text. " * 235
        writer.pages[0]["/Contents"].set_data((
            f"BT /F1 10 Tf 30 450 Td ({body}) Tj ET\n"
            "BT /F1 14 Tf 30 730 Td (Thermal analysis of) Tj 0 -18 Td (layered materials) Tj ET\n"
            "BT /F1 10 Tf 30 70 Td (IV. References) Tj 0 -18 Td ([1] Smith. A different study.) Tj ET"
        ).encode("ascii"))
        writer.write(source)
        writer.close()

        expected = {"title": "Thermal analysis of layered materials"}
        citation = {"title": "A different study"}
        reader = PdfReader(source)
        page = reader.pages[0].extract_text()
        self.assertGreater(page.index("Thermal analysis"), 4000)
        self.assertTrue(papers._matches_pdf_title(reader, reader.metadata, expected["title"]))
        self.assertFalse(papers._matches_pdf_title(reader, reader.metadata, citation["title"]))
        with patch.object(papers, "_convert_markdown", return_value=page):
            records, errors = papers.import_pdfs(self.root, self.workspace.archive, {})
        self.assertFalse(errors)
        self.assertTrue(workflow._match_paper(expected, records[0]))
        self.assertFalse(workflow._match_paper(citation, records[0]))
        legacy = {**records[0], "frontmatter": page[:2400]}
        with patch.object(papers, "_convert_markdown", side_effect=AssertionError("cache must be reused")):
            recovered, errors = papers.import_pdfs(self.root, self.workspace.archive, {legacy["id"]: legacy})
        self.assertFalse(errors)
        self.assertEqual(recovered, records)

    def test_university_tunnel_exception_is_limited_to_exact_host_and_synthetic_range(self):
        with patch.object(papers.socket, "getaddrinfo", return_value=[(None, None, None, "", ("198.18.0.2", 443))]):
            self.assertEqual(papers._public_addresses("ktisis.cut.ac.cy"), ["198.18.0.2"])
            with self.assertRaises(papers._FetchError):
                papers._public_addresses("unrelated.cut.ac.cy")
        with patch.object(papers.socket, "getaddrinfo", return_value=[(None, None, None, "", ("127.0.0.1", 443))]):
            with self.assertRaises(papers._FetchError):
                papers._public_addresses("ktisis.cut.ac.cy")

    def test_new_link_retries_only_unresolved_target_and_preserves_batch(self):
        sample = self.root / "sample.bin"
        _write_text_pdf(sample)
        other = Paper(title="Second paper", doi="10.1234/other")
        first = self.target.model_copy(update={"open_pdf_url": "https://example.org/bad.pdf"})
        better = self.target.model_copy(update={"url": "https://example.org/valid.pdf"})
        with patch.object(papers, "_fetch", side_effect=[b"<html>", sample.read_bytes()]) as fetch:
            original = research_acquire(self.directory, [first, other])
            self.assertEqual(len(original["pending_papers"]), 2)
            research_acquire(self.directory, [first])
            research_acquire(self.directory, [Paper(title="Unrequested", open_pdf_url=better.url)])
            self.assertEqual(fetch.call_count, 1)
            result = research_acquire(self.directory, [better])
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(fetch.call_args.args[0], better.url)
            self.assertEqual([item["title"] for item in result["pending_papers"]], [other.title])
            research_acquire(self.directory, [first, better])
            self.assertEqual(fetch.call_count, 2)
        batches = self.workspace.read()["batches"]
        self.assertEqual(len(batches), 1)
        self.assertEqual([paper["status"] for paper in batches[0]["papers"]], ["converted", "needs_manual"])

    def test_duplicate_links_and_failed_retries_do_not_consume_a_new_batch(self):
        first = Paper(title="Paper without DOI", open_pdf_url="https://example.org/first.pdf")
        second = first.model_copy(update={"open_pdf_url": "https://example.org/second.pdf"})
        with patch.object(papers, "_fetch", return_value=b"<html>") as fetch:
            research_acquire(self.directory, [first])
            research_acquire(self.directory, [second, second])
            result = research_acquire(self.directory, [first])
            self.assertEqual([call.args[0] for call in fetch.call_args_list], [first.open_pdf_url, second.open_pdf_url])
        self.assertEqual(len(self.workspace.read()["batches"]), 1)
        self.assertEqual(result["next_action"], "wait_for_pdfs")
        research_sync_pdfs(self.directory, finish_batch=True)
        self.assertEqual(self.workspace.read()["batches"][0]["status"], "closed")

    def test_alternative_links_survive_interruption_and_close_second_batch_once(self):
        research_acquire(self.directory, [Paper(title="Earlier paper")])
        research_sync_pdfs(self.directory, finish_batch=True)
        links = [
            self.target.model_copy(update={"open_pdf_url": f"https://example.org/{name}.pdf"})
            for name in ("unavailable", "repository")
        ]
        sample = self.root / "fixture.bin"
        _write_text_pdf(sample)
        with patch.object(papers, "_fetch", side_effect=[b"<html>", RuntimeError("interrupted")]):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                research_acquire(self.directory, links)
        self.assertEqual(self.workspace.publish()["next_action"], "resume_acquisition")
        with patch.object(papers, "_fetch", return_value=sample.read_bytes()) as fetch:
            resumed = research_acquire(self.directory, [])
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(fetch.call_args.args[0], links[1].open_pdf_url)
            self.assertEqual(resumed["next_action"], "search_then_inquire")
            self.assertEqual(research_acquire(self.directory, links)["next_action"], "search_then_inquire")
        self.assertEqual(len(self.workspace.read()["batches"]), 2)
        # Giving a known local page a URL does not make it a new outside source.
        repeated = workflow.log_web(self.workspace, "检查论文", [{
            "title": self.target.title, "url": links[1].open_pdf_url,
            "finding": "来自本地文献的原文结果", "basis": "page", "locator": "PDF 第 1 页",
        }], "new", "")
        self.assertEqual(repeated["web_status"], "no_increment")
        self.assertEqual(repeated["next_action"], "search_then_inquire")
        with self.assertRaisesRegex(ValueError, "fresh"):
            workflow.begin_inquiry(self.workspace, ["先看哪种方案？"])
