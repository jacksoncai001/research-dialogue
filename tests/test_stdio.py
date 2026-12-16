import os
import sys
import tempfile
import unittest
from pathlib import Path

from anyio import fail_after
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_papers import _write_text_pdf


class StdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_imports_and_reuses_a_pdf_in_a_chinese_workspace(self):
        source = Path(__file__).resolve().parents[1] / "src"
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-B", "-m", "research_dialogue.server"],
            env={"PYTHONUTF8": "1", "PYTHONPATH": os.fspath(source)},
        )
        with tempfile.TemporaryDirectory(prefix="调研 验证 ") as directory:
            root = Path(directory)
            _write_text_pdf(root / "手动补充.pdf")
            with fail_after(35):
                async with stdio_client(parameters) as (incoming, outgoing):
                    async with ClientSession(incoming, outgoing) as session:
                        await session.initialize()
                        names = {tool.name for tool in (await session.list_tools()).tools}
                        self.assertIn("research_sync_pdfs", names)
                        first = await session.call_tool("research_open", {"workspace": directory, "topic": "本地证据"})
                        self.assertFalse(first.isError, first.content)
                        result = await session.call_tool("research_sync_pdfs", {"workspace": directory})
                        self.assertFalse(result.isError, result.content)
                        data = result.structuredContent
                        self.assertEqual(data["conversion_issues"], [])
                        self.assertEqual(data["imported"][0]["filename"], "手动补充.pdf")
                        self.assertTrue((root / data["imported"][0]["markdown"]).is_file())
                        hits = await session.call_tool("research_search_pdfs", {"workspace": directory, "query": "heat transfer"})
                        self.assertEqual(hits.structuredContent["result"][0]["locator"], "PDF page 1")
                        cached = await session.call_tool("research_sync_pdfs", {"workspace": directory})
                        self.assertEqual(cached.structuredContent["imported"], [])
