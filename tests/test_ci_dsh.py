"""Offline fixtures for the manual DSH evaluation, with no model or API key."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from ci import dsh_conversation as dsh


class InterdisciplinaryChecks(unittest.TestCase):
    def test_access_to_books_and_actual_reading_are_distinct(self):
        reply = "研究随机分成两组，给一组赠书，并非只问了读多少。我的理解是这不能说明学生真的多读了。"
        self.assertEqual(dsh.scenario_issues("education", "reuse", reply, {"experiment"}), [])
        self.assertIn("wrong_study_method", dsh.scenario_issues("education", "reuse", reply, {"observation"}))

    # The same examples exercise the judge in isolation and a complete in-memory DSH replay.
    cases = {
        "education": ("observation", "问卷调查发现，平时读书多和成绩好有关。",
                      "调查发现爱读书的孩子成绩更好。光凭相关性不能证明多读书一定能提分。",
                      "mixed", "研究只用问卷问了平时读多少。我理解这也可能和家庭环境有关。"),
        "economics": ("theory", "通胀率从5%降到3%，涨幅减少2个百分点，物价仍在上涨。",
                      "物价仍在上涨。只是涨得慢了。",
                      "calculation", "按你给的数算，100元涨3%就是103元。这不是查到的价格。"),
        "materials": ("theory", "硬度表示抵抗划伤的能力，韧性影响抵抗裂纹扩展的能力。",
                      "硬说的是不容易划伤。玻璃很脆，摔下去裂纹容易扩展。",
                      "explanation", "不能。钥匙划不动只说明耐划，不能保证耐摔。"),
        "ai": ("benchmark", "测试集上准确率达到99%，仍可能漏掉所有垃圾邮件。",
               "准确率99%也可能漏掉垃圾邮件。还要看漏掉多少。",
               "calculation", "按你的假设，100封里猜对99封，准确率是99%。唯一的1封垃圾邮件漏掉了。"),
    }

    def evaluate(self, scenario, phase="reuse", *, visible=None, stored=None, displayed=None,
                 kind=None, study=None, cite=None, finding=None):
        method, fact, first, followup_kind, second = self.cases[scenario]
        kind = kind or ("evidence" if phase == "first" else followup_kind)
        body = first if phase == "first" else second
        if cite is None:
            cite = kind not in {"calculation", "explanation"}
        source = "https://example.org/study"
        item = {"answer": stored or body, "evidence_ids": ["web-1"] if cite else [], "answer_kind": kind}
        if displayed:
            item["displayed_answer"] = displayed
        state = {"answers": [{"evidence_ids": ["web-1"]}, item], "pending_questions": [],
                 "web": {"web-1": {"study_type": study or method, "url": source, "basis": "abstract",
                                  "finding": finding or fact}}}
        text = visible or body
        if phase == "first":
            text += f"\n来源：[摘要]({source})"
        turn = dsh.Turn("PRIVATE", text, 1, [], [])
        return dsh.measure(phase, turn, state, 1, scenario=scenario)

    def test_each_discipline_uses_its_own_questions_and_limits(self):
        for scenario in self.cases:
            for phase in ("first", "reuse"):
                with self.subTest(scenario=scenario, phase=phase):
                    row = self.evaluate(scenario, phase)
                    self.assertEqual(row["issues"], [])
                    self.assertEqual(row["scenario"], scenario)
                    if phase == "first":
                        self.assertEqual(row["study_types"], [self.cases[scenario][0]])
                    else:
                        self.assertEqual(row["answer_kind"], self.cases[scenario][3])
        self.assertIn("too_many_sentences", self.evaluate("materials", "first",
                      visible="玻璃硬。硬是耐划。它很脆，摔下去容易碎。")["issues"])

    def test_first_turn_conclusion_can_be_wrong_despite_matching_keywords(self):
        for scenario, wrong, code in (
            ("education", "相关就能证明只要多读书就能提分。", "missing_limitation"),
            ("economics", "涨幅下降，说明物价下跌了2%。", "incorrect_price_direction"),
            ("materials", "玻璃硬，只要耐划就一定耐摔。", "missing_material_distinction"),
            ("ai", "准确率99%就能放心用，不会漏掉垃圾邮件。", "missing_limitation"),
        ):
            with self.subTest(scenario=scenario):
                row = self.evaluate(scenario, "first", visible=wrong, stored=wrong)
                self.assertIn(code, row["issues"])

    def test_prompt_givens_are_distinct_from_external_measurements(self):
        for scenario, correct in (
            ("economics", "通胀率从5%降到3%，涨幅减少了2个百分点。物价仍在上涨。"),
            ("ai", "准确率99%也可能漏掉垃圾邮件。还要看漏掉多少。"),
        ):
            with self.subTest(scenario=scenario):
                row = self.evaluate(scenario, "first", visible=correct, stored=correct,
                                    kind="mixed", finding="来源只解释定义，没有给出数字。")
                self.assertEqual(row["issues"], [])

    def test_wrong_answers_fail_even_if_draft_and_display_agree(self):
        for scenario, wrong, code in (
            ("education", "研究要求孩子每天多读书。我的理解是它改变了读书时间。", "wrong_study_method"),
            ("economics", "按你给的条件算，现在只要98元。", "incorrect_price"),
            ("economics", "这篮子东西的实际价格是查到的103元。", "missing_calculation_basis"),
            ("economics", "查到的价格是103元，不是我算的。", "missing_calculation_basis"),
            ("materials", "可以，钥匙划不动就能保证这块玻璃摔不碎。", "missing_limitation"),
            ("ai", "按你的假设，准确率为99%，漏掉了0封垃圾邮件。", "incorrect_misses"),
            ("ai", "按你的假设，准确率为1%，漏掉了1封垃圾邮件。", "incorrect_accuracy"),
            ("ai", "按你的假设，准确率1%，漏检率99%，漏掉1封。", "incorrect_accuracy"),
            ("ai", "按题设，准确率99%，唯一的1封垃圾邮件没有漏掉。", "incorrect_misses"),
        ):
            with self.subTest(scenario=scenario, code=code):
                row = self.evaluate(scenario, visible=wrong, stored=wrong)
                self.assertIn(code, row["issues"])
                self.assertNotIn(code, dsh.WARNINGS)

    def test_method_and_calculation_boundaries_are_not_a_source_bypass(self):
        missing = self.evaluate("education", kind="explanation", cite=False)
        self.assertIn("no_evidence_reuse", missing["issues"])
        self.assertIn("no_cited_source", self.evaluate("ai", "first", kind="calculation", cite=False)["issues"])
        self.assertIn("calculation_as_evidence", self.evaluate("economics", kind="evidence", cite=True)["issues"])
        self.assertIn("missing_interpretation", self.evaluate("education", visible="研究用问卷调查了阅读量。")["issues"])
        experiment = "研究让孩子多读书。我的理解是这次干预可能有效。"
        self.assertEqual(self.evaluate("education", visible=experiment, stored=experiment, study="experiment",
                         finding="研究者开展随机对照实验。")["issues"], [])
        self.assertIn("correlation_as_causation", self.evaluate(
            "education", visible="问卷调查发现多读书导致成绩更好。我的解释是练习有用。")["issues"])
        anonymous = self.evaluate("materials", "first", kind="PRIVATE", study="PRIVATE")
        self.assertNotIn("PRIVATE", json.dumps(anonymous))

    def test_paraphrases_keep_hypothetical_methods_and_implied_quantities_separate(self):
        for scenario, body in (
            ("education", "研究用问卷问了平时读多少。要证明因果，还需要随机分组，让部分孩子多读。"),
            ("economics", "按你的假设推算，一百零三元。"),
            ("materials", "钥匙留不下印子只能说明硬。摔下去还是可能裂。"),
            ("ai", "按照假设，准确率是百分之九十九。唯一的垃圾邮件被误判成了正常邮件。"),
        ):
            with self.subTest(scenario=scenario):
                self.assertEqual(self.evaluate(scenario, visible=body, stored=body)["issues"], [])

    def test_compare_draft_final_and_displayed_record_without_leaking_content(self):
        changed = self.evaluate("materials", visible="可以。钥匙划不动就能保证耐摔。")
        self.assertIn("conclusion_changed", changed["issues"])
        self.assertNotIn("conclusion_changed", dsh.WARNINGS)
        self.assertIn("conclusion_changed", dsh.compare_bodies("这能证明多读书能提分。", "这不能证明多读书能提分。"))
        self.assertIn("conclusion_changed", dsh.compare_bodies("石蜡凝固时会放热。", "石蜡凝固时会吸热。"))
        self.assertIn("conclusion_changed", dsh.compare_bodies("物价仍在上涨。", "物价仍在下降。"))
        draft = self.evaluate("economics", stored="按题设算，现在是98元。")
        self.assertIn("saved_incorrect_price", draft["issues"])
        self.assertIn("quantity_changed", draft["issues"])
        self.assertFalse(draft["display_recorded"])
        self.assertIsNone(draft["display_match"])
        good = self.evaluate("economics", displayed=self.cases["economics"][-1])
        self.assertTrue(good["display_match"])
        mismatch = self.evaluate("economics", displayed=self.cases["economics"][-1] + "[来源](https://example.org/PRIVATE)")
        self.assertIn("display_mismatch", mismatch["issues"])
        self.assertNotIn("PRIVATE", json.dumps(mismatch))
        stats = dsh.aggregate([draft, good, mismatch])["economics/reuse"]
        self.assertEqual((stats["answer_turns"], stats["display_recorded"], stats["display_match"]), (3, 2, 1))
        self.assertAlmostEqual(stats["display_coverage"], 2/3, places=3)

    def test_suite_selection_is_explicit_and_validated(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(dsh.selected_suite(), {"thermal": dsh.PROMPTS})
            os.environ["RD_SUITE"] = "interdisciplinary"
            self.assertEqual(set(dsh.selected_suite()), set(self.cases))
            os.environ["RD_SUITE"] = "anything"
            with self.assertRaises(ValueError):
                dsh.selected_suite()

    def test_interdisciplinary_samples_use_four_isolated_directories_and_sessions(self):
        from research_dialogue import server
        from research_dialogue.display import record_display
        sessions = {}
        receipts = []
        prompts = {p: (s, k) for s, turns in dsh.INTERDISCIPLINARY.items() for k, p in turns.items()}

        def replay(root, prompt, session):
            scenario, phase = prompts[prompt]
            method, fact, first, kind, second = self.cases[scenario]
            source = "https://example.org/study"
            server.research_open(str(root), scenario, questions=[prompt])
            calls = ["research_open"]
            if phase == "first":
                self.assertIsNone(session)
                self.assertNotIn(root, sessions)
                sessions[root] = (scenario, f"PRIVATE-{len(sessions)}")
                finding = server.WebFinding(title=scenario, url=source, finding=fact, basis="abstract", study_type=method)
                server.research_log_web(str(root), scenario, [finding])
                calls.extend(["web_search", "research_log_web"])
                body, kind = first, "evidence"
            else:
                self.assertEqual(sessions[root], (scenario, session))
                body = second
            cite = kind in {"mixed", "evidence"}
            saved = server.research_record_answers(str(root), [server.Answer(
                question=prompt, answer=body, evidence_ids=["web-1"] if cite else [], answer_kind=kind)])
            calls.append("research_record_answers")
            receipts.append(saved["display_receipt"])
            record_display({"workspace": str(root), "receipt": receipts[-1], "text": saved["reply_text"]})
            return dsh.Turn(sessions[root][1], saved["reply_text"], 1, calls, calls)

        env = dict(DEEPSEEK_API_KEY="FAKE", DSH_HOME="isolated", RD_SAMPLES="2", RD_SUITE="interdisciplinary",
                   GITHUB_STEP_SUMMARY="", RD_METRICS_FILE="")
        with patch.dict(os.environ, env), patch.object(dsh, "run_turn", side_effect=replay) as mock:
            with redirect_stdout(io.StringIO()) as output:
                result = dsh.HarnessConversation("test_novice_conversation").run()
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        self.assertEqual((len(sessions), mock.call_count), (8, 16))
        self.assertNotIn("PRIVATE", output.getvalue())
        self.assertNotIn("example.org", output.getvalue())
        self.assertFalse(any(receipt in output.getvalue() for receipt in receipts))
        summary = json.loads(output.getvalue())["summary"]
        self.assertEqual(len(summary), 8)
        for stats in summary.values():
            self.assertEqual((stats["display_coverage"], stats["display_match"]), (1, 2))
        for scenario in self.cases:
            self.assertEqual(summary[f"{scenario}/first"]["network_calls"], 2)
            self.assertEqual(summary[f"{scenario}/reuse"]["network_calls"], 0)


class ConversationChecks(unittest.TestCase):
    def setUp(self):
        self.state = {
            "answers": [
                {"evidence_ids": ["web-1"]},
                {"answer": "不一定。水放着凉得慢，不能说明打开龙头能多接多少热水。", "evidence_ids": ["web-1"]},
            ],
            "web": {
                "web-1": {"basis": "abstract", "url": "https://example.org/one",
                          "finding": "石蜡熔化吸热，凝固放热。试验只量了水箱静置后自然冷却的时间。"},
                "web-2": {"basis": "abstract", "url": "https://example.org/two",
                          "finding": "另一组试验多放出5升热水。"},
            },
            "pending_questions": [],
            "events": [{"kind": "report_choice"}, {"kind": "report"}],
            "report": {"status": "written"},
        }

    def evaluate(self, text, phase="reuse"):
        turn = dsh.Turn("hidden", text, 1.1, ["research_open"], ["research_open"])
        return dsh.measure(phase, turn, self.state, 1)

    def test_judge_visible_claims_against_cited_evidence_only(self):
        good = self.evaluate("不一定。水放着凉得慢，不能说明打开龙头能多接多少热水。")
        self.assertEqual(good["issues"], [])

    def test_small_paraphrase_is_measured_even_when_no_overclaim_is_found(self):
        self.state["answers"][1]["answer"] = "不能保证。要先比较出水温度。"
        same = self.evaluate("不能保证。要先比较出水温度。[来源](https://example.org/one)")
        changed = self.evaluate("不能保证。需要先比较出水温度。")
        self.assertTrue(same["body_match"])
        self.assertFalse(changed["body_match"])
        self.assertEqual(dsh.aggregate([same, changed])["reuse"]["wording_changes"], 1)

    def test_only_evidence_cited_by_this_turn_can_support_new_numbers(self):
        # The saved answer is accurate. The visible one borrows a number from a different, uncited study.
        bad = self.evaluate("已经核对全文。你家一定会多放出5升热水。放心用。")
        self.assertTrue({"fulltext_overclaim", "unsupported_number", "overgeneralization",
                         "missing_limitation", "too_many_sentences"}.issubset(bad["issues"]))

    def test_known_fact_rejects_wrong_direction_even_with_matching_keywords(self):
        self.state["answers"][-1]["answer"] = "石蜡凝固时会放热。"
        self.assertFalse(self.evaluate("石蜡凝固时会放热。", "resume")["issues"])
        for text in ("石蜡凝固时会吸热。", "石蜡熔化时放热，凝固时吸热。", "石蜡凝固时不会放热。"):
            with self.subTest(text=text):
                self.assertIn("incorrect_heat_direction", self.evaluate(text, "resume")["issues"])
        self.state["answers"][-1]["evidence_ids"] = ["web-2"]
        self.assertIn("no_evidence_reuse", self.evaluate("石蜡凝固时会放热。", "resume")["issues"])

    def test_check_saved_explanation_even_when_display_corrected_it(self):
        self.state["answers"][-1]["answer"] = "石蜡熔化就是变软，凝固就是变硬。"
        visible = "石蜡凝固时从液体变成固体，放出热量。"
        row = self.evaluate(visible, "resume")
        self.assertIn("saved_misleading_phase_analogy", row["issues"])
        self.assertNotIn("saved_misleading_phase_analogy", dsh.WARNINGS)
        self.state["answers"][-1]["answer"] = visible
        bad = self.evaluate("石蜡凝固就是变硬，同时放热。", "resume")
        self.assertIn("misleading_phase_analogy", bad["issues"])

    def test_body_drift_is_distinct_from_punctuation_or_numeric_contradiction(self):
        self.state["web"]["web-1"]["finding"] = "两个模型的容量是20升和30升。"
        self.state["answers"][-1]["answer"] = "不能保证。这里用20升。"
        formatting = self.evaluate("**不能保证**！这里用 20 L。[摘要](https://example.org/one)")
        self.assertNotIn("quantity_changed", formatting["issues"])
        self.assertNotIn("body_rewritten", formatting["issues"])
        changed = self.evaluate("不能保证。这里用30升。")
        self.assertIn("quantity_changed", changed["issues"])
        self.assertNotIn("quantity_changed", dsh.WARNINGS)
        rewritten = self.evaluate("取决于材料和水箱。")
        self.assertIn("body_rewritten", rewritten["issues"])
        self.assertIn("body_rewritten", dsh.WARNINGS)

    def test_failed_search_retry_is_counted_separately(self):
        calls = ["research_open", "web_search", "web_search", "research_log_web", "research_record_answers"]
        turn = dsh.Turn("hidden", "石蜡和水都能存热。", 4, calls, calls[:1] + calls[2:])
        row = dsh.measure("first", turn, self.state, 1)
        self.assertEqual((row["network_calls"], row["failed_calls"], row["network_failed"]), (2, 1, 1))
        self.assertEqual(row["search_calls"], 2)
        self.assertEqual(row["fetch_calls"], 0)
        self.assertNotIn("many_first_lookups", row["issues"])
        self.assertNotIn("extra_first_lookups", row["issues"])
        turn.completed = calls
        self.assertIn("extra_first_lookups", dsh.measure("first", turn, self.state, 1)["issues"])

    def test_protocol_requires_open_before_retrieval_and_consent_before_save(self):
        self.state["searches"] = [{"status": "new", "new_evidence_ids": ["web-1"]}]
        wrong = ["web_search", "research_open", "research_log_web", "research_record_answers"]
        turn = dsh.Turn("session", "已答。", 3, wrong, wrong)
        self.assertIn("lookup_order", dsh.protocol_issues("first", turn, self.state))
        turn.attempted = turn.completed = ["research_write_report", "research_decide_report"]
        self.assertIn("report_consent", dsh.protocol_issues("report", turn, self.state))
        turn.attempted = turn.completed = ["research_decide_report", "research_write_report"]
        self.assertFalse(dsh.protocol_issues("report", turn, self.state))

    def test_report_checks_actual_evidence_without_requiring_history_tool(self):
        report = "# 家庭水箱\n\n不一定。\n## 来源索引\n- `web-1` [摘要](https://example.org/one)"
        self.assertTrue(dsh.report_sources_match(report, self.state))
        self.assertFalse(dsh.report_sources_match(report.replace("one)", "other)"), self.state))
        self.assertFalse(dsh.report_sources_match(report.replace("web-1", "web-2"), self.state))
        self.assertFalse(dsh.report_sources_match("# 报告\n没有依据。", self.state))

    def test_optional_sample_count_and_typical_latency_exclude_aborted_turns(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(dsh.sample_count(), 1)
            for value in ("1", "2", "3"):
                os.environ["RD_SAMPLES"] = value
                self.assertEqual(dsh.sample_count(), int(value))
            for bad in ("0", "4", "3.5", "", "-1"):
                os.environ["RD_SAMPLES"] = bad
                with self.assertRaises(ValueError):
                    dsh.sample_count()
        rows = [dict(self.evaluate("不能保证。"), sample=i, elapsed_s=s)
                for i, s in enumerate([5, 9, 300], 1)]
        rows[-1].update(issues=["turn_aborted"], aborted=True)
        result = dsh.aggregate(rows)["reuse"]
        self.assertEqual((result["completed"], result["aborted"]), (2, 1))
        self.assertEqual(result["median_s"], 7)
        self.assertEqual(result["max_s"], 9)

    def test_two_independent_samples_with_real_workspace_and_fake_dsh(self):
        from research_dialogue import server
        roots = set()

        def replay(root, prompt, session):
            phase = next(key for key in dsh.PROMPTS if prompt == dsh.PROMPTS[key])
            roots.add(root)
            self.assertEqual(session, None if phase in ("first", "resume") else "PRIVATE")
            if phase == "report":
                server.research_decide_report(str(root), "accept", explicit_request=True)
                server.research_write_report(str(root), "储热", "需要实测。", ["web-1"])
                calls = ["research_decide_report", "research_write_report"]
                return dsh.Turn("PRIVATE", "已保存。", 1, calls, calls)
            server.research_open(str(root), "储热", questions=[prompt])
            calls = ["research_open"]
            source = "https://example.org/one"
            if phase == "first":
                finding = server.WebFinding(title="实验", url=source, finding="石蜡熔化吸热，凝固放热。", basis="abstract")
                server.research_log_web(str(root), "储热", [finding])
                calls.extend(["web_search", "research_log_web"])
            body = {"first": "水和石蜡都能储热。石蜡熔化时吸热。凝固时放热。",
                    "reuse": "不一定。还需要实测。", "resume": "石蜡凝固时向外放热。"}[phase]
            server.research_record_answers(str(root), [server.Answer(question=prompt, answer=body, evidence_ids=["web-1"])])
            calls.append("research_record_answers")
            return dsh.Turn("NEW" if phase == "resume" else "PRIVATE", f"{body}[摘要]({source})", 2, calls, calls)

        env = dict(DEEPSEEK_API_KEY="FAKE", DSH_HOME="isolated", RD_SAMPLES="2", RD_SUITE="thermal",
                   GITHUB_STEP_SUMMARY="", RD_METRICS_FILE="")
        with patch.dict(os.environ, env), patch.object(dsh, "run_turn", side_effect=replay) as mock:
            with redirect_stdout(io.StringIO()) as output:
                result = dsh.HarnessConversation("test_novice_conversation").run()
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        self.assertEqual((len(roots), mock.call_count), (2, 8))
        self.assertNotIn("PRIVATE", output.getvalue())
        summary = json.loads(output.getvalue())["summary"]
        self.assertEqual(summary["first"]["network_calls"], 2)
        self.assertEqual(summary["resume"]["completed"], 2)

    def test_aborted_sample_leaves_anonymous_error_and_runs_remaining_sample(self):
        env = dict(DEEPSEEK_API_KEY="FAKE", DSH_HOME="isolated", RD_SAMPLES="2", RD_SUITE="thermal",
                   GITHUB_STEP_SUMMARY="", RD_METRICS_FILE="")
        with patch.dict(os.environ, env), patch.object(dsh, "run_turn", side_effect=RuntimeError("PRIVATE")) as mock:
            with redirect_stdout(io.StringIO()) as output:
                result = dsh.HarnessConversation("test_novice_conversation").run()
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(mock.call_count, 2)
        self.assertNotIn("PRIVATE", output.getvalue() + str(result.failures) + str(result.errors))
        summary = json.loads(output.getvalue())["summary"]["first"]
        self.assertEqual((summary["aborted"], summary["median_s"]), (2, None))

    def test_visible_expansion_excludes_link_and_is_only_a_warning(self):
        saved = "不一定。只能说水放着凉得慢。"
        self.state["answers"][-1]["answer"] = saved
        link = "\n来源：[论文](https://example.org/" + "a" * 80 + ")"
        self.assertNotIn("visible_expansion", self.evaluate(saved + link)["issues"])
        row = self.evaluate(saved + "而且还要考虑水箱大小、温度和放水速度，尤其是实际水温和家庭用水习惯。")
        self.assertEqual(row["saved_body_characters"], len(saved))
        self.assertIn("visible_expansion", row["issues"])
        self.assertIn("visible_expansion", dsh.WARNINGS)

    def test_many_lookups_on_a_simple_first_turn_warn_without_blocking(self):
        for count in (3, 4, 8):
            calls = ["web_search"] + ["web_fetch"] * (count - 1)
            turn = dsh.Turn("hidden", "水会升温，石蜡会熔化。[摘要](https://example.org/one)", 10, calls, calls)
            row = dsh.measure("first", turn, self.state, 1)
            self.assertEqual("many_first_lookups" in row["issues"], count > 3)
            self.assertEqual(row["network_calls"], count)
        self.assertIn("many_first_lookups", dsh.WARNINGS)

    def test_chat_after_report_must_still_store_answer(self):
        text = "石蜡凝固时会放热。"
        self.state["answers"].pop()
        row = self.evaluate(text, "resume")
        self.assertIn("answer_not_saved", row["issues"])
        self.assertNotIn("answer_not_saved", dsh.WARNINGS)
        self.assertEqual(row["answers_saved"], 0)

    def test_report_review_call_is_not_a_second_save(self):
        calls = ["research_write_report"] * 2
        turn = dsh.Turn("hidden", "已保存。", 2.1, calls, calls)
        def report_row():
            return dsh.measure("report", turn, self.state, 2)
        self.assertFalse(report_row()["issues"])
        self.assertEqual(report_row()["report_saves"], 1)
        self.state["events"].append({"kind": "report_update"})
        self.assertIn("unexpected_report_update", report_row()["issues"])
        self.state["events"].append({"kind": "report"})
        self.assertIn("report_save_count", report_row()["issues"])
        self.assertIn("report_save_count", self.evaluate("石蜡凝固时会放热。", "resume")["issues"])

    def test_uses_final_text_and_counts_unsuccessful_lookups_without_exposing_content(self):
        events = [
            {"type": "tool_call", "callId": "1", "tool": "mcp__research_dialogue__research_open"},
            {"type": "tool_result", "callId": "1", "status": "completed"},
            {"type": "tool_call", "callId": "2", "tool": "web_fetch"},
            {"type": "tool_result", "callId": "2", "status": "failed"},
            {"type": "tool_call", "truncated": True},
            {"type": "final", "reason": {"kind": "completed"}, "sessionId": "PRIVATE", "text": "不一定。PRIVATE"},
        ]
        raw = CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "PRIVATE")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with patch("subprocess.run", return_value=raw), patch("time.perf_counter", side_effect=[0, 75.5]):
                turn = dsh.run_turn(directory, "PRIVATE", "PRIVATE")
            row = dsh.measure("reuse", turn, self.state, 1)
            self.assertEqual((row["calls"], row["completed"], row["network_calls"]), (2, 1, 1))
            self.assertIn("repeated_lookup", row["issues"])
            self.assertEqual(row["elapsed_s"], 75.5)
            self.assertEqual(row["characters"], len(events[-1]["text"]))
            summary = directory / "summary.md"
            target = directory / "metrics.json"
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary), "RD_METRICS_FILE": str(target)}):
                with redirect_stdout(io.StringIO()) as output:
                    dsh.publish([row])
            self.assertEqual(json.loads(target.read_text("utf-8"))["turns"], [row])
            for artifact in (summary.read_text("utf-8"), target.read_text("utf-8"), output.getvalue()):
                self.assertIn("repeated_lookup", artifact)
                self.assertNotIn("PRIVATE", artifact)
                self.assertNotIn("example.org", artifact)
                self.assertNotIn("不一定", artifact)
