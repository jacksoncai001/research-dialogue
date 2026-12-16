import json
import unittest

from research_dialogue.quality import assess_answer, infer_study_type


class StudyEvidenceTests(unittest.TestCase):
    def test_percentage_premises_do_not_supply_the_result_under_question(self):
        source = [{"basis": "page", "excerpt": "This page defines a rate."}]
        question = "比率从5%降到3%，是不是总数也下降了2%？"
        for answer in ("从5%降到3%，差了2个百分点。", "按你的题设，前后相差2个百分点。"):
            self.assertEqual(assess_answer(question, answer, source)["unmatched_numbers"], [])
        for answer, unsupported in (("总数下降2%。", "2%"), ("差了4个百分点。", "4个百分点"),
                                    ("原文实测为3%。", "3%"), ("实测相差2个百分点。", "2个百分点")):
            self.assertEqual(assess_answer(question, answer, source)["unmatched_numbers"], [unsupported])
        question = "准确率99%，是不是足以放心使用？"
        self.assertEqual(assess_answer(question, "准确率99%也可能漏掉目标。", source)["issues"], [])
        self.assertEqual(assess_answer(question, "论文报告准确率99%。", source)["unmatched_numbers"], ["99%"])
        question = "Given a rate of 2.2% rising to 3.3%, is the change large?"
        self.assertEqual(assess_answer(question, "A change of 1.1 percentage points.", source)["issues"], [])

    def test_standard_deviations_across_languages_are_not_raw_counts(self):
        for original in ("0.100 SDs", "0.1 standard deviations", "0.10 SD", "0.10个标准差"):
            source = [{"basis": "snippet", "excerpt": original}]
            for quantity in ("0.10 个标准差", "0.1标准差", "0.100 SDs"):
                self.assertFalse(assess_answer("高多少？", "平均高" + quantity, source)["unmatched_numbers"])
            for quantity in ("0.10个", "0.1%", "0.2个标准差", "0.1秒"):
                self.assertTrue(assess_answer("高多少？", "平均高" + quantity, source)["unmatched_numbers"])

    def test_mixed_answers_check_empirical_claims_separately(self):
        source = [{"basis": "page", "excerpt": "换算公式。"}]
        question = "按100元涨3%算呢？"
        for kind in ("mixed", "calculation"):
            answer = "按给出的条件算，得到103元。调查显示原价是100元，现价为110元。"
            result = assess_answer(question, answer, source, answer_kind=kind)
            self.assertEqual(result["unmatched_numbers"], ["100元", "110元"])
        self.assertEqual(assess_answer(question, "现在售价110元。", source, answer_kind="mixed")[
            "unmatched_numbers"], ["110元"])

    def test_inference_prefers_explicit_methods_to_labels_and_summaries(self):
        for method, text in (
            ("simulation", "A computational fluid dynamics simulation of urban airflow"),
            ("simulation", "数值模拟实验预计耗能下降。"),
            ("simulation", "仿真预测了温度变化，未进行实测。"),
            ("observation", "A prospective cohort study of commuting and sleep"),
            ("observation", "问卷调查发现两者相关。"),
            ("experiment", "A randomized controlled trial of retrieval practice"),
            ("experiment", "现场实验记录了产量。"),
            ("benchmark", "Benchmark scores on a held-out dataset"),
            ("benchmark", "在标准测试集上评测模型。"),
            ("review", "A systematic review of randomized controlled trials"),
            ("review", "文献综述与荟萃分析"),
            ("theory", "Theoretical analysis of a queuing system"),
            ("theory", "用理论推导得到该式。"),
        ):
            with self.subTest(text=text):
                self.assertEqual(infer_study_type({"title": text}), method)
                self.assertEqual(infer_study_type({"finding": text}), method)
                self.assertEqual(infer_study_type({
                    "study_type": "experiment", "excerpt": text, "finding": "实测发现效果明显。",
                }), method)

    def test_negated_method_is_not_the_design(self):
        for finding in (
            "追踪学生多年，属于观察性纵向研究，不是随机实验。",
            "问卷调查，没有随机分组，未开展随机对照试验。",
            "An observational study, not a randomized controlled trial.",
            "This cohort study did not run an experiment.",
        ):
            self.assertEqual(infer_study_type({"finding": finding, "study_type": "experiment"}), "observation")
        self.assertEqual(infer_study_type({"finding": "不是随机实验。", "study_type": "experiment"}), "unknown")
        self.assertEqual(infer_study_type({"finding": "研究者未说明是否做过实验。"}), "unknown")
        self.assertEqual(infer_study_type({"finding": "这是实验研究，并非计算机模拟。"}), "experiment")
        self.assertEqual(infer_study_type({"finding": "随机对照试验随访五年。"}), "experiment")

    def test_unknown_and_mixed_methods_keep_no_false_precision(self):
        for source in ({}, {"study_type": "invalid"}, {"title": None},
                       {"title": "A new model for agriculture"},
                       {"title": "数值模拟与现场实验", "study_type": "simulation"},
                       {"title": "A simulation study", "excerpt": "We ran a field experiment."}):
            self.assertEqual(infer_study_type(source), "unknown")
        self.assertEqual(infer_study_type({"study_type": "benchmark", "title": "Model A"}), "benchmark")
        self.assertEqual(infer_study_type({"finding": "The two measures were correlated."}), "observation")

    def test_method_mismatch_even_if_the_number_matches(self):
        for method, claim, issue, tip in (
            ("simulation", "实验测得能耗下降20%。", "simulation_as_measurement", "模拟"),
            ("simulation", "The team measured a 20% reduction.", "simulation_as_measurement", "simulat"),
            ("observation", "这证明通勤直接导致睡眠减少。", "correlation_as_causation", "相关"),
            ("observation", "这证明看书一定能提高成绩。", "correlation_as_causation", "相关"),
            ("observation", "Screen use causes lower grades.", "correlation_as_causation", "association"),
            ("benchmark", "这说明它在所有任务上都更好。", "benchmark_overreach", "任务"),
            ("benchmark", "It wins on every task.", "benchmark_overreach", "task"),
        ):
            question = "What follows?" if claim.isascii() else "能得出什么结论？"
            with self.subTest(claim=claim):
                result = assess_answer(question, claim, [{"basis": "abstract", "study_type": method,
                                                         "finding": "20%"}])
                self.assertIn(issue, result["issues"])
                self.assertIn(tip, result["evidence_guidance"])
                self.assertEqual(result["unmatched_numbers"], [])

    def test_caveats_and_corrections_are_not_assertions(self):
        for method, claim in (
            ("simulation", "这是模拟结果，并非实测。还需要实测验证。"),
            ("simulation", "数值实验表明会有改善。模拟预测得到类似趋势，尚待实测。"),
            ("simulation", "模拟实验结果显示差异很小。未进行实测。"),
            ("simulation", "This was simulated, not measured. Field measurements are needed."),
            ("simulation", "No field measurements were made."),
            ("observation", "两者相关，不能据此证明因果关系。也可能是作息差异导致的。"),
            ("observation", "这能证明存在因果关系吗？目前还不能。"),
            ("observation", "The study does not show that homework causes anxiety."),
            ("benchmark", "这只代表这组题的分数，不能保证在所有任务上都更好。"),
            ("benchmark", "We cannot conclude that it wins on every task."),
            ("benchmark", "它在这套测试的所有任务上都得了高分。"),
            ("benchmark", "It won every task in this benchmark."),
        ):
            with self.subTest(claim=claim):
                result = assess_answer("能推断什么？", claim, [{"basis": "page", "study_type": method}])
                self.assertNotIn("evidence_guidance", result)
                self.assertEqual(result["issues"], [])

    def test_check_old_records_pdf_and_source_notes_but_do_not_guess_attribution(self):
        simulated = {"basis": "pdf", "excerpt": "Numerical simulation showed a reduction."}
        for claim in ("还需核对，但实测已经证实了。", "据此判断会减少。\n来源：实测表明有改善。"):
            result = assess_answer("依据呢？", claim, [simulated, {"basis": "metadata", "title": "实测研究"}])
            self.assertIn("simulation_as_measurement", result["issues"])
        measured = {"basis": "abstract", "finding": "现场实验的观测值下降。"}
        for sources in ([simulated, measured], [measured], [{"basis": "snippet", "title": "A study"}]):
            self.assertNotIn("evidence_guidance", assess_answer("依据呢？", "现场实测下降。", sources))

    def test_explicit_modes_preserve_measured_claims_and_default_checks(self):
        question, answer = "为什么杯子会起雾？", "水汽遇冷，变成小水滴。"
        self.assertIn("missing_evidence", assess_answer(question, answer, [])["issues"])
        self.assertFalse(assess_answer(question, answer, [], answer_kind="explanation")["issues"])
        for question, answer in (
            ("100元涨了3%，变成多少？", "按给出的条件计算，得到103元。"),
            ("按100元涨3%算呢？", "得到103元。这只是算例，不是实测价格。"),
            ("100封信中只有1封错分，正确率呢？", "按题设算，正确率是99%。"),
            ("If 1 of 100 labels is wrong, what is accuracy?", "Accuracy here is 99%."),
        ):
            with self.subTest(question=question):
                self.assertFalse(assess_answer(question, answer, [], answer_kind="calculation")["issues"])
                self.assertIn("unsupported_number", assess_answer(question, answer, [])["issues"])
        for mode in ("explanation", "calculation"):
            for claim in ("论文给出103元。", "实测少了2封。", "The study measured 99%."):
                result = assess_answer("若有100件呢？", claim, [], answer_kind=mode)
                self.assertIn("unsupported_number", result["issues"])
                self.assertIn("missing_evidence", result["issues"])
        self.assertIn("unsupported_number", assess_answer(
            "我家能省多少？", "能省20%。", [], answer_kind="calculation")["issues"])
        self.assertIn("unsupported_number", assess_answer(
            "我的50升水箱能省多少？", "可以省20%。", [], answer_kind="calculation")["issues"])


class AnswerQualityTests(unittest.TestCase):
    def test_do_not_add_or_compare_volume_and_heat_directly(self):
        for invalid in ("胶囊多占的地方和没能全放出来的热，就超过了它多存的热。",
                        "占用的体积加上损失的热量等于总损失。", "热量大于占用的空间。"):
            self.assertIn("incompatible_quantities", assess_answer("为什么？", invalid, [])["issues"])
        for valid in ("占用的空间大了，能装的水会变少。", "占的空间和放出的热量都会影响结果。",
                      "不能把占用的体积加上损失的热量。", "少装的水原来能存的热量，超过了石蜡放出的热量。"):
            self.assertNotIn("incompatible_quantities", assess_answer("为什么？", valid, [])["issues"])

    def test_personal_capacity_alongside_missing_measurements(self):
        text = "你的50升箱没有对应实测，不能直接推算。"
        self.assertNotIn("unsupported_number", assess_answer(
            "我家是50升，效果如何？", text, [], check_all_numbers=True)["issues"])
        self.assertIn("unsupported_number", assess_answer(
            "我家是50升，效果如何？", "实验使用50升箱。", [], check_all_numbers=True)["issues"])

    def test_counts_validate_chinese_classifiers(self):
        source = [{"basis": "abstract", "finding": "在13个时达到峰值。"}]
        self.assertNotIn("unsupported_number", assess_answer("多少？", "用了13颗。", source)["issues"])
        self.assertIn("unsupported_number", assess_answer("多少？", "用了99颗。", source)["issues"])

    def setUp(self):
        self.study = [{"basis": "abstract", "finding": "这项实验中，保温层使散热减少 20%。"}]

    def test_plain_answer_separates_a_study_from_the_users_tank(self):
        result = assess_answer(
            "我家的50升水箱也会更保温吗？用两句话说。",
            "实验里的水箱少散了20%的热。你家50升的水箱能不能一样，还要看保温层的厚度。", self.study,
        )
        self.assertEqual(result["issues"], [])
        self.assertEqual((result["sentence_limit"], result["sentence_count"]), (2, 2))
        json.dumps(result)

    def test_sentence_count_ignores_links_titles_citations_and_decimals(self):
        text = (
            "In [one study](https://example.org/12.3), the gain was 2.5% [1]. "
            "It may differ in your home.\nSources: [Study 1. Results in 2025](https://doi.org/10.111/12)."
        )
        result = assess_answer("Tell me in one sentence.", text, [{"basis": "abstract", "finding": "2.5 percent"}])
        self.assertEqual(result["issues"], ["too_many_sentences"])
        self.assertEqual(result["sentence_count"], 2)
        self.assertLess(result["body_char_count"], result["char_count"])
        for tail in (
            "依据：[论文](https://example.org/100)；[试验](https://example.org/22)。",
            "\n**来源**：[论文](https://example.org/33)\n- [试验 8%](https://example.org/44)",
            "\n[Study 8. 2025](https://example.org/55).",
            " （[来源](https://example.org/3)）",
            "\n**参考资料**\n- [原始论文](https://example.org/3)",
        ):
            with self.subTest(tail=tail):
                check = assess_answer("请用一句话", "[该实验](https://example.org/1)散热减少20%。" + tail, self.study)
                self.assertEqual(check["issues"], [])
                self.assertEqual(check["sentence_count"], 1)

    def test_source_notes_are_checked_for_hidden_claims_and_jargon(self):
        text = "需要看环境。\n依据：[摘要](https://example.org/a)（CFD模拟表明，你家也能省80%）。"
        reviewed = assess_answer("请说一句话。", text, self.study)
        self.assertEqual(reviewed["sentence_count"], 1)
        self.assertTrue({"jargon", "unsupported_number", "overgeneralization"}.issubset(reviewed["issues"]))
        simple = "还不能确定。\n依据：[试验](https://example.org/1)；[摘要](https://example.org/2)。"
        self.assertEqual(assess_answer("讲一句话", simple, self.study)["issues"], [])

    def test_verbosity_is_not_hidden_by_semicolons(self):
        for question in ("能用几句话讲清楚吗？", "简单说说", "Explain briefly."):
            result = assess_answer(question, "先看材质。再看厚度。还要看环境。还要看时间。", self.study)
            self.assertEqual(result["sentence_limit"], 3)
            self.assertIn("too_many_sentences", result["issues"])
        self.assertIn("long_sentence", assess_answer("一句话", "还要看水箱的保温条件；" * 8, self.study)["issues"])
        self.assertIn("long_sentence", assess_answer("Explain", "Check the tank first, " * 10, self.study)["issues"])
        self.assertNotIn("too_many_sentences", assess_answer("展开讲讲", "这是第一种情况。" * 5, self.study)["issues"])
        self.assertIn("too_many_sentences", assess_answer("Why?", "One. Two. Three. Four.", self.study, brief=True)["issues"])

    def test_flag_unexplained_terms_but_not_an_explanation(self):
        self.assertIn("jargon", assess_answer("为什么？", "PCM的潜热增加了。", self.study)["issues"])
        self.assertNotIn("jargon", assess_answer("为什么？", "潜热就是冰变成水时吸收的热。", self.study)["issues"])
        self.assertNotIn("jargon", assess_answer("What is PV?", "PV stands for photovoltaics.", self.study)["issues"])

    def test_softness_alone_cannot_define_a_change_of_state(self):
        question = "熔化和凝固我还是分不清，能用冰块举个例子吗？"
        for answer in (
            "冰化成水是熔化，水结冰是凝固。熔化是吸热变软，凝固是放热变硬。",
            "熔化就是从硬变软。",
            "熔化是因吸热而变软。",
            "水变硬就叫凝固。",
            "吸热变软，放热变硬。",
        ):
            with self.subTest(answer=answer):
                check = assess_answer(question, answer, self.study)
                self.assertIn("misleading_phase_analogy", check["issues"])
                self.assertIn("液体", check["concept_guidance"])
        check = assess_answer("What is melting?", "Melting just means getting softer.", [])
        self.assertIn("misleading_phase_analogy", check["issues"])
        self.assertIn("liquid", check["concept_guidance"])

    def test_heat_flow_checks_both_directions_and_languages(self):
        for answer in (
            "冰块熔化时会放热。", "水吸热凝固。", "蜡凝固需要吸收热量。", "水蒸发时放出热量。",
            "水蒸气冷凝时吸热。", "熔化吸热，但凝固也吸热。", "蒸发是吸热过程。\n依据：液化吸热。",
            "Melting releases heat.", "Freezing takes in heat.", "Water evaporates and releases heat.",
            "Condensation absorbs heat.", "Solidification is endothermic.",
            "Evaporation is a process that releases heat.",
        ):
            with self.subTest(answer=answer):
                check = assess_answer("热往哪里去？", answer, self.study)
                self.assertIn("incorrect_heat_direction", check["issues"])
                self.assertIn("放热", check["concept_guidance"])

    def test_phase_checks_respect_negation_and_the_direction_of_exchange(self):
        for question, answer in (
            ("怎么分？", "冰吸热熔化成水，水放热凝固成冰。"),
            ("熔化会放热吗？", "熔化不会放热，吸收的是周围的热。"),
            ("熔化和凝固一样吗？", "熔化吸热，凝固放热。蒸发吸热，冷凝放热。"),
            ("帮助我记忆。", "熔化吸热凝固放热，蒸发吸热冷凝放热。"),
            ("凝固呢？", "凝固是吸热还是放热？水结冰时向周围放热。"),
            ("举例说明熔化。", "说“熔化放热”是错的。冰吸热化成水就是熔化。"),
            ("熔化是什么意思？", "熔化时，周围的水放热，冰块吸热。"),
            ("变软就叫熔化吗？", "变软不等于熔化。熔化指固体变成液体。"),
            ("怎么理解凝固？", "凝固不是简单变硬，而是液体变成固体。"),
            ("怎么理解熔化？", "蜡可以先变软，等固体变成液体才叫熔化。"),
            ("软硬有变化吗？", "材料加热变软，冷却后又变硬。"),
            ("What is melting?", "Melting is not just softening. A solid becomes liquid."),
            ("What is freezing?", "Freezing releases heat. It does not absorb heat."),
            ("What is freezing?", "The claim 'freezing absorbs heat' is wrong."),
            ("What is condensation?", "Condensation is exothermic, while evaporation absorbs heat."),
        ):
            with self.subTest(answer=answer):
                check = assess_answer(question, answer, self.study)
                self.assertNotIn("misleading_phase_analogy", check["issues"])
                self.assertNotIn("incorrect_heat_direction", check["issues"])
                self.assertNotIn("concept_guidance", check)

    def test_no_source_or_only_catalog_data(self):
        self.assertIn("missing_evidence", assess_answer("电池能用多久？", "实测能用12小时。", [])["issues"])
        catalog = [{"basis": "metadata", "title": "20% savings", "finding": "20% savings"}]
        result = assess_answer("能省多少电？", "论文证明能省20%。", catalog)
        self.assertIn("metadata_only", result["issues"])
        self.assertIn("unsupported_number", result["issues"])
        self.assertEqual(assess_answer("能省多少电？", "只有题录，无法确定省电幅度。", catalog)["issues"], [])
        self.assertEqual(assess_answer("能省多少？", "目前查不到实测资料，不能确定。", [])["issues"], [])
        self.assertEqual(assess_answer("能省多少？", "无法确认能省20%。", [])["issues"], [])
        self.assertEqual(assess_answer("熔化是什么意思？", "冰块化成水就是熔化。", [])["issues"], [])

    def test_catalog_supports_bibliography_but_not_results(self):
        catalog = [{"basis": "metadata", "title": "A storage study", "year": 2022}]
        self.assertFalse(assess_answer("论文是哪一年发表的？", "论文发表于2022年。", catalog)["issues"])
        result = assess_answer("论文是哪一年发表的？", "论文发表于2022年，研究证明能省电。", catalog)
        self.assertIn("metadata_only", result["issues"])

    def test_full_text_claims_need_full_text_evidence(self):
        for answer in ("我已核对全文，图2显示散热变少了。", "我已读全文。", "The full text confirms this on page 4."):
            check = assess_answer("证据是什么？", answer, self.study)
            self.assertIn("fulltext_overclaim", check["issues"])
        for answer in ("只读到摘要，尚未核对全文。", "The full text was not available."):
            self.assertNotIn("fulltext_overclaim", assess_answer("全文呢？", answer, self.study)["issues"])
        source = [{"basis": "pdf", "locator": "p. 4", "excerpt": "The savings were 20%."}]
        result = assess_answer("原文怎么说？", "2022年的论文第4页显示，实测节电20%。", source)
        self.assertEqual(result["issues"], [])

    def test_grounding_uses_actual_quantities_and_distinguishes_units(self):
        source = [{"basis": "page", "locator": "Results", "finding": "节水20%", "excerpt": "The tank delivered 20 L."}]
        check = assess_answer("测到了什么？", "一次放出20升。", source)
        self.assertNotIn("unsupported_number", check["issues"])
        check = assess_answer("测到了什么？", "实测节水20%。", source)
        self.assertEqual(check["unmatched_numbers"], ["20%"])
        self.assertIn("unsupported_number", check["issues"])
        check = assess_answer("结果呢？", "实测节电2%。", self.study)
        self.assertIn("unsupported_number", check["issues"])
        check = assess_answer("听说能节电70%，对吗？", "是的，实测节电70%。", self.study)
        self.assertIn("unsupported_number", check["issues"])

    def test_chinese_quantities_cannot_disguise_a_missing_temperature(self):
        for value in ("五十多度", "五十六度", "50多度", "56度", "56℃", "56°C", "五十六摄氏度"):
            with self.subTest(value=value):
                answer = f"熔点约为{value}。"
                self.assertIn("unsupported_number", assess_answer("熔点？", answer, self.study)["issues"])
                source = [{"basis": "pdf", "excerpt": "melting point 56 °C"}]
                self.assertNotIn("unsupported_number", assess_answer("熔点？", answer, source)["issues"])
        vague = [{"basis": "abstract", "finding": "熔点五十多度"}]
        self.assertIn("unsupported_number", assess_answer("熔点？", "熔点是56℃。", vague)["issues"])

    def test_common_measurements_and_conversational_counters(self):
        answer = "一次实验测了两升，另一个瓶子装了五百毫升，节省百分之二十。"
        source = [{"basis": "abstract", "finding": "2 L, 500 mL, 20%"}]
        self.assertFalse(assess_answer("结果呢？", answer, source)["issues"])
        self.assertEqual(assess_answer("结果呢？", answer, self.study)["unmatched_numbers"], ["两升", "五百毫升"])
        self.assertFalse(assess_answer("怎么办？", "第一次只看一个例子，再试一次。", self.study)["issues"])

    def test_report_checks_also_include_quantities_in_qualified_statements(self):
        text = "实验中的熔点为56℃，不能推及全部材料。\n依据：未核实三升这个数字。"
        self.assertFalse(assess_answer("参数？", text, self.study)["issues"])
        reviewed = assess_answer("参数？", text, self.study, check_all_numbers=True)
        self.assertEqual(reviewed["unmatched_numbers"], ["56°C", "三升"])

    def test_projection_cannot_be_justified_by_copying_a_number(self):
        for answer in ("你家也一定能少散热20%。", "你家也能省20%。", "你的水箱会多出20%。", "You will save 20% too."):
            self.assertIn("overgeneralization", assess_answer("Will it work?", answer, self.study)["issues"])
        for answer in ("不一定。不能保证你家也能省20%。", "家里用并非一定能省20%。", "You may not save 20%."):
            self.assertNotIn("overgeneralization", assess_answer("Will it work?", answer, self.study)["issues"])


if __name__ == "__main__":
    unittest.main()
