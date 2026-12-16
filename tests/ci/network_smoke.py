"""Exercise live academic providers separately from offline regression tests."""

import tempfile
import unittest
from pathlib import Path

from research_dialogue import server
from research_dialogue.workspace import Workspace


class NetworkSmokeTests(unittest.TestCase):
    def test_public_indexes(self):
        with tempfile.TemporaryDirectory() as directory:
            server.research_open(directory, "Academic search")
            result = server.research_find_papers(directory, "heat transfer", limit=6)
            self.assertEqual(result["failures"], [])
            providers = {item["provider"] for item in result["papers"] if item["title"] and item["doi"]}
            self.assertTrue({"Crossref", "DataCite"} <= providers, providers)

    def test_open_pdf_and_markitdown(self):
        with tempfile.TemporaryDirectory() as directory:
            server.research_open(directory, "Open access paper")
            paper = server.Paper(
                title="Attention Is All You Need",
                doi="10.48550/arXiv.1706.03762",
                url="https://arxiv.org/abs/1706.03762",
            )
            result = server.research_acquire(directory, [paper])
            state = Workspace(directory).read()
            self.assertEqual(result["conversion_issues"], [])
            self.assertEqual(result["pending_papers"], [], state["batches"][-1]["papers"])
            self.assertEqual(len(result["imported"]), 1)
            record = state["pdfs"][result["imported"][0]["id"]]
            self.assertEqual(record["parser"], "markitdown")
            self.assertTrue((Path(directory) / record["filename"]).is_file())
            markdown = (Path(directory) / record["markdown"]).read_text("utf-8")
            self.assertIn("attention", markdown.casefold())
            hits = server.research_search_pdfs(directory, "Transformer")
            self.assertTrue(any(hit["locator"] for hit in hits))


if __name__ == "__main__":
    unittest.main(verbosity=2)
