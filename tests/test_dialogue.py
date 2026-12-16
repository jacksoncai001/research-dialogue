"""Novice conversations on new and resumed workspaces, including the actual MCP contract."""

import tempfile
import unittest
from pathlib import Path

from research_dialogue import server
from research_dialogue.workspace import REPORT, Workspace, question_id


class DialogueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="入门问答 ")
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.question = "我刚接触储热。50升水箱里加石蜡就能多放热水吗？能用几句话讲清楚吗？"

    def ask(self, *questions):
        return server.research_open(self.root, "热水箱", questions=list(questions))

    def lookup(self, basis="abstract"):
        return server.research_log_web(self.root, "热量", [server.WebFinding(
            url="https://example.org/wax", title="A tank experiment", basis=basis,
            finding="固体石蜡吸热熔化成液体。放得太多也会占掉装水的空间。",
        )])

    def reply(self, question, text, **options):
        return server.research_record_answers(self.root, [
            server.Answer(question=question, answer=text, evidence_ids=["web-1"], **options)
        ])

    def test_one_search_first_then_answer_when_supported(self):
        task = self.ask(self.question)
        self.assertEqual(task["lookup_plan"]["start"], "single_search")
        self.assertEqual(task["lookup_plan"]["parallel"], False)
        self.assertIn("research_log_web", task["guidance"])
        self.assertEqual(self.lookup("metadata")["lookup_plan"]["start"], "check_gap")
        logged = self.lookup()
        self.assertEqual(logged["lookup_plan"]["start"], "answer_if_supported")
        server.research_record_answers(self.root, [server.Answer(
            question=self.question, answer="不一定。石蜡占地方，水就装得少了。", evidence_ids=logged["evidence_ids"],
        )])
        follow = self.ask("我还不明白，能打个比方吗？")
        self.assertEqual(follow["lookup_plan"]["start"], "reuse")
        self.assertEqual(follow["recent_sources"][0]["basis"], "abstract")

    def test_direct_full_text_and_freshness_requests_take_precedence(self):
        self.assertEqual(self.ask("请核实全文第3页，用一句话说。")["lookup_plan"]["start"], "verify")
        self.lookup()
        self.assertEqual(self.ask("请查最新的实验结论。")["lookup_plan"]["start"], "verify")
        self.assertEqual(self.ask("Check the latest data in the original paper.")["lookup_plan"]["start"], "verify")

    def test_logged_evidence_survives_interruption_before_first_answer(self):
        self.ask(self.question)
        self.lookup()
        resumed = server.research_open(self.root, prepare=True)
        self.assertEqual(resumed["lookup_plan"]["start"], "answer_if_supported")
        self.assertEqual(resumed["recent_sources"][0]["id"], "web-1")
        self.assertEqual(len(Workspace(self.root).read()["searches"]), 1)

    def test_no_silent_replacement_of_the_original_question(self):
        self.ask(self.question)
        self.lookup()
        with self.assertRaisesRegex(ValueError, "question_id"):
            self.reply("加蜡好不好", "不一定。")
        result = self.reply("加蜡好不好", "不一定。石蜡也占空间。", question_id=question_id(self.question))
        self.assertIn("不一定。石蜡也占空间。", result["reply_text"])
        self.assertIn("https://example.org/wax", result["reply_text"])
        self.assertNotIn("web-1", result["reply_text"])
        self.assertFalse(result["pending_questions"])
        self.assertEqual(Workspace(self.root).read()["answers"][0]["question"], self.question)

    def test_preserve_canonical_punctuation_without_merging_temperatures(self):
        original = "“降温”到-5度？"
        other = "“降温”到5度？"
        self.ask(original, other)
        self.lookup()
        status = self.reply('"降温"到-5度?', "还需要查证。")
        self.assertEqual(status["pending_questions"], [other])
        self.assertEqual(Workspace(self.root).read()["answers"][0]["question"], original)

    def test_bad_analogy_requires_correction_without_counting_twice(self):
        q = "用冰块解释熔化。"
        self.ask(q)
        self.lookup()
        rejected = self.reply(q, "熔化就是变软。")
        self.assertIn("misleading_phase_analogy", rejected["answer_reviews"][0]["issues"])
        self.assertNotIn("reply_text", rejected)
        self.assertIn(q, rejected["pending_questions"])
        self.assertFalse(Workspace(self.root).read()["answers"])
        fixed = self.reply(q, "冰块吸热从固体变成液态水，这叫熔化。")
        self.assertIn("reply_text", fixed)
        self.assertEqual(len(Workspace(self.root).read()["answers"]), 1)
        server.research_decide_report(self.root, "accept", explicit_request=True)
        response = server.research_write_report(self.root, "冰", "熔化就是变软。", ["web-1"])
        self.assertEqual(response["next_action"], "review_report")
        self.assertIn("concept_guidance", response["report_review"])
        self.assertFalse((Path(self.root) / "调研记录" / REPORT).exists())

    def test_report_then_chat_requires_saved_answer_and_leaves_report_untouched(self):
        self.ask(self.question)
        self.lookup()
        self.reply(self.question, "不一定。")
        server.research_decide_report(self.root, "accept", explicit_request=True)
        server.research_write_report(self.root, "方案", "待核实。", ["web-1"])
        report = Path(self.root) / "调研记录" / REPORT
        before = report.read_bytes()
        q = "只聊天，冰块熔化是怎么回事？"
        self.ask(q)
        self.assertIn(q, server.research_open(self.root, prepare=True)["pending_questions"])
        result = self.reply(q, "冰块吸热变成液态水。")
        self.assertFalse(result["offer_report"])
        self.assertEqual(report.read_bytes(), before)
        self.assertEqual(len(Workspace(self.root).read()["answers"]), 2)
        self.assertFalse(result["pending_questions"])

    def test_failed_revision_keeps_previous_answer_and_cannot_alter_report_count(self):
        self.ask(self.question)
        self.lookup()
        self.reply(self.question, "胶囊占了地方，水就装得少了。")
        bad = self.reply(self.question, "体积加上热量就是损失。")
        self.assertTrue(bad["revise_required"])
        state = Workspace(self.root).read()
        self.assertEqual(state["answers"][0]["answer"], "胶囊占了地方，水就装得少了。")
        self.assertEqual([e["kind"] for e in state["events"]].count("answer"), 1)

    def test_resume_preserves_but_does_not_suggest_a_misleading_legacy_analogy(self):
        self.ask(self.question)
        self.lookup()
        self.reply(self.question, "石蜡会占掉一部分空间。")
        ws = Workspace(self.root)
        with ws.edit() as state:
            state["answers"][0].update(answer="熔化就是变软。", quality={"issues": []})
        view = self.ask("能再解释一下吗？")
        self.assertEqual(view["recent_answers"], [])
        self.assertIn("变软", ws.read()["answers"][0]["answer"])
