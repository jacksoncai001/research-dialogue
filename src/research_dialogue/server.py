"""The local stdio MCP entry point used by the DSH plugin."""

import argparse
import json
import re
import sys
from importlib.metadata import version
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import papers, workflow
from .quality import concept_guidance
from .workspace import WebEvidenceBasis, Workspace, pending_question_items, text_for, web_evidence_view

mcp = FastMCP(
    "research_dialogue",
    instructions="Open the user-selected workspace and follow the Research Dialogue skill. "
    "For short answers, use the user's language and plain words. research_open with questions already scans PDFs "
    "and supplies recent evidence. For a simple first question use one search, log it immediately, "
    "and stop when supported. Record follow-ups too. Reproduce reply_text. Respect report consent.",
)
LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
NETWORK = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
SEARCH = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)


class WebFinding(BaseModel):
    url: str
    title: str
    finding: str
    basis: WebEvidenceBasis = Field(default="snippet", description="Use page only after checking the source.")
    locator: str = Field(default="", description="For page evidence, record the checked section or PDF page.")
    excerpt: str = Field(default="", max_length=500, description="Optional short original passage supporting a number.")
    study_type: Literal["experiment", "observation", "simulation", "review", "theory", "benchmark", "unknown"] = Field(
        default="unknown", description="Method used by this source. Use unknown for general guidance or unclear methods.",
    )


class Paper(BaseModel):
    title: str
    doi: str | None = None
    url: str | None = None
    open_pdf_url: str | None = None
    access_basis: str | None = None


class Answer(BaseModel):
    question: str
    question_id: str | None = Field(default=None, description="ID from pending_question_items for the original question, even when paraphrased.")
    answer: str = Field(description="Exact plain-language reply body. Keep references in evidence_ids and locators.")
    answer_kind: Literal["auto", "evidence", "explanation", "calculation", "mixed"] = Field(
        default="auto", description="Distinguish a source finding, your explanation, arithmetic from the user's inputs, or a mix.",
    )
    evidence_ids: list[str] = Field(default_factory=list)
    evidence_locators: dict[str, str] | None = Field(
        default=None, description="Map selected evidence IDs to inspected page, table, or section locations.",
    )


def _recent_web(item: dict) -> dict:
    web = web_evidence_view(item)
    source = {k: web.get(k) for k in ("id", "title", "url", "basis", "locator", "study_type")}
    source["finding"] = web["finding"][:420]
    if web.get("excerpt"):
        source["excerpt"] = web["excerpt"][:500]
    return source


def _recent_context(state: dict[str, Any]) -> dict[str, Any]:
    """Only return short, reusable answers with their actual sources after PDF sync."""
    active = set(state.get("active_pdf_ids", []))
    answers, sources = [], {}
    for item in reversed(state["answers"]):
        ids = item["evidence_ids"]
        issues = set(item.get("quality", {}).get("issues", []))
        if issues - {"long_sentence", "too_many_sentences", "jargon"}:
            continue
        if not ids or any(key not in active and key not in state["web"] for key in ids):
            continue
        if len(set(sources).union(ids)) > 6:
            continue  # Full context is available through research_history.
        # Older clients may have saved an incorrect analogy as a clean answer.
        if concept_guidance(item["question"], item["answer"]):
            continue
        for key in ids:
            if key in state["web"]:
                sources[key] = _recent_web(state["web"][key])
            else:
                pdf = state["pdfs"][key]
                sources[key] = {"id": key, "basis": "pdf", "title": pdf["title"], "filename": pdf["filename"]}
        if item.get("display_status") == "changed":
            continue  # Re-check the underlying sources without passing either version off as a verified answer.
        answers.append({
            "question": item["question"], "answer": item["answer"][:500], "evidence_ids": ids,
            "answer_kind": item.get("answer_kind", "auto"),
            "evidence_locators": item.get("evidence_locators") or {},
        })
        if len(answers) == 3:
            break
    return {"recent_answers": answers, "recent_sources": list(sources.values())}


_VERIFY = re.compile(
    r"全文|原文|页码|第\s*\d+\s*页|找论文|下载|逐篇|综述|最新|截至|交叉验证|核实数据|"
    r"full[ -]text|original paper|page\s*\d|latest|as of|systematic review|download|cross.check", re.I,
)


def _plan(start: str, state: dict) -> dict:
    """The host owns web tools. Give one concrete next step without hiding evidence gaps."""
    hints = {
        "single_search": (
            "只先调用一次网页搜索，聚焦直接回答问题的依据。不要并行查其他工具。"
            "立刻用 research_log_web 记录可靠结果，已够定性解释就保存简答。不要为举例查数字或追全文。"
            "仅当网页搜索不可用时改用 research_find_papers(quick=true)。",
            "Run ONE targeted web search alone. Immediately log usable results via research_log_web. "
            "Give a short qualitative answer when supported. Use research_find_papers(quick=true) if web search is unavailable.",
        ),
        "answer_if_supported": (
            "核对已记依据。能回答就结束检索，直接 research_record_answers。仅为关键缺口或矛盾补查。",
            "Stop and call research_record_answers if supported. Check only a material gap or conflict.",
        ),
        "reuse": (
            "优先用下方依据。解释或举例直接 research_record_answers。新事实只补查缺口。",
            "Reuse the evidence below. Record examples and explanations directly. Verify only missing facts.",
        ),
        "verify": (
            "核实用户指定的原文、数据或时效要求。首问仍需联网，查全文先用获取工具并核对具体页码。",
            "Verify the requested data, source pages or freshness. A first question still requires an online search.",
        ),
        "check_gap": (
            "仅有题录或缺少直接依据时，针对尚未解决的问题查证，不能把题名当结论。",
            "Look up only the missing evidence. A title alone does not support a claim.",
        ),
        "new_evidence_required": (
            "正式追问前补查新增外部证据，不能用已有记录代替。",
            "Find new external evidence before the inquiry.",
        ),
        "workflow": ("优先执行 next_action，保留待答问题。", "Follow next_action first. Keep unanswered questions open."),
    }
    return {"lookup_plan": {"start": start, "parallel": False}, "guidance": text_for(state, *hints[start])}


@mcp.tool(annotations=LOCAL)
def research_open(
    workspace: str, topic: str = "", language: str = "zh", questions: list[str] | None = None,
    prepare: bool = False,
) -> dict[str, Any]:
    """Save the user's exact questions including length preferences. With questions or prepare=true this also
    syncs PDFs and supplies recent sources. No extra sync or history call is needed for a simple follow-up."""
    root = Workspace(workspace, topic, language)
    if questions:
        workflow.save_questions(root, questions)
    if not (questions or prepare):
        return root.publish()
    view = workflow.sync_pdfs(root)
    state = root.read()
    recent = _recent_context(state)
    action = view["next_action"]
    if action == "search_then_inquire":
        policy = start = "new_evidence_required"
    elif not state["searches"] or (not state["web"] and not recent["recent_sources"]):
        policy, start = "first_lookup", "single_search"
    elif recent["recent_sources"]:
        policy, start = "reuse_first", "reuse"
    else:
        policy = start = "check_gap"
        # A previous session may have ended between logging evidence and saving the first answer.
        if state["pending_questions"] and not state["answers"]:
            recent["recent_sources"] = [_recent_web(state["web"][key])
                                        for key in state["searches"][-1]["evidence_ids"][:6]]
            if any(s["basis"] in {"snippet", "abstract", "page"} for s in recent["recent_sources"]):
                start = "answer_if_supported"
    if action in {"resume_acquisition", "inquiry_required", "write_report"}:
        start = "workflow"
    elif policy != "new_evidence_required" and any(_VERIFY.search(q) for q in questions or view["pending_questions"]):
        start = "verify"
    return {**view, **recent, "pdfs_synced": True, "search_policy": policy, **_plan(start, state)}


@mcp.tool(annotations=READ)
def research_history(workspace: str) -> dict[str, Any]:
    """Read saved answers, clarification decisions, and evidence without showing the user any quotas."""
    root = Workspace(workspace)
    state = root.read()
    return {
        "topic": state["topic"],
        "scope": state["scope"],
        "pending_questions": state.get("pending_questions", []),
        "pending_question_items": pending_question_items(state),
        "answers": [{**item, "evidence_locators": item.get("evidence_locators") or {}} for item in state["answers"]],
        "clarifications": [
            {key: item.get(key) for key in ("questions", "answer", "scope", "evidence_ids")}
            for item in state["inquiries"]
        ],
        "web_evidence": [web_evidence_view(item) for item in state["web"].values()],
        "local_pdfs": [
            {key: record.get(key) for key in ("id", "filename", "title", "doi", "markdown")}
            for record in root.current_pdf_records(state)
        ],
        "material_requests": [
            {key: paper.get(key) for key in ("title", "doi", "url", "status", "evidence_id")}
            for batch in state["batches"] for paper in batch["papers"]
        ],
        "latest_search": {
            key: value for key, value in state["searches"][-1].items() if key != "revision"
        } if state["searches"] else None,
    }


@mcp.tool(annotations=LOCAL)
def research_log_web(
    workspace: str,
    query: str,
    findings: Annotated[list[WebFinding], Field(max_length=20)],
    status: Literal["new", "no_increment", "unavailable"] = "new",
    reason: str = "",
) -> dict[str, Any]:
    """Log a real online lookup. Cite local PDFs by their own IDs in answers, never as a new web search."""
    root = Workspace(workspace)
    result = workflow.log_web(root, query, [item.model_dump() for item in findings], status, reason)
    if result["next_action"] != "answer_questions":
        start = "new_evidence_required" if result["next_action"] == "search_then_inquire" else "workflow"
    elif any(_VERIFY.search(q) for q in result["pending_questions"]):
        start = "verify"
    elif any(item["basis"] in {"snippet", "abstract", "page"} for item in result["web_evidence"]):
        start = "answer_if_supported"
    else:
        start = "check_gap"
    return {**result, **_plan(start, result)}


@mcp.tool(annotations=SEARCH)
def research_find_papers(
    workspace: str,
    query: str,
    limit: Annotated[int, Field(ge=1, le=15)] = 6,
    quick: bool = False,
) -> dict[str, Any]:
    """Search scholarly indexes. Use quick=true for an introductory lookup. Read abstracts before citing them."""
    Workspace(workspace).read()
    return papers.discover_papers(query, limit, quick=quick)


@mcp.tool(annotations=NETWORK)
def research_acquire(
    workspace: str,
    papers: list[Paper] | None = None,
) -> dict[str, Any]:
    """Download accessible PDFs first, then report outstanding manual papers in priority order. An empty list resumes."""
    selection = [item.model_dump() for item in (papers or [])]
    return workflow.acquire(Workspace(workspace), selection)


@mcp.tool(annotations=LOCAL)
def research_sync_pdfs(workspace: str, finish_batch: bool = False) -> dict[str, Any]:
    """Verify and convert PDFs found in the workspace root. Close an incomplete batch only if the user asks to continue."""
    return workflow.sync_pdfs(Workspace(workspace), finish_batch)


@mcp.tool(annotations=READ)
def research_search_pdfs(
    workspace: str,
    query: str,
    limit: Annotated[int, Field(ge=1, le=20)] = 5,
) -> list[dict[str, Any]]:
    """Find evidence in converted local PDFs, with physical PDF pages when available."""
    root = Workspace(workspace)
    return papers.search_pdfs(root.root, root.current_pdf_records(root.read()), query, limit)


@mcp.tool(annotations=LOCAL)
def research_open_inquiry(workspace: str, questions: Annotated[list[str], Field(min_length=1, max_length=5)]) -> dict[str, Any]:
    """Open focused questions after logging a fresh external finding that adds evidence."""
    return workflow.begin_inquiry(Workspace(workspace), questions)


@mcp.tool(annotations=LOCAL)
def research_close_inquiry(workspace: str, answer: str, scope: str = "") -> dict[str, Any]:
    """Save the user's actual responses and any newly agreed focus before continuing."""
    return workflow.close_inquiry(Workspace(workspace), answer, scope)


@mcp.tool(annotations=LOCAL)
def research_record_answers(workspace: str, answers: list[Answer], offer_now: bool = False) -> dict[str, Any]:
    """Save the actual reply with source IDs, even for chat after a report. Use reply_text verbatim.
    Choose answer_kind. Cite findings, identify your own interpretation, label calculations from user inputs.
    On revise_required follow review_guidance and resubmit via the same question ID. Keep display_receipt private.
    Set offer_now only when the user signals they are done asking for now."""
    return workflow.record_answers(Workspace(workspace), [item.model_dump() for item in answers], offer_now)


@mcp.tool(annotations=LOCAL)
def research_decide_report(
    workspace: str,
    decision: Literal["accept", "continue"],
    reason: str = "",
    explicit_request: bool = False,
) -> dict[str, Any]:
    """Record the user's report choice. Mark explicit_request only when they directly ask for a report."""
    return workflow.decide_report(Workspace(workspace), decision, reason, explicit_request)


@mcp.tool(annotations=LOCAL)
def research_write_report(
    workspace: str, title: str, markdown: str, evidence_ids: list[str], review_note: str = "",
) -> dict[str, Any]:
    """Save an accepted Markdown report. On review_report no write occurred. Fix the draft and retry.
    Use review_note only after review for a documented calculation, assumption or false positive."""
    return workflow.write_report(Workspace(workspace), title, markdown, evidence_ids, review_note)


def main() -> None:
    parser = argparse.ArgumentParser(prog="research-dialogue-mcp")
    parser.add_argument("--doctor", action="store_true", help="print local executable and dependency versions")
    options = parser.parse_args()
    if options.doctor:
        print(json.dumps({
            "python": sys.version.split()[0],
            "dependencies": {package: version(package) for package in ("mcp", "markitdown", "pypdf")},
            "transport": "stdio",
        }))
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
