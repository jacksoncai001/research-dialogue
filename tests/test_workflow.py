import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from research_dialogue import workflow
from research_dialogue.server import Answer, WebFinding, research_history, research_log_web, research_record_answers
from research_dialogue.workspace import HISTORY, PROGRESS, REPORT, Workspace


def paper(title, doi=None):
    return {"title": title, "doi": doi, "url": "https://example.org/paper", "open_pdf_url": None}


def converted(title, filename, digest, doi=None):
    return {
        "id": "p-" + digest, "title": title, "filename": filename,
        "doi": doi, "sha256": hashlib.sha256(b"").hexdigest(), "markdown": f"调研记录/{digest}/document.md",
    }


class ResearchFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="研究 流程 ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = Workspace(self.root, "为什么流量分布不均？")

    def search(self, query, finding="各通道入口压力有差异。"):
        return workflow.log_web(self.workspace, query, [{
            "url": "https://example.org/work", "title": "外部研究", "finding": finding,
            "basis": "page", "locator": "Results",
        }], "new", "")

    def test_automatic_first_and_manual_only_unresolved_then_force_second_inquiry(self):
        self.search("flow distribution")
        first = paper("Automatic paper", "10.1234/auto")
        later = paper("Manual paper", "10.1234/manual")
        auto = converted("Automatic paper", "自动下载.pdf", "a", first["doi"])
        manual = converted("Manual paper", "论文下载.pdf", "b", later["doi"])

        def import_pdfs(root, archive, known):
            return ([entry for entry in (auto, manual) if (root / entry["filename"]).exists()], [])

        def download(root, selected):
            if selected["doi"] == first["doi"]:
                (root / auto["filename"]).touch()
                return {"status": "downloaded", "path": auto["filename"]}
            return {"status": "needs_manual", "path": None}

        with patch.object(workflow.papers, "import_pdfs", side_effect=import_pdfs), patch.object(
            workflow.papers, "download_paper", side_effect=download,
        ) as download_mock:
            first_result = workflow.acquire(self.workspace, [first])
            self.assertEqual(first_result["next_action"], "answer_questions")
            self.search("effect of manifold geometry", "改变歧管形状可以调整入口压差。")
            self.assertTrue(workflow.begin_inquiry(self.workspace, ["你关心哪种冷板？"])["inquiry_opened"])
            workflow.close_inquiry(self.workspace, "并联微通道", "先说明分配机理")
            self.assertFalse(workflow.begin_inquiry(self.workspace, ["第二组问题"])["inquiry_opened"])

            download_result = workflow.acquire(self.workspace, [first, later])
            self.assertEqual(download_result["next_action"], "wait_for_pdfs")
            self.assertEqual([item["title"] for item in download_result["pending_papers"]], [later["title"]])
            notice = download_result["manual_download_message"]
            # Windows runners may give tempfile an 8.3 alias for the workspace path.
            for expected in ("优先", later["title"], later["url"], str(self.root.resolve()), "已下载", "核对全文"):
                self.assertIn(expected, notice)
            self.assertNotIn(first["title"], notice)
            self.assertIn("已下载", (self.workspace.archive / PROGRESS).read_text("utf-8"))
            self.assertEqual(Workspace(self.root).publish()["manual_download_message"], notice)
            self.assertEqual(download_mock.call_count, 2)
            (self.root / manual["filename"]).touch()
            resumed_view = workflow.sync_pdfs(self.workspace)
            self.assertEqual(resumed_view["next_action"], "search_then_inquire")
            self.assertNotIn("manual_download_message", resumed_view)

        resumed = Workspace(self.root)
        self.assertEqual(resumed.publish()["next_action"], "search_then_inquire")
        with self.assertRaisesRegex(ValueError, "fresh"):
            workflow.begin_inquiry(resumed, ["问询须结合新增检索"])
        with self.assertRaisesRegex(ValueError, "focused inquiry"):
            workflow.record_answers(resumed, [], False)
        self.search("limitations of variable manifolds", "出口压降会改变趋势。")
        self.assertEqual(resumed.publish()["next_action"], "inquiry_required")
        workflow.begin_inquiry(resumed, ["更关心温差，还是泵功？"])
        self.assertEqual(Workspace(self.root).publish()["open_questions"], ["更关心温差，还是泵功？"])
        workflow.close_inquiry(resumed, "先关心温差", "用均温性筛选方案")
        self.assertEqual(self.workspace.publish()["scope"], "用均温性筛选方案")
        self.assertFalse(workflow.begin_inquiry(resumed, ["多余问题"])["inquiry_opened"])

    def test_three_material_batches_and_no_quota_in_handoff(self):
        with patch.object(workflow.papers, "import_pdfs", return_value=([], [])), patch.object(
            workflow.papers, "download_paper", return_value={"path": None, "status": "needs_manual"},
        ) as download_mock:
            for title in ("A paper", "B paper", "C paper"):
                workflow.acquire(self.workspace, [paper(title)])
                workflow.sync_pdfs(self.workspace, finish_batch=True)
                if title == "B paper":
                    self.search("new evidence around the missing proof")
                    workflow.begin_inquiry(self.workspace, ["先查方法可以吗？"])
                    workflow.close_inquiry(self.workspace, "可以", "方法")
            outcome = workflow.acquire(self.workspace, [paper("D paper")])
        self.assertEqual(download_mock.call_count, 3)
        self.assertEqual(outcome["acquisition_status"], "closed")
        for path in (PROGRESS, HISTORY):
            content = (self.workspace.archive / path).read_text(encoding="utf-8")
            self.assertNotIn("remaining", content.lower())
            self.assertNotIn("剩余", content)
        self.assertFalse(outcome["pending_papers"])

    def test_report_offer_does_not_repeat_after_resume_or_continued_questions(self):
        evidence = self.search("relevant research")["evidence_ids"]
        items = [{"question": f"问题 {i}", "answer": f"解释 {i}", "evidence_ids": evidence} for i in range(1, 17)]
        self.assertFalse(workflow.record_answers(self.workspace, items[:14], False)["offer_report"])
        self.assertTrue(workflow.record_answers(self.workspace, items[14:15], False)["offer_report"])
        resumed = Workspace(self.root)
        self.assertFalse(resumed.publish()["offer_report"])
        self.assertNotIn("remaining", str(resumed.publish()))
        self.assertFalse(workflow.record_answers(resumed, items[15:], True)["offer_report"])
        self.assertFalse((resumed.archive / REPORT).exists())
        with self.assertRaisesRegex(ValueError, "choice"):
            workflow.write_report(resumed, "调研报告", "研究发现", evidence)
        with self.assertRaisesRegex(ValueError, "Unknown evidence"):
            workflow.record_answers(resumed, [{"question": "来源错误", "answer": "待核", "evidence_ids": ["invented"]}], False)
        workflow.decide_report(resumed, "accept", "用户要求整理", True)
        workflow.write_report(resumed, "调研报告", "研究发现", evidence)
        report = (resumed.archive / REPORT).read_text(encoding="utf-8")
        self.assertIn("https://example.org/work", report)
        self.assertIn("研究发现", report)

    def test_report_early_and_web_duplicate_are_explicit(self):
        evidence = self.search("query one")["evidence_ids"]
        duplicate = self.search("query two")
        self.assertEqual(duplicate["web_status"], "no_increment")
        self.assertEqual(duplicate["evidence_ids"], evidence)
        item = {"question": "怎么理解？", "answer": "入口压差有影响。", "evidence_ids": evidence}
        result = workflow.record_answers(self.workspace, [item], True)
        self.assertTrue(result["offer_report"])
        workflow.decide_report(self.workspace, "accept", "同意", False)
        outcome = workflow.write_report(self.workspace, "解释", "正文", evidence)
        self.assertEqual(outcome["report"], "调研记录/调研报告.md")

    def test_resumed_pending_question_and_fact_answer_during_inquiry(self):
        evidence = self.search("clear finding")["evidence_ids"]
        workflow.begin_inquiry(self.workspace, ["主要想比较什么？"])
        question = "泵功是什么意思？"
        workflow.save_questions(self.workspace, [question])
        resumed = Workspace(self.root)
        self.assertEqual(resumed.publish()["pending_questions"], [question])
        saved = workflow.record_answers(resumed, [{
            "question": question, "answer": "这里指泵让液体流动所需的功率。", "evidence_ids": evidence,
        }], True)
        self.assertFalse(saved["pending_questions"])
        self.assertFalse(saved["offer_report"])
        self.assertEqual(saved["next_action"], "wait_for_inquiry_answer")
        closed = workflow.close_inquiry(resumed, "比较压降", "比较相同流量下的压降")
        self.assertTrue(closed["offer_report"])

    def test_scan_cannot_skip_a_new_batch_with_old_authorization(self):
        manual = {**paper("Pending paper"), "priority": 1, "status": "needs_manual"}
        with self.workspace.edit() as state:
            state["batches"].append({"id": "first", "status": "waiting", "papers": [manual]})

        def simulate_new_batch(root, archive, known):
            with self.workspace.edit() as state:
                state["batches"][0]["status"] = "closed"
                state["batches"].append({"id": "second", "status": "waiting", "papers": [manual]})
            return [], []

        with patch.object(workflow.papers, "import_pdfs", side_effect=simulate_new_batch):
            result = workflow.sync_pdfs(self.workspace, finish_batch=True)
        self.assertEqual(result["next_action"], "wait_for_pdfs")
        self.assertEqual(self.workspace.read()["batches"][-1]["status"], "waiting")

    def test_web_basis_distinguishes_snippets_from_located_pages(self):
        findings = {"url": "https://example.org/work.pdf", "title": "外部研究", "finding": "各通道入口压力有差异。"}
        unseen_page = WebFinding(**findings, basis="page", locator="  ")
        with self.assertRaisesRegex(ValueError, "checked source locator"):
            research_log_web(str(self.root), "initial", [unseen_page])
        self.assertEqual(self.workspace.read()["web"], {})

        snippet = research_log_web(str(self.root), "snippet", [WebFinding(**findings)])
        self.assertEqual(snippet["web_evidence"][0]["basis"], "snippet")
        opened_page = WebFinding(**findings, basis="page", locator="PDF page 4, Table 2")
        checked = research_log_web(str(self.root), "source checked", [opened_page])
        self.assertNotEqual(checked["evidence_ids"], snippet["evidence_ids"])
        self.assertEqual(checked["web_evidence"][0]["basis"], "page")
        history = (self.workspace.archive / HISTORY).read_text("utf-8")
        self.assertIn("搜索结果片段", history)
        self.assertIn("已核对原文位置 · PDF page 4, Table 2", history)

    def test_old_unlocated_web_page_is_displayed_as_unverified(self):
        with self.workspace.edit() as state:
            state["web"]["web-1"] = {
                "id": "web-1", "url": "https://example.org/work.pdf", "title": "旧来源",
                "finding": "只有搜索结果。", "basis": "page", "locator": "",
            }
            state["answers"].append({"id": "answer-1", "question": "问题", "answer": "待核", "evidence_ids": ["web-1"]})

        archive = research_history(str(self.root))
        self.assertEqual(archive["web_evidence"][0]["basis"], "unverified")
        self.assertEqual(archive["web_evidence"][0]["recorded_basis"], "page")
        self.assertEqual(archive["answers"][0]["evidence_locators"], {})
        self.assertEqual(self.workspace.read()["web"]["web-1"]["basis"], "page")
        self.workspace.publish()
        history = (self.workspace.archive / HISTORY).read_text("utf-8")
        self.assertIn("旧记录，原文定位未核实", history)
        self.assertNotIn("已核对原文位置", history)

    def test_answer_evidence_locators_are_bound_to_selected_sources_and_survive_resume(self):
        web_id = self.search("flow distribution")["evidence_ids"][0]
        pdf = converted("结构比较", "结构比较.pdf", "a")
        (self.root / pdf["filename"]).touch()
        with self.workspace.edit() as state:
            state["pdfs"][pdf["id"]] = pdf

        fields = {"question": "结果在哪里？", "answer": "在表2。", "evidence_ids": [pdf["id"]]}
        with self.assertRaisesRegex(ValueError, "selected evidence ID"):
            research_record_answers(str(self.root), [Answer(**fields, evidence_locators={web_id: "Results"})])
        locations = {pdf["id"]: "PDF page 4, Table 2"}
        research_record_answers(str(self.root), [Answer(**fields, evidence_locators=locations)])
        research_record_answers(str(self.root), [Answer(**fields)])

        resumed = Workspace(self.root)
        archive = research_history(str(resumed.root))
        self.assertEqual(archive["answers"][0]["evidence_locators"], locations)
        self.assertIn("结构比较.pdf · PDF page 4, Table 2", (resumed.archive / HISTORY).read_text("utf-8"))

    def test_report_keeps_one_title_and_preserves_section_names_and_code(self):
        evidence = self.search("checked finding")["evidence_ids"]
        workflow.record_answers(self.workspace, [{
            "question": "怎么解释？", "answer": "入口压差有影响。", "evidence_ids": evidence,
        }], False)

        for markdown, expected in (
            ("# 调研报告 #\n\n## 结果\n\n有一条证据。", "# 调研报告\n\n## 结果\n\n有一条证据。"),
            ("# 研究结果\n\n有一条证据。", "# 调研报告\n\n## 研究结果\n\n有一条证据。"),
            ("概述\n# 方法\n```python\n# 注释\n```\n# 结果", "# 调研报告\n\n概述\n## 方法\n```python\n# 注释\n```\n## 结果"),
        ):
            with self.subTest(markdown=markdown):
                workflow.decide_report(self.workspace, "accept", "用户要求整理", True)
                workflow.write_report(self.workspace, "调研报告", markdown, evidence)
                report = (self.workspace.archive / REPORT).read_text("utf-8")
                self.assertTrue(report.startswith(expected))
                self.assertIn("已核对原文位置 · Results", report)

    def test_report_edits_and_deletion_survive_reopen_sync_and_more_answers(self):
        evidence = self.search("research question")["evidence_ids"]
        workflow.record_answers(self.workspace, [{
            "question": "第一问", "answer": "第一答", "evidence_ids": evidence,
        }], True)
        workflow.decide_report(self.workspace, "accept", "同意", False)
        workflow.write_report(self.workspace, "标题", "已存正文", evidence)
        path = self.workspace.archive / REPORT
        edited = "我手动修改的段落\r\n".encode("utf-8")
        path.write_bytes(edited)
        resumed = Workspace(self.root)
        self.assertEqual(resumed.publish()["report"], f"调研记录/{REPORT}")
        workflow.sync_pdfs(resumed)
        workflow.record_answers(resumed, [{
            "question": "后续问题", "answer": "后续回答", "evidence_ids": evidence,
        }], False)
        self.assertEqual(path.read_bytes(), edited)

        path.unlink()
        self.assertIsNone(Workspace(self.root).publish()["report"])
        self.assertFalse(path.exists())
        self.assertNotIn(REPORT, (resumed.archive / PROGRESS).read_text("utf-8"))
        workflow.decide_report(resumed, "accept", "用户要求重新生成", True)
        workflow.write_report(resumed, "更新", "新的内容", evidence)
        self.assertIn("新的内容", path.read_text("utf-8"))

    def test_report_finishes_the_turn_and_edits_are_distinct_from_consent(self):
        evidence = self.search("research question")["evidence_ids"]
        workflow.record_answers(self.workspace, [
            {"question": "问题", "answer": "回答", "evidence_ids": evidence},
        ], False)
        workflow.decide_report(self.workspace, "accept", "请整理报告", True)
        again = workflow.decide_report(self.workspace, "accept", "重试", True)
        self.assertEqual(again["next_action"], "write_report")
        saved = workflow.write_report(self.workspace, "标题", "正文", evidence)
        self.assertEqual(saved["next_action"], "return_report")
        self.assertIn("已保存", saved["message"])
        self.assertEqual(self.workspace.publish()["next_action"], "answer_questions")
        with self.assertRaisesRegex(ValueError, "choice"):
            workflow.write_report(self.workspace, "标题", "未经请求的润色", evidence)
        workflow.decide_report(self.workspace, "accept", "用户要求补充依据", True)
        workflow.write_report(self.workspace, "标题", "正文与依据", evidence)
        events = [event["kind"] for event in self.workspace.read()["events"]]
        self.assertEqual(events.count("report_choice"), 1)
        self.assertEqual(events.count("report_update"), 1)

    def test_report_review_catches_unverified_figures_before_writing(self):
        evidence = workflow.log_web(self.workspace, "温度", [{
            "title": "水箱实验", "url": "https://example.org/tank", "basis": "snippet",
            "finding": "50升水箱中使用熔点56°C的材料。", "excerpt": "A 50 L tank was used.",
        }], "new", "")["evidence_ids"]
        workflow.record_answers(self.workspace, [
            {"question": "实验说了什么？", "answer": "实验用的是50升水箱。", "evidence_ids": evidence},
        ], False)
        workflow.decide_report(self.workspace, "accept", "请整理报告", True)
        path = self.workspace.archive / REPORT
        check = workflow.write_report(self.workspace, "水箱", "这次熔点为56°C，不能推及全部材料。", evidence)
        self.assertEqual(check["next_action"], "review_report")
        self.assertEqual(check["report_review"]["unmatched_numbers"], ["56°C"])
        self.assertFalse(path.exists())
        self.assertEqual(self.workspace.read()["report"]["status"], "accepted")
        saved = workflow.write_report(self.workspace, "水箱", "实验用的是50升水箱。", evidence)
        self.assertEqual(saved["next_action"], "return_report")
        original = path.read_bytes()
        workflow.decide_report(self.workspace, "accept", "补充", True)
        check = workflow.write_report(self.workspace, "水箱", "试验中温度为56°C。", evidence)
        self.assertEqual(check["next_action"], "review_report")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(sum(e["kind"] == "report" for e in self.workspace.read()["events"]), 1)

    def test_report_distinguishes_personal_inputs_from_experimental_results(self):
        evidence = self.search("容量", "实验使用300升水箱，热水增加10%。")["evidence_ids"]
        workflow.record_answers(self.workspace, [
            {"question": "我家50升水箱就肯定能多放5升吗？", "answer": "不能保证。", "evidence_ids": evidence},
        ], False)
        workflow.decide_report(self.workspace, "accept", "写报告", True)
        for unsupported in ("实验测得多放5升。", "原文研究的是50升水箱。", "你家肯定能多放5升。"):
            result = workflow.write_report(self.workspace, "家庭水箱", unsupported, evidence)
            self.assertEqual(result["next_action"], "review_report")
        draft = "研究用的是300升水箱。不能保证你家的50升水箱也能多放5升。"
        result = workflow.write_report(self.workspace, "家用50升水箱", draft, evidence)
        self.assertEqual(result["next_action"], "return_report")

    def test_report_allows_explained_calculations_after_review(self):
        evidence = self.search("容量", "水箱容量为50升。")["evidence_ids"]
        workflow.record_answers(self.workspace, [
            {"question": "装一半呢？", "answer": "为容量的一半。", "evidence_ids": evidence},
        ], False)
        workflow.decide_report(self.workspace, "accept", "写报告", True)
        args = self.workspace, "容量", "按容量一半估算，可装25升。", evidence
        self.assertEqual(workflow.write_report(*args)["next_action"], "review_report")
        updated = workflow.write_report(*args, review_note="已在正文标明推算，50升除以2为25升。")
        self.assertEqual(updated["next_action"], "return_report")
        self.assertIn("25升", self.workspace.read()["report"]["review_note"])

    def test_failed_report_replace_preserves_old_file_and_allows_retry(self):
        evidence = self.search("report question")["evidence_ids"]
        workflow.record_answers(self.workspace, [{
            "question": "问题", "answer": "回答", "evidence_ids": evidence,
        }], True)
        workflow.decide_report(self.workspace, "accept", "同意", False)
        path = self.workspace.archive / REPORT
        path.write_text("已编辑", encoding="utf-8")
        with patch("research_dialogue.workspace.os.replace", side_effect=PermissionError("busy")):
            with self.assertRaises(PermissionError):
                workflow.write_report(self.workspace, "标题", "新版本", evidence)
        self.assertEqual(path.read_text("utf-8"), "已编辑")
        self.assertEqual(self.workspace.publish()["next_action"], "write_report")
        workflow.write_report(self.workspace, "标题", "新版本", evidence)
        self.assertIn("新版本", path.read_text("utf-8"))
        self.assertEqual(sum(e["kind"] == "report" for e in self.workspace.read()["events"]), 1)

    def test_report_groups_locators_for_a_shared_web_source(self):
        evidence = workflow.log_web(self.workspace, "research question", [
            {"url": "https://example.org/work", "title": "论文", "finding": locator,
             "basis": "page", "locator": locator}
            for locator in ["Table 1", "Table 2"]
        ], "new", "")["evidence_ids"]
        workflow.record_answers(self.workspace, [{
            "question": "问题", "answer": "回答", "evidence_ids": evidence,
        }], True)
        workflow.decide_report(self.workspace, "accept", "同意", False)
        workflow.write_report(self.workspace, "标题", "结论", evidence)
        report = (self.workspace.archive / REPORT).read_text("utf-8")
        self.assertEqual(report.count("https://example.org/work"), 1)
        for detail in [*evidence, "Table 1", "Table 2"]:
            self.assertIn(detail, report)

    def test_report_rejects_changed_pdf_even_before_sync(self):
        from test_papers import _write_text_pdf

        path = self.root / "补充.pdf"
        _write_text_pdf(path)
        original = path.read_bytes()
        source = workflow.sync_pdfs(self.workspace)["imported"][0]["id"]
        self.search("research question")
        workflow.record_answers(self.workspace, [{
            "question": "问题", "answer": "回答", "evidence_ids": [source],
        }], True)
        workflow.decide_report(self.workspace, "accept", "同意", False)
        path.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "PDF"):
            workflow.write_report(self.workspace, "标题", "旧论文", [source])
        self.assertFalse((self.workspace.archive / REPORT).exists())
        path.write_bytes(original)
        workflow.write_report(self.workspace, "标题", "已核对", [source])
        self.assertIn(source, (self.workspace.archive / REPORT).read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
