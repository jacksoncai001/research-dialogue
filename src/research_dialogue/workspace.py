"""Persist a conversation and project readable handoff files beside its PDFs."""

import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .quality import infer_study_type

ARCHIVE = "调研记录"
PROGRESS = "进度.md"
HISTORY = "历史.md"
REPORT = "调研报告.md"
SCHEMA = 1
WebEvidenceBasis = Literal["page", "snippet", "abstract", "metadata"]

_METHOD_LABELS = {
    "experiment": ("实验研究", "Experiment"), "observation": ("观察研究", "Observational study"),
    "simulation": ("模拟研究", "Simulation"), "review": ("综述", "Review"),
    "theory": ("理论分析", "Theory"), "benchmark": ("基准测试", "Benchmark"),
}

_WEB_EVIDENCE_LABELS = {
    "page": ("已核对原文位置", "Source location checked"),
    "snippet": ("搜索结果片段", "Search result snippet"),
    "abstract": ("摘要", "Abstract"),
    "metadata": ("题录", "Bibliographic metadata"),
    "unverified": ("旧记录，原文定位未核实", "Earlier record with unverified source location"),
}


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_event(state: dict[str, Any], kind: str, detail: str) -> None:
    state["events"].append({"time": stamp(), "kind": kind, "detail": detail})


def text_for(state: dict[str, Any], chinese: str, english: str) -> str:
    return chinese if state["language"].lower().startswith("zh") else english


def web_evidence_view(item: dict[str, Any]) -> dict[str, Any]:
    item = {**item, "study_type": infer_study_type(item)}
    basis = item.get("basis")
    if basis not in _WEB_EVIDENCE_LABELS or (basis == "page" and not (item.get("locator") or "").strip()):
        return {**item, "basis": "unverified", "recorded_basis": basis}
    return item


def method_label(state: dict, view: dict) -> str:
    labels = _METHOD_LABELS.get(view.get("study_type"))
    return text_for(state, *labels) if labels else ""


def web_evidence_note(state: dict[str, Any], item: dict[str, Any]) -> str:
    view = web_evidence_view(item)
    label = text_for(state, *_WEB_EVIDENCE_LABELS[view["basis"]])
    if method := method_label(state, view):
        label += f" · {method}"
    locator = view.get("locator")
    return f"{label} · {locator}" if locator else label


def active_batch(state: dict[str, Any]) -> dict[str, Any] | None:
    if state["batches"] and state["batches"][-1]["status"] != "closed":
        return state["batches"][-1]
    return None


def open_inquiry(state: dict[str, Any]) -> dict[str, Any] | None:
    if state["inquiries"] and state["inquiries"][-1]["status"] == "open":
        return state["inquiries"][-1]
    return None


def required_inquiry(state: dict[str, Any]) -> bool:
    closed = sum(batch["status"] == "closed" for batch in state["batches"])
    return closed >= 2 and not any(item["required"] for item in state["inquiries"])


def fresh_web_evidence(state: dict[str, Any]) -> list[str]:
    """Use only evidence added after the latest material or inquiry boundary."""
    batch_revision = max((item.get("closed_revision", 0) for item in state["batches"]), default=0)
    inquiry_revision = max((item["opened_revision"] for item in state["inquiries"]), default=0)
    boundary = max(batch_revision, inquiry_revision)
    identifiers = []
    for search in reversed(state["searches"]):
        if search["revision"] <= boundary:
            break
        if search["status"] == "new":
            identifiers.extend(search.get("new_evidence_ids", search["evidence_ids"]))
    return list(dict.fromkeys(identifiers))


def question_id(question: str) -> str:
    # Derive IDs from the original saved text, including for pre-0.1.3 workspaces.
    return "q-" + hashlib.sha256(question.encode("utf-8")).hexdigest()[:16]


def pending_question_items(state: dict[str, Any]) -> list[dict[str, str]]:
    return [{"id": question_id(q), "question": q} for q in state.get("pending_questions", [])]


def next_action(state: dict[str, Any]) -> str:
    batch = active_batch(state)
    if batch is not None:
        return "resume_acquisition" if batch["status"] == "processing" else "wait_for_pdfs"
    if open_inquiry(state) is not None:
        return "wait_for_inquiry_answer"
    if required_inquiry(state):
        return "inquiry_required" if fresh_web_evidence(state) else "search_then_inquire"
    if state["report"]["status"] == "offered":
        return "ask_about_report"
    if state["report"]["status"] == "accepted":
        return "write_report"
    return "answer_questions"


def waiting_papers(state: dict[str, Any]) -> list[dict[str, Any]]:
    batch = active_batch(state)
    if batch is None:
        return []
    return [
        {key: paper.get(key) for key in ("title", "doi", "priority")}
        | {"url": paper.get("url") or paper.get("open_pdf_url")}
        for paper in batch["papers"]
        if paper["status"] == "needs_manual" and not paper.get("received")
    ]


def _download_message(state: dict[str, Any], pending: list[dict[str, Any]], root: Path) -> str:
    lines = []
    for index, paper in enumerate(pending):
        link = paper["url"] or (f"https://doi.org/{paper['doi']}" if paper["doi"] else "")
        title = f"[{paper['title']}]({link})" if link else paper["title"]
        priority = text_for(state, "**优先下载** ", "**Download first** ") if index == 0 else ""
        lines.append(f"- {priority}{title}")
    lines.extend(["", text_for(
        state,
        f"请把 PDF 放到 `{root}`，然后回复「已下载」。我会核对全文并继续回答。",
        f"Place the PDFs in `{root}` and reply “Downloaded”. I’ll check the full texts and continue.",
    )])
    return "\n".join(lines)


def summary(state: dict[str, Any]) -> dict[str, Any]:
    batch = active_batch(state)
    inquiry = open_inquiry(state)
    action = next_action(state)
    report_status = state["report"]["status"]
    result = {
        "topic": state["topic"],
        "scope": state["scope"],
        "language": state["language"],
        "next_action": action,
        "offer_report": False,
        "pending_questions": state.get("pending_questions", []),
        "pending_question_items": pending_question_items(state),
        "latest_questions": [entry["question"] for entry in state["answers"][-3:]],
        "open_questions": inquiry["questions"] if inquiry else [],
        "pending_papers": waiting_papers(state) if batch else [],
        "matched_papers": [
            {"title": paper["title"], "doi": paper.get("doi"), "evidence_id": paper["evidence_id"]}
            for paper in (state["batches"][-1]["papers"] if state["batches"] else [])
            if paper.get("status") == "converted" and paper.get("evidence_id") in state.get("active_pdf_ids", state["pdfs"])
        ],
        "progress": f"{ARCHIVE}/{PROGRESS}",
        "history": f"{ARCHIVE}/{HISTORY}",
        "report": f"{ARCHIVE}/{REPORT}" if report_status == "written" else None,
    }
    return result


_ACTIONS = {
    "resume_acquisition": ("继续检查并下载可获取的资料。", "Resume collecting accessible papers."),
    "wait_for_pdfs": ("等待补充的 PDF，收到后继续讨论。", "Waiting for PDFs before resuming."),
    "search_then_inquire": ("补查公开来源，整理需要澄清的问题。", "Check outside sources before clarifying the scope."),
    "inquiry_required": ("和用户确认调研重点。", "Confirm the focus with the user."),
    "wait_for_inquiry_answer": ("等待用户回复已提出的澄清问题。", "Waiting for answers to the open questions."),
    "ask_about_report": ("等待用户选择整理报告或继续问答。", "The user can choose a report or continue asking."),
    "write_report": ("整理用户已确认需要的报告。", "Prepare the report requested by the user."),
    "answer_questions": ("继续回答用户关心的问题。", "Continue with the user's questions."),
}


def _atomic_text(path: Path, content: str) -> None:
    if path.is_file() and path.read_bytes() == content.encode("utf-8"):
        return
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            output.write(content)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class Workspace:
    """Progress and history are projections. A saved report belongs to its reader."""

    def __init__(self, root: str | Path, topic: str = "", language: str = "zh") -> None:
        self.root = Path(root).expanduser().resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("请选择本次调研的文件夹。 / Choose a directory for the research workspace.")
        self.archive = self.root / ARCHIVE
        self.database = self.archive / ".state.sqlite3"
        for path in (self.archive, self.database):
            if path.resolve() != path:
                raise ValueError("The workspace record directory and database must be local files.")
        if not self.database.is_file() and not topic.strip():
            raise ValueError("请先提供本次调研的主题。 / Provide a topic to open a new workspace.")
        self.archive.mkdir(exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute("CREATE TABLE IF NOT EXISTS workspace (id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL)")
            state = {
                "schema": SCHEMA,
                "revision": 0,
                "topic": topic.strip(),
                "language": language.strip() or "zh",
                "scope": "",
                "events": [],
                "pdfs": {},
                "web": {},
                "searches": [],
                "batches": [],
                "inquiries": [],
                "pending_questions": [],
                "answers": [],
                "report": {"status": "new"},
            }
            if topic.strip():
                record_event(state, "start", topic.strip())
                connection.execute(
                    "INSERT OR IGNORE INTO workspace (id, state) VALUES (1, ?)", (self._encode(state),)
                )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database, timeout=20)

    @staticmethod
    def _encode(state: dict[str, Any]) -> str:
        return json.dumps(state, ensure_ascii=False)

    @staticmethod
    def _load(connection: sqlite3.Connection) -> dict[str, Any]:
        row = connection.execute("SELECT state FROM workspace WHERE id = 1").fetchone()
        if row is None:
            raise ValueError("The workspace has no saved topic.")
        state = json.loads(row[0])
        if state.get("schema") != SCHEMA:
            raise ValueError("This workspace was created with an incompatible version.")
        return state

    def read(self) -> dict[str, Any]:
        with closing(self._connect()) as connection:
            return self._load(connection)

    def current_pdf_records(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Keep earlier versions for history, but never search a replaced or missing file."""
        records = []
        for identifier in state.get("active_pdf_ids", state["pdfs"]):
            record = state["pdfs"][identifier]
            path = self.root / record["filename"]
            try:
                if path.is_symlink() or path.resolve().parent != self.root or not path.is_file():
                    continue
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() == record.get("sha256"):
                        records.append(record)
            except OSError:
                continue
        return records

    @contextmanager
    def edit(self) -> Iterator[dict[str, Any]]:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            state = self._load(connection)
            state["revision"] += 1
            yield state
            connection.execute("UPDATE workspace SET state = ? WHERE id = 1", (self._encode(state),))

    def publish(self) -> dict[str, Any]:
        # Serialize projections with state edits so an older model cannot overwrite a newer handoff.
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            state = self._load(connection)
            view = summary(state)
            if view["next_action"] == "wait_for_pdfs" and view["pending_papers"]:
                view["manual_download_message"] = _download_message(state, view["pending_papers"], self.root)
            if not (self.archive / REPORT).is_file():
                view["report"] = None
            self._write(PROGRESS, self._progress(state, view))
            self._write(HISTORY, self._history(state))
            return view

    def save_report(self, state: dict[str, Any], title: str, content: str) -> None:
        """Save within edit() so a failed replacement leaves the request retryable."""
        if state["report"]["status"] != "accepted":
            raise ValueError("Record the user's choice before creating a report.")
        self._write(REPORT, content)
        state["report"].update(status="written", content=content)
        record_event(state, "report", f"{text_for(state, '已整理报告', 'Saved report')} · {title}")

    def _write(self, filename: str, content: str) -> None:
        path = self.archive / filename
        if path.resolve() != path:
            raise ValueError(f"Cannot write through a linked workspace output: {filename}")
        _atomic_text(path, content)

    @staticmethod
    def _progress(state: dict[str, Any], view: dict[str, Any]) -> str:
        lines = [
            text_for(state, "# 调研进度", "# Research progress"),
            "",
            state["topic"],
            "",
        ]
        if state["scope"]:
            lines.extend([state["scope"], ""])
        lines.extend([text_for(state, "## 接下来", "## Next"), "", text_for(state, *_ACTIONS[view["next_action"]]), ""])
        if view.get("manual_download_message"):
            lines.append(view["manual_download_message"])
        lines.extend(f"- {question}" for question in view["open_questions"])
        if view["pending_questions"]:
            lines.extend(["", text_for(state, "## 待回答", "## Open research questions"), ""])
            lines.extend(f"- {question}" for question in view["pending_questions"])
        if view["latest_questions"]:
            lines.extend(["", text_for(state, "## 最近已回答", "## Recently answered"), ""])
            lines.extend(f"- {question}" for question in view["latest_questions"])
        lines.extend(["", f"[{text_for(state, '查看历史', 'View history')}]({HISTORY})"])
        if view["report"]:
            lines.append(f"[{text_for(state, '查看报告', 'View report')}]({REPORT})")
        return "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def _history(state: dict[str, Any]) -> str:
        lines = [text_for(state, "# 调研历史", "# Research history"), "", state["topic"], ""]
        for event in state["events"]:
            lines.append(f"- {event['time']} · {event['detail']}")
        if state["web"]:
            lines.extend(["", text_for(state, "## 已查来源", "## Sources checked"), ""])
            for identifier, item in state["web"].items():
                note = web_evidence_note(state, item)
                lines.append(f"- `{identifier}` [{item['title']}]({item['url']}) · {note} · {item['finding']}")
        if state["answers"]:
            lines.extend(["", text_for(state, "## 已回答的问题", "## Answered questions"), ""])
        for answer in state["answers"]:
            lines.extend([f"### {answer['question']}", ""])
            if answer.get("displayed_answer"):
                lines.extend([text_for(state, "**DSH 最终回复**", "**Final DSH reply**"), ""])
            lines.extend([answer.get("displayed_answer", answer["answer"]), ""])
            if answer.get("display_status") == "changed":
                lines.extend([text_for(state, "> DSH 最终回复与提交稿有差异，引用前请核对原始资料。",
                                       "> The DSH reply differs from the draft. Check sources before reuse."), ""])
                lines.extend([text_for(state, "提交稿", "Submitted draft"), "", answer["answer"], ""])
            locators = answer.get("evidence_locators") or {}
            for identifier in answer["evidence_ids"]:
                location = locators.get(identifier)
                suffix = f" · {location}" if location else ""
                if identifier in state["web"]:
                    web = state["web"][identifier]
                    note = web_evidence_note(state, web)
                    suffix = "" if location == web.get("locator") else suffix
                    lines.append(f"- `{identifier}` [{web['title']}]({web['url']}) · {note}{suffix}")
                elif identifier in state["pdfs"]:
                    paper = state["pdfs"][identifier]
                    if identifier not in state.get("active_pdf_ids", state["pdfs"]):
                        suffix += text_for(state, " · 历史版本，当前文件已替换或移除", " · Archived version, replaced or removed")
                    lines.append(f"- `{identifier}` {paper['filename']}{suffix}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"
