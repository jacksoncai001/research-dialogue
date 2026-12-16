import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from research_dialogue import papers


def _write_text_pdf(path: Path) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 14 Tf 72 720 Td (Microchannel heat transfer.) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_metadata({"/Title": "Microchannel test paper", "/DOI": "10.1234/test"})
    writer.write(path)


class PaperTests(unittest.TestCase):
    def test_tunnel_addresses_are_limited_to_known_academic_origins(self):
        with patch.object(papers.socket, "getaddrinfo", return_value=[(None, None, None, "", ("198.18.0.15", 443))]):
            self.assertEqual(papers._public_addresses("arxiv.org"), ["198.18.0.15"])
            with self.assertRaisesRegex(ValueError, "non-public"):
                papers._public_addresses("unrelated.example")

    def test_actual_markitdown_import_preserves_pdf_and_page_locator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / ".research-dialogue"
            source = root / "uploaded.pdf"
            _write_text_pdf(source)
            original = source.read_bytes()
            (root / "duplicate.PDF").write_bytes(original)
            (root / "nested").mkdir()
            (root / "nested" / "ignored.pdf").write_bytes(b"not a PDF")

            records, failures = papers.import_pdfs(root, archive, {})

            self.assertEqual(failures, [])
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["title"], "Microchannel test paper")
            self.assertEqual(record["doi"], "10.1234/test")
            self.assertEqual(record["parser"], "markitdown")
            self.assertIn("Microchannel heat transfer.", record["frontmatter"])
            self.assertTrue((root / record["markdown"]).is_relative_to(archive))
            self.assertIn("Microchannel heat transfer.", (root / record["markdown"]).read_text("utf-8"))
            self.assertEqual(source.read_bytes(), original)
            hits = papers.search_pdfs(root, records, "heat transfer", 2)
            self.assertEqual(hits[0]["locator"], "PDF page 1")
            self.assertEqual(hits[0]["source_id"], record["id"])

            with patch.object(papers, "_convert_markdown", side_effect=AssertionError("cached")):
                cached, failures = papers.import_pdfs(root, archive, {record["id"]: record})
            self.assertEqual(cached, records)
            self.assertEqual(failures, [])

    def test_empty_workspace_does_not_probe_or_start_markitdown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.object(papers, "version", side_effect=AssertionError("no PDFs")),
                patch.object(papers, "_convert_markdown", side_effect=AssertionError("no PDFs")),
            ):
                result = papers.import_pdfs(root, root / "archive", {})
            self.assertEqual(result, ([], []))

    def test_empty_markitdown_output_does_not_become_full_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            writer.write(root / "blank.pdf")

            records, failures = papers.import_pdfs(root, root / "archive", {})

            self.assertEqual(records, [])
            self.assertEqual(failures[0]["filename"], "blank.pdf")
            self.assertIn("MarkItDown", failures[0]["reason"])
            self.assertFalse((root / "archive").exists())

    def test_html_renamed_as_pdf_does_not_become_paper_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fake.pdf").write_bytes(b"<html><p>Not a paper</p></html>")

            records, failures = papers.import_pdfs(root, root / "archive", {})

            self.assertEqual(records, [])
            self.assertIn("PDF header", failures[0]["reason"])

    def test_chinese_search_uses_only_verified_physical_page(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pages.json").write_text(json.dumps({"4": "微通道换热性能取决于流量。"}), "utf-8")
            (root / "document.md").write_text("原始表面粗糙度数据。", "utf-8")
            record = {
                "id": "p-example", "filename": "paper.pdf", "title": "测试论文",
                "pages": "pages.json", "markdown": "document.md",
            }

            page_hit = papers.search_pdfs(root, [record], "换热性能", 1)[0]
            self.assertEqual(page_hit["locator"], "PDF page 4")
            unlocated_hit = papers.search_pdfs(root, [record], "粗糙度", 1)[0]
            self.assertIsNone(unlocated_hit["locator"])
            self.assertEqual(unlocated_hit["basis"], "markitdown")

    def test_public_pdf_download_is_repeatable_and_html_needs_manual(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "example.pdf"
            _write_text_pdf(original)
            candidate = {"open_pdf_url": "https://example.org/paper.pdf"}
            with patch.object(papers, "_fetch", return_value=original.read_bytes()):
                downloaded = papers.download_paper(root, candidate)
                repeated = papers.download_paper(root, candidate)
            self.assertEqual(downloaded, repeated)
            self.assertEqual(downloaded["status"], "downloaded")
            self.assertEqual((root / downloaded["path"]).read_bytes(), original.read_bytes())
            with patch.object(papers, "_fetch", return_value=b"<html>sign in</html>"):
                manual = papers.download_paper(root, candidate)
            self.assertEqual(manual["status"], "needs_manual")
            self.assertIsNone(manual["path"])

    def test_download_rejects_an_explicit_conflicting_doi(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sample = root / "example.pdf"
            _write_text_pdf(sample)
            candidate = {"doi": "10.1234/different", "open_pdf_url": "https://example.org/paper.pdf"}

            with patch.object(papers, "_fetch", return_value=sample.read_bytes()):
                result = papers.download_paper(root, candidate)

            self.assertEqual(result["status"], "needs_manual")
            self.assertIn("DOI", result["reason"])
            self.assertEqual(list(root.iterdir()), [sample])

    def test_download_without_doi_confirms_requested_title_from_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sample = root / "example.pdf"
            _write_text_pdf(sample)
            candidate = {"open_pdf_url": "https://example.org/paper.pdf"}

            with patch.object(papers, "_fetch", return_value=sample.read_bytes()):
                mismatch = papers.download_paper(root, {**candidate, "title": "Battery recycling"})
                matched = papers.download_paper(root, {**candidate, "title": "Microchannel heat transfer"})

            self.assertEqual(mismatch["status"], "needs_manual")
            self.assertIn("title", mismatch["reason"])
            self.assertEqual(matched["status"], "downloaded")

    def test_private_address_and_embedded_credentials_are_rejected(self):
        private_address = (None, None, None, None, ("127.0.0.1", 443))
        with patch.object(papers.socket, "getaddrinfo", return_value=[private_address]):
            with self.assertRaisesRegex(papers._FetchError, "non-public"):
                papers._fetch("https://example.org/a.pdf", accept="application/pdf", maximum=1024)
        with patch.object(papers.socket, "getaddrinfo", side_effect=AssertionError("URL rejected first")):
            with self.assertRaisesRegex(papers._FetchError, "public HTTPS"):
                papers._fetch("https://user:secret@example.org/a.pdf", accept="application/pdf", maximum=1024)

    def test_redirect_target_is_validated_before_it_is_contacted(self):
        public = [(None, None, None, None, ("93.184.216.34", 443))]
        private = [(None, None, None, None, ("127.0.0.1", 443))]
        connection = MagicMock()
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 302
        response.getheader.return_value = "https://localhost/secret"
        with (
            patch.object(papers.socket, "getaddrinfo", side_effect=[public, private]),
            patch.object(papers, "_PublicHTTPSConnection", return_value=connection) as factory,
        ):
            with self.assertRaisesRegex(papers._FetchError, "non-public"):
                papers._fetch("https://example.org/paper", accept="application/pdf", maximum=1024)
        self.assertEqual(factory.call_count, 1)

    def test_indexes_run_concurrently_with_stable_order_and_doi_merge(self):
        # Neither provider can return until the other request has started.
        rendezvous = threading.Barrier(2, timeout=3)

        def query(endpoint, parameters, **kwargs):
            rendezvous.wait()
            if "crossref.org" in endpoint:
                return {"message": {"items": [
                    {"title": ["First"], "DOI": "10.1234/first"},
                    {"title": ["Third"], "DOI": "10.1234/third"},
                ]}}
            return {"data": [
                {"attributes": {"titles": [{"title": "Second"}], "doi": "10.1234/second"}},
                {"attributes": {
                    "titles": [{"title": "First"}], "doi": "10.1234/FIRST",
                    "descriptions": [{"descriptionType": "Abstract", "description": "A useful abstract."}],
                }},
            ]}

        with patch.object(papers, "_query_json", side_effect=query):
            response = papers.discover_papers("heat storage", 6)
        self.assertEqual(response["failures"], [])
        self.assertEqual([item["title"] for item in response["papers"]], ["First", "Second", "Third"])
        self.assertEqual(response["papers"][0]["abstract"], "A useful abstract.")

    def test_quick_search_preserves_the_available_index_when_the_other_stalls(self):
        release = threading.Event()
        finished = threading.Event()
        deadlines = {}

        def fetch(url, *, deadline, **kwargs):
            if "crossref.org" in url:
                deadlines["Crossref"] = deadline
                release.wait(timeout=4)
                finished.set()
                return b'{"message":{"items":[]}}'
            deadlines["DataCite"] = deadline
            return b'{"data":[{"attributes":{"titles":[{"title":"Heat"}],"doi":"10.1234/heat"}}]}'

        try:
            with patch.object(papers, "_QUICK_INDEX_TIMEOUT", 0.4), patch.object(papers, "_fetch", side_effect=fetch):
                response = papers.discover_papers("heat", quick=True)
            self.assertFalse(finished.is_set())
            self.assertEqual(deadlines["Crossref"], deadlines["DataCite"])
            self.assertEqual([item["provider"] for item in response["papers"]], ["DataCite"])
            self.assertEqual([item["provider"] for item in response["failures"]], ["Crossref"])
            self.assertIn("timed out", response["failures"][0]["reason"])
        finally:
            release.set()
        self.assertTrue(finished.wait(timeout=2))

    def test_expired_index_request_stops_before_contacting_provider(self):
        with patch.object(papers, "_public_addresses", side_effect=AssertionError("expired")):
            with self.assertRaisesRegex(papers._FetchError, "timed out"):
                papers._query_json("https://api.crossref.org/works", {}, deadline=0)

    def test_scholarly_search_recovers_from_one_provider_failure(self):
        result = {"data": [{"attributes": {
            "titles": [{"title": "Open study on microchannels"}], "doi": "10.1234/test",
            "rightsList": [{"rightsUri": "https://creativecommons.org/licenses/by/4.0/"}],
            "contentUrl": ["https://example.org/study.pdf"],
        }}]}

        def query(endpoint, parameters, **kwargs):
            if "crossref.org" in endpoint:
                raise papers._FetchError("timed out")
            return result

        with patch.object(papers, "_query_json", side_effect=query):
            response = papers.discover_papers("microchannels", 2)
        self.assertEqual(response["failures"], [{"provider": "Crossref", "reason": "timed out"}])
        self.assertEqual(response["papers"][0]["provider"], "DataCite")
        self.assertEqual(response["papers"][0]["open_pdf_url"], "https://example.org/study.pdf")
