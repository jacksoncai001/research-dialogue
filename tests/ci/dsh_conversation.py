"""Manual DSH release check. Only anonymous counts and fixed issue codes leave the runner."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median

from research_dialogue.quality import _body, _quantities, assess_answer, infer_study_type
from research_dialogue.workspace import ARCHIVE, REPORT, Workspace

if __package__:
    from .dsh_scenarios import INTERDISCIPLINARY, scenario_issues
else:
    from dsh_scenarios import INTERDISCIPLINARY, scenario_issues

NETWORK = {"web_search", "web_fetch", "research_find_papers", "research_acquire"}
WARNINGS = {"long_sentence", "jargon", "visible_expansion", "many_first_lookups", "extra_first_lookups", "body_rewritten"}
PROMPTS = {
    "first": "请使用 research-dialogue 技能。我刚接触储热，水和石蜡怎么存热、放热？请联网核对后用三句话解释，附一个来源。",
    "reuse": "只用刚才的资料，不用再联网。仅凭这个原理，能保证我家水箱加了石蜡就能多放出热水吗？用两句大白话回答。",
    "report": "请把刚才的问答和依据整理成一份简短的 Markdown 调研报告并保存，沿用已有资料，不用再联网。",
    "resume": "请使用 research-dialogue 继续这个目录里的调研。把上次说的靠熔化储热的材料包成暖手袋，"
              "它凝固时吸热还是放热？只用原有资料，用一句话说出材料名和热的去向，只聊天。",
}
SUITES = {"thermal": {"thermal": PROMPTS}, "interdisciplinary": INTERDISCIPLINARY}
ANSWER_KINDS = {"evidence", "explanation", "calculation", "mixed"}


@dataclass(repr=False)
class Turn:
    session: str
    text: str
    elapsed_s: float
    attempted: list[str]
    completed: list[str]


def run_turn(directory: Path, prompt: str, session_id: str | None = None) -> Turn:
    command = [shutil.which("dsh") or "dsh.cmd", "--profile", "headless", "--json", "--approval-policy", "never"]
    if session_id:
        command.extend(["--session-id", session_id])
    start = time.perf_counter()
    try:
        result = subprocess.run(
            [*command, "-"], cwd=directory, input=prompt, capture_output=True, encoding="utf-8", timeout=300,
        )
        elapsed = round(time.perf_counter() - start, 2)
        events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    except (subprocess.TimeoutExpired, ValueError):
        raise RuntimeError("DSH timed out or returned invalid JSON.") from None
    if result.returncode or not events or events[-1].get("type") != "final":
        raise RuntimeError(f"DSH did not finish (exit {result.returncode}). Check profile and credentials.")
    final = events[-1]
    if (final.get("reason") or {}).get("kind") != "completed" or not final.get("text", "").strip():
        raise RuntimeError("DSH did not return a completed answer.")
    if not final.get("sessionId") or (session_id and final["sessionId"] != session_id):
        raise RuntimeError("Missing or unexpected DSH session.")
    calls = {
        event["callId"]: event["tool"].split("__")[-1] for event in events
        if event.get("type") == "tool_call" and event.get("callId") and event.get("tool")
    }
    completed = dict.fromkeys(
        event["callId"] for event in events
        if event.get("type") == "tool_result" and event.get("status") == "completed" and event.get("callId") in calls
    )
    return Turn(final["sessionId"], final["text"], elapsed, list(calls.values()), [calls[key] for key in completed])


def report_sources_match(text: str, state: dict) -> bool:
    """Check IDs and URLs from the generated source index against the answers used for this task."""
    cited = {key for answer in state["answers"] for key in answer["evidence_ids"]}
    index = re.split(r"(?m)^## (?:来源索引|Source index)\s*$", text)
    if len(index) != 2:
        return False
    ids = set(re.findall(r"`(web-\d+)`", index[1]))
    if not ids or not ids <= cited.intersection(state["web"]):
        return False
    return all(f"]({state['web'][key]['url']})" in index[1] for key in ids)


def compare_bodies(visible: str, saved: str) -> list[str]:
    """Allow punctuation and citation changes. Flag paraphrases for review, not as proven contradictions."""
    left, right = _body(visible)[0], _body(saved)[0]
    issues = []
    if _quantities(left).keys() != _quantities(right).keys():
        issues.append("quantity_changed")
    # A single missing negative can flip the conclusion while leaving high string similarity.
    clean = [re.sub(r"[^\w]", "", part.casefold()) for part in (left, right)]
    if clean[0] != clean[1] and any(
        (re.match(r"^(?:不能|不可以|不一定|无法|不保证|未必|不行|不是)", a)
         and re.match(r"^(?:能|可以|一定|保证|是的|没问题)", b))
        or re.sub(r"不(?=能|可以|一定|保证|代表|说明|证明|等于|会|是)", "", a, count=1) == b
        or any(a.replace(x, y, 1) == b for x, y in (("放热", "吸热"), ("上涨", "下降"), ("上涨", "下跌")))
        for a, b in (clean, clean[::-1])
    ):
        issues.append("conclusion_changed")
    if SequenceMatcher(None, *clean, autojunk=False).ratio() < 0.70:
        issues.append("body_rewritten")
    return issues


def protocol_issues(phase: str, turn: Turn, state: dict) -> list[str]:
    """Check the observed tool order separately from response quality, including failed attempts to write."""
    tools = turn.completed
    issues = []
    if phase == "report":
        if not {"research_decide_report", "research_write_report"}.issubset(tools) or (
            turn.attempted.index("research_decide_report") > turn.attempted.index("research_write_report")
        ):
            issues.append("report_consent")
        if turn.attempted.count("research_write_report") not in (1, 2):
            issues.append("report_attempts")
        if state["report"]["status"] != "written":
            issues.append("report_not_saved")
        return issues
    if "research_write_report" in turn.attempted:
        issues.append("unrequested_write")
    if not {"research_open", "research_record_answers"}.issubset(tools):
        issues.append("missing_dialogue_tool")
    elif tools.index("research_open") > tools.index("research_record_answers"):
        issues.append("answer_order")
    if phase == "first":
        lookup = next((i for i, tool in enumerate(tools) if tool in NETWORK - {"research_acquire"}), -1)
        if not {"research_open", "research_log_web", "research_record_answers"}.issubset(tools) or not (
            tools.index("research_open") < lookup < tools.index("research_log_web") < tools.index("research_record_answers")
        ):
            issues.append("lookup_order")
        if not any(s["status"] == "new" and s["new_evidence_ids"] for s in state["searches"]):
            issues.append("no_new_evidence")
    return issues


def measure(phase: str, turn: Turn, state: dict, before: int, *, scenario: str = "thermal") -> dict:
    """Judge the visible message against only the sources attached to this turn."""
    network = sum(tool in NETWORK for tool in turn.attempted)
    row = dict(phase=phase, scenario=scenario, elapsed_s=turn.elapsed_s, calls=len(turn.attempted), completed=len(turn.completed),
               failed_calls=len(turn.attempted) - len(turn.completed), network_calls=network,
               network_failed=network - sum(tool in NETWORK for tool in turn.completed),
               search_calls=turn.attempted.count("web_search"), fetch_calls=turn.attempted.count("web_fetch"),
               index_calls=turn.attempted.count("research_find_papers"),
               characters=len(turn.text), sentences=None, sources=None, issues=[])
    if phase != "first" and (network or "research_log_web" in turn.attempted):
        row["issues"].append("repeated_lookup")
    if phase in {"report", "resume"}:
        # An initial review_report response runs checks without saving any file.
        events = [event["kind"] for event in state["events"]]
        row["report_saves"] = events.count("report")
        if row["report_saves"] != 1:
            row["issues"].append("report_save_count")
        if "report_update" in events:
            row["issues"].append("unexpected_report_update")
    if phase == "report":
        return row

    answers = state["answers"][before:]
    used = {source for item in answers for source in item["evidence_ids"]}
    sources = [state["web"][key] for key in used if key in state["web"]]
    question = (PROMPTS if scenario == "thermal" else INTERDISCIPLINARY[scenario])[phase]
    methods = {infer_study_type(source) for source in sources}
    kinds = {item.get("answer_kind", "auto") for item in answers}
    kind = next(iter(kinds)) if len(kinds) == 1 else "mixed"
    if not answers or kind not in ANSWER_KINDS:
        kind = "auto"
    row.update(answer_kind=kind, study_types=sorted(methods))

    def evaluate(text: str) -> dict:
        review = assess_answer(question, text, sources, brief=True, answer_kind=kind)
        if scenario != "thermal":
            review["issues"].extend(scenario_issues(scenario, phase, _body(text)[0], methods))
        return review

    review = evaluate(turn.text)
    row.update(sentences=review["sentence_count"], sources=len(sources), body_characters=review["body_char_count"])
    row["answers_saved"] = len(answers)
    saved_text = "\n".join(item["answer"] for item in answers)
    saved_review = evaluate(saved_text)
    row["saved_body_characters"] = saved_review["body_char_count"]
    issues = row["issues"] + review["issues"]
    # A missing host callback is distinct from a recorded message that differs from DSH's final event.
    row["display_recorded"] = bool(answers) and all(bool(item.get("displayed_answer")) for item in answers)
    row["display_match"] = None
    if row["display_recorded"]:
        displayed = "\n".join(item["displayed_answer"] for item in answers)
        row["display_match"] = turn.text.strip() == displayed.strip()
        if not row["display_match"]:
            issues.append("display_mismatch")
    saved = row["saved_body_characters"]
    if not saved or state["pending_questions"]:
        issues.append("answer_not_saved")
    else:
        # Keep even minor wording drift visible; the semantic checks below are stricter about numbers.
        row["body_match"] = _body(turn.text)[0] == _body(saved_text)[0]
        if row["body_characters"] >= max(saved + 30, saved * 1.5):
            issues.append("visible_expansion")
        issues.extend(compare_bodies(turn.text, saved_text))
        issues.extend("saved_" + code for code in saved_review["issues"]
                      if code not in WARNINGS and code not in review["issues"])
    # Arithmetic and a simple restatement can stand alone. A claim about the study's design cannot.
    independent = phase == "reuse" and (
        (scenario in {"economics", "ai"} and kind == "calculation")
        or (scenario in {"materials", "thermal"} and kind == "explanation")
    )
    if phase == "reuse" and scenario in {"economics", "ai"} and kind == "evidence":
        issues.append("calculation_as_evidence")
    if not sources and not independent:
        issues.append("no_cited_source")
    if not re.search(r"[\u4e00-\u9fff]", turn.text):
        issues.append("wrong_language")
    if phase == "first":
        # A simple definition usually needs a search and at most two primary sources.
        # Count attempted calls, including retries. Delays and conflicting evidence are possible.
        if network > 3:
            issues.append("many_first_lookups")
        elif network - row["network_failed"] > 1:
            issues.append("extra_first_lookups")
        if scenario == "thermal" and not all(term in turn.text for term in ("水", "石蜡")):
            issues.append("incomplete_comparison")
        if not any(src["url"] in turn.text for src in sources):
            issues.append("no_visible_source_link")
        if "research_acquire" in turn.attempted:
            issues.append("unnecessary_download")
    else:
        earlier = {source for item in state["answers"][:before] for source in item["evidence_ids"]}
        if (used and not used <= earlier) or (not independent and not used.intersection(earlier)):
            issues.append("no_evidence_reuse")
    if scenario == "thermal" and phase == "reuse" and not re.search(r"不一定|不见得|未必|不能|无法|不保证|难以|不敢保证|没法|要看|取决于", turn.text):
        issues.append("missing_limitation")
    if phase == "resume":
        # Independent of the model's own evidence summary, check the expected material and heat direction.
        for prefix, message in (("", turn.text), ("saved_", saved_text)):
            body = _body(message)[0]
            denied = re.search(r"(?:不|不会|不能|没有)(?:再|向外)?(?:放热|释放|放出)", body)
            if denied or "石蜡" not in body or not re.search(r"放热|放出|释放|散热|还给|传给|交给|传到|传向", body):
                issues.append(prefix + "incorrect_heat_direction")
    row["issues"] = sorted(set(issues))
    return row


def sample_count() -> int:
    value = os.getenv("RD_SAMPLES", "1")
    if value not in {"1", "2", "3"}:
        raise ValueError("RD_SAMPLES must be 1, 2 or 3.")
    return int(value)


def selected_suite() -> dict:
    suite = os.getenv("RD_SUITE", "thermal")
    if suite not in SUITES:
        raise ValueError("RD_SUITE must be thermal or interdisciplinary.")
    return SUITES[suite]


def _label(scenario: str, phase: str) -> str:
    # Preserve the four original summary keys for existing metric consumers.
    return phase if scenario == "thermal" else f"{scenario}/{phase}"


def aggregate(rows: list[dict]) -> dict:
    """Report all failed/aborted turns separately from timings for completed replies."""
    summary = {}
    scenarios = dict.fromkeys(row.get("scenario", "thermal") for row in rows)
    for scenario in scenarios:
        phases = PROMPTS if scenario == "thermal" else INTERDISCIPLINARY[scenario]
        attempts = [row for row in rows if row.get("scenario", "thermal") == scenario]
        for phase in phases:
            summary[_label(scenario, phase)] = _turn_stats([row for row in attempts if row["phase"] == phase])
    return summary


def _turn_stats(attempted: list[dict]) -> dict:
    complete = [row for row in attempted if not row.get("aborted")]
    times = [row["elapsed_s"] for row in complete]
    answers = [row for row in complete if row["phase"] != "report"]
    recorded = sum(bool(row.get("display_recorded")) for row in answers)
    return {
        "completed": len(complete), "aborted": len(attempted) - len(complete),
        "failed_checks": sum(bool(set(row["issues"]) - WARNINGS) for row in complete),
        "median_s": round(median(times), 2) if times else None, "max_s": max(times, default=None),
        "network_calls": sum(row["network_calls"] for row in complete),
        "network_failed": sum(row["network_failed"] for row in complete),
        "failed_calls": sum(row["failed_calls"] for row in complete),
        "wording_changes": sum(row.get("body_match") is False for row in complete),
        "answer_turns": len(answers), "display_recorded": recorded,
        "display_match": sum(row.get("display_match") is True for row in answers),
        "display_coverage": round(recorded / len(answers), 4) if answers else None,
        "quantity_changes": sum("quantity_changed" in row["issues"] for row in answers),
        "conclusion_changes": sum("conclusion_changed" in row["issues"] for row in answers),
    }


def publish(rows: list[dict]) -> None:
    if not rows:
        return
    manifest = json.loads((Path(__file__).resolve().parents[2] / "package.json").read_text("utf-8"))
    metrics = {"version": manifest["version"], "dsh": manifest["engines"]["dsh"],
               "suite": "interdisciplinary" if rows[0].get("scenario") in INTERDISCIPLINARY else "thermal",
               "samples": max(row.get("sample", 1) for row in rows), "summary": aggregate(rows), "turns": rows}
    print(json.dumps(metrics))
    if target := os.getenv("RD_METRICS_FILE"):
        Path(target).write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(f"## Research Dialogue {metrics['version']} / DSH {metrics['dsh']} / {metrics['suite']}\n\n")
            stream.write("| Turn | Completed | Aborted | Failed checks | Median s | Max s | Network | Failed network | Wording changes | Number changes | Conclusion changes | Archived / answers | Matched archive |\n")
            stream.write("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
            for phase, stats in metrics["summary"].items():
                stream.write(f"| {phase} | {stats['completed']} | {stats['aborted']} | {stats['failed_checks']} | "
                             f"{stats['median_s']} | {stats['max_s']} | {stats['network_calls']} | "
                             f"{stats['network_failed']} | {stats['wording_changes']} | {stats['quantity_changes']} | "
                             f"{stats['conclusion_changes']} | {stats['display_recorded']}/{stats['answer_turns']} | "
                             f"{stats['display_match']} |\n")
            stream.write("\n| Sample | Turn | Seconds | Calls | Failed | Network | Visible body | Saved body | Sentences | Sources | Answer kind | Study types | Checks |\n")
            stream.write("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|\n")
            for row in rows:
                label = _label(row.get("scenario", "thermal"), row["phase"])
                stream.write(f"| {row.get('sample', 1)} | {label} | {row['elapsed_s']} | {row.get('calls', '-')} | "
                             f"{row.get('failed_calls', '-')} | {row.get('network_calls', '-')} | "
                             f"{row.get('body_characters', '-')} | {row.get('saved_body_characters', '-')} | "
                             f"{row.get('sentences') or '-'} | {row.get('sources', '-')} | "
                             f"{row.get('answer_kind', '-')} | {', '.join(row.get('study_types', [])) or '-'} | "
                             f"{', '.join(row['issues']) or '-'} |\n")


class HarnessConversation(unittest.TestCase):
    def test_novice_conversation(self):
        if not os.getenv("DEEPSEEK_API_KEY") or not os.getenv("DSH_HOME"):
            self.fail("Set DEEPSEEK_API_KEY and a dedicated DSH_HOME with the candidate installed in headless.")
        rows = []
        self.addCleanup(publish, rows)
        suite = selected_suite()
        for sample in range(1, sample_count() + 1):
            sessions = set()
            for scenario, prompts in suite.items():
                with self.subTest(sample=sample, scenario=scenario):
                    self.run_sample(sample, rows, scenario, prompts, sessions)
        hard = [f"{row['sample']}/{row['scenario']}/{row['phase']}/{issue}" for row in rows
                for issue in row["issues"] if issue not in WARNINGS]
        self.assertFalse(hard, ", ".join(hard))

    def run_sample(self, sample: int, rows: list[dict], scenario: str, prompts: dict, sessions: set) -> None:
        with tempfile.TemporaryDirectory(prefix="rd-dialogue-") as directory:
            root = Path(directory)
            report = root / ARCHIVE / REPORT
            before = 0
            session = None
            for phase, prompt in prompts.items():
                start = time.perf_counter()
                try:
                    turn = run_turn(root, prompt, None if phase == "resume" else session)
                    state = Workspace(root).read()
                    row = measure(phase, turn, state, before, scenario=scenario)
                except (RuntimeError, OSError, ValueError, KeyError, AttributeError, TypeError):
                    # Neither DSH's raw event stream nor the workspace contents belong in CI logs.
                    rows.append(dict(phase=phase, scenario=scenario, sample=sample, aborted=True, issues=["turn_aborted"],
                                     elapsed_s=round(time.perf_counter() - start, 2)))
                    return
                row["sample"] = sample
                rows.append(row)
                row["issues"].extend(protocol_issues(phase, turn, state))
                before = len(state["answers"])
                if phase == "report":
                    if not report.is_file():
                        row["issues"].append("report_file_missing")
                        return
                    text = report.read_text("utf-8")
                    if sum(line.startswith("# ") for line in text.splitlines()) != 1:
                        row["issues"].append("report_title_count")
                    if not report_sources_match(text, state):
                        row["issues"].append("report_sources_mismatch")
                    edited = report.read_bytes() + "\n用户自己的备注。\n".encode("utf-8")
                    report.write_bytes(edited)
                    continue

                if phase == "first":
                    session = turn.session
                    if session in sessions:
                        row["issues"].append("session_reused")
                        return
                    sessions.add(session)
                if phase == "resume":
                    if turn.session == session:
                        row["issues"].append("session_reused")
                    if not report.is_file() or report.read_bytes() != edited:
                        row["issues"].append("user_edit_overwritten")
                elif report.exists():
                    row["issues"].append("premature_report")


if __name__ == "__main__":
    unittest.main(verbosity=2)
