"""Manage evidence, material requests, clarifying questions, and report choices."""

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Any, get_args
from urllib.parse import quote, urlsplit

from . import papers
from .display import issue_receipt
from .quality import assess_answer, infer_study_type
from .workspace import (
    WebEvidenceBasis,
    Workspace,
    active_batch,
    fresh_web_evidence,
    method_label,
    open_inquiry,
    question_id,
    record_event,
    required_inquiry,
    stamp,
    summary,
    text_for,
    web_evidence_note,
    web_evidence_view,
)

MAX_BATCHES = 3
MAX_INQUIRIES = 2
MAX_INQUIRY_QUESTIONS = 5
REPORT_AFTER = 15


def _compact(value: str | None) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(character for character in value if character.isalnum())


def _doi(value: str | None) -> str:
    value = (value or "").strip().casefold()
    return re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", value)


def _paper_key(paper: dict[str, Any]) -> str:
    return _doi(paper.get("doi")) or _compact(paper.get("title"))


def _match_paper(paper: dict[str, Any], observed: dict[str, Any]) -> bool:
    expected_doi = _doi(paper.get("doi"))
    actual_doi = _doi(observed.get("doi"))
    if expected_doi and actual_doi:
        return expected_doi == actual_doi
    title = _compact(paper.get("title"))
    if not title:
        return False
    # Imported records use the file stem for display when PDF metadata is missing.
    declared = observed.get("pdf_title", observed.get("title"))
    if "pdf_title" not in observed and observed.get("filename") and declared == Path(observed["filename"]).stem:
        declared = None
    if title == _compact(declared):
        return True
    frontmatter = observed.get("frontmatter") or ""
    if len(title) >= 12:
        return title in _compact(frontmatter)
    return any(title == _compact(line) for line in frontmatter.splitlines())


def _evidence(workspace: Workspace, state: dict[str, Any], identifiers: list[str]) -> list[str]:
    unique = list(dict.fromkeys(identifiers))
    missing = [identifier for identifier in unique if identifier not in state["web"] and identifier not in state["pdfs"]]
    if missing:
        raise ValueError("Unknown evidence IDs: " + ", ".join(missing))
    cited_pdfs = set(unique).intersection(state["pdfs"])
    if cited_pdfs:
        current = {record["id"] for record in workspace.current_pdf_records(state)}
        if cited_pdfs - current:
            raise ValueError("A cited PDF has changed or is missing. Sync PDFs and verify the source again.")
    return unique


def _web_identity(finding: dict[str, str]) -> tuple[str, str, str | None, str]:
    return finding["url"], _compact(finding["finding"]), finding.get("basis"), finding.get("locator") or ""


def _already_local(state: dict[str, Any], finding: dict[str, str]) -> bool:
    """A page from a supplied PDF cannot satisfy the outside-evidence requirement."""
    link = finding["url"].split("#", 1)[0]
    for batch in state["batches"]:
        for item in batch["papers"]:
            if item.get("status") != "converted":
                continue
            links = [item.get("url"), item.get("open_pdf_url"), *item.get("attempted_pdf_urls", [])]
            if any(url and url.split("#", 1)[0] == link for url in links):
                return True
    title = _compact(finding["title"])
    for record in state["pdfs"].values():
        if title and title == _compact(record.get("title")):
            return True
        if record.get("doi") and _doi(link) == _doi(record["doi"]):
            return True
    return False


def _question_key(question: str) -> str:
    # A question can include temperatures, decimals, formulae or case-sensitive units.
    text = unicodedata.normalize("NFKC", question).translate(str.maketrans("“”‘’−", "\"\"''-"))
    return " ".join(text.split()).rstrip("。?!").strip()


def save_questions(workspace: Workspace, questions: list[str]) -> None:
    with workspace.edit() as state:
        state.pop("pending_display", None)
        pending = state.setdefault("pending_questions", [])
        known = {_question_key(question) for question in pending}
        known.update(_question_key(entry["question"]) for entry in state["answers"])
        for question in questions:
            identity = _question_key(question)
            if identity and identity not in known:
                pending.append(question.strip())
                known.add(identity)
                record_event(state, "question", f"{text_for(state, '待回答', 'Open question')} · {question.strip()}")


def log_web(
    workspace: Workspace,
    query: str,
    findings: list[dict[str, str]],
    status: str,
    reason: str,
) -> dict[str, Any]:
    if not query.strip():
        raise ValueError("Record the search question or query.")
    if status == "new" and not findings:
        raise ValueError("A new online finding needs its source and its contribution.")
    if status != "new" and not reason.strip():
        raise ValueError("Record what was checked and why the search added no verified information.")
    if status == "unavailable" and findings:
        raise ValueError("Use a successful or no-increment status when recording retrieved sources.")

    with workspace.edit() as state:
        known = {_web_identity(item): key for key, item in state["web"].items()}
        identifiers = []
        new_identifiers = []
        for finding in findings:
            parsed = urlsplit(finding["url"])
            if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("Each finding needs a public HTTP(S) source URL.")
            if not finding["title"].strip() or not finding["finding"].strip():
                raise ValueError("Record a source title and a concrete finding.")
            basis = finding.get("basis", "snippet")
            locator = (finding.get("locator") or "").strip()
            if basis not in get_args(WebEvidenceBasis):
                raise ValueError("Use page, snippet, abstract, or metadata as the evidence basis.")
            if basis == "page" and not locator:
                raise ValueError("Page evidence requires a checked source locator, such as a section or PDF page.")
            finding = {**finding, "basis": basis, "locator": locator, "study_type": infer_study_type(finding)}
            key = _web_identity(finding)
            identifier = known.get(key)
            if identifier is None:
                identifier = f"web-{len(state['web']) + 1}"
                state["web"][identifier] = {**finding, "id": identifier, "retrieved_at": stamp(), "query": query}
                known[key] = identifier
                if not _already_local(state, finding):
                    new_identifiers.append(identifier)
            identifiers.append(identifier)
        if status == "new" and not new_identifiers:
            status = "no_increment"
            reason = reason or text_for(state, "本次只找到已有记录或本地论文，仍需补查外部来源。",
                                        "Only previously recorded or local sources were found.")
        state["searches"].append({
            "query": query, "status": status, "reason": reason, "evidence_ids": identifiers,
            "new_evidence_ids": new_identifiers,
            "time": stamp(), "revision": state["revision"],
        })
        outcome = reason if status != "new" else text_for(state, "已记录新证据。", "Recorded new evidence.")
        record_event(state, "web", f"{text_for(state, '联网检索', 'Online search')} · {query} · {outcome}")
        recorded = [web_evidence_view(state["web"][identifier]) for identifier in identifiers]
    return {**workspace.publish(), "web_status": status, "evidence_ids": identifiers, "web_evidence": recorded}


def _reconcile_batch(
    state: dict[str, Any],
    records: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    finish_batch: bool,
) -> None:
    batch = active_batch(state)
    if batch is None or batch["status"] != "waiting":
        return
    for item in batch["papers"]:
        match = next((paper for paper in records if _match_paper(item, paper)), None)
        if match:
            # The embedded title may be the author's Word filename. Prefer the verified paper title for display.
            if match.get("pdf_title") and re.match(r"^Microsoft Word\s*[-–]", match["pdf_title"], re.I):
                match["title"] = item["title"]
            item.update(received=True, evidence_id=match["id"], status="converted")
            item.pop("reason", None)
        else:
            item.update(received=False, status="needs_manual")
            item.pop("evidence_id", None)
            failure = next((paper for paper in failed if _match_paper(item, paper)), None)
            if failure:
                item["reason"] = failure["reason"]
    unresolved = [item for item in batch["papers"] if item["status"] != "converted"]
    if finish_batch or not unresolved:
        batch["status"] = "closed"
        batch["closed_revision"] = state["revision"]
        label = text_for(state, "资料处理完成", "Material processing complete")
        if unresolved:
            missing = ", ".join(item["title"] for item in unresolved)
            label += text_for(state, "，以下全文仍未核实：", ". Full text still unverified: ") + missing
        record_event(state, "materials_closed", label)


def _offer_report(state: dict[str, Any], user_finished: bool = False) -> bool:
    report = state["report"]
    if report["status"] != "new" or not state["answers"]:
        return False
    if user_finished:
        report["offer_requested"] = True
    if not report.get("offer_requested") and len(state["answers"]) < REPORT_AFTER:
        return False
    if active_batch(state) or open_inquiry(state) or required_inquiry(state):
        return False
    report["status"] = "offered"
    record_event(state, "offer_report", text_for(state, "已提供整理报告的选项。", "Offered to prepare a report."))
    return True


def sync_pdfs(workspace: Workspace, finish_batch: bool = False) -> dict[str, Any]:
    snapshot = workspace.read()
    initial_batch = active_batch(snapshot)
    records, failed = papers.import_pdfs(workspace.root, workspace.archive, snapshot["pdfs"])
    with workspace.edit() as state:
        previously_active = set(state.get("active_pdf_ids", state["pdfs"]))
        imported = [record for record in records if record["id"] not in previously_active]
        state["active_pdf_ids"] = [record["id"] for record in records]
        for record in records:
            state["pdfs"][record["id"]] = record
        if imported:
            detail = ", ".join(record["filename"] for record in imported)
            record_event(state, "pdfs", f"{text_for(state, '已转换 PDF', 'Converted PDFs')} · {detail}")
        batch = active_batch(state)
        if batch and initial_batch and batch["id"] == initial_batch["id"]:
            _reconcile_batch(state, records, failed, finish_batch)
        offered = _offer_report(state)
    return {
        **workspace.publish(),
        "offer_report": offered,
        "imported": [{key: record.get(key) for key in ("id", "filename", "title", "doi", "markdown")} for record in imported],
        "conversion_issues": [{"filename": record["filename"], "reason": record["reason"]} for record in failed],
    }


def _download_url(paper: dict[str, Any]) -> str | None:
    direct = (paper.get("open_pdf_url") or "").strip()
    if direct:
        return direct
    url = (paper.get("url") or "").strip()
    if re.search(r"[./]pdf(?:[?#].*)?$", url, re.I):
        return url
    return papers._arxiv_pdf(_doi(paper.get("doi")), url)


def _queue_new_links(batch: dict[str, Any], selection: list[dict[str, Any]]) -> None:
    for candidate in selection:
        url = _download_url(candidate)
        if not url:
            continue
        matches = [item for item in batch["papers"] if _match_paper(item, candidate)]
        if len(matches) != 1:
            continue
        item = matches[0]
        if item["status"] not in {"needs_manual", "queued"}:
            continue
        if "attempted_pdf_urls" not in item and item["status"] == "needs_manual":
            # Before 0.1.3 a direct PDF in the landing-page field was never tried.
            previous = item.get("open_pdf_url") or papers._arxiv_pdf(_doi(item.get("doi")), item.get("url"))
            item["attempted_pdf_urls"] = [previous] if previous else []
        attempted = item.setdefault("attempted_pdf_urls", [])
        queued = item.setdefault("queued_pdf_urls", [])
        if url not in attempted and url not in queued:
            item["doi"] = item.get("doi") or candidate.get("doi")
            item["url"] = item.get("url") or candidate.get("url")
            queued.append(url)
            item["status"] = "queued"
            batch["status"] = "processing"


def acquire(workspace: Workspace, selection: list[dict[str, Any]]) -> dict[str, Any]:
    # Scan existing files before submitting an acquisition request or starting a download.
    scanned = sync_pdfs(workspace)
    with workspace.edit() as state:
        batch = active_batch(state)
        if batch is None:
            if not selection:
                if scanned["next_action"] in {"search_then_inquire", "inquiry_required"}:
                    return scanned
                raise ValueError("Select papers to acquire, or sync PDFs to resume a material request.")
            known = workspace.current_pdf_records(state)
            unique = {}
            for paper in selection:
                identity = _paper_key(paper)
                if not identity or not paper["title"].strip():
                    raise ValueError("Each requested paper needs a title.")
                if not any(_match_paper(paper, record) for record in known):
                    unique.setdefault(identity, paper)
            if not unique:
                return scanned
            if open_inquiry(state) is not None or required_inquiry(state):
                raise ValueError("Resolve the open clarification before requesting more materials.")
            if len(state["batches"]) >= MAX_BATCHES:
                return {**scanned, "acquisition_status": "closed", "message": text_for(
                    state, "继续使用已取得的资料作答。", "Continue with the evidence already obtained."
                )}
            selected = [
                {**paper, "priority": index, "status": "queued"}
                for index, paper in enumerate(unique.values(), 1)
            ]
            batch = {"id": f"materials-{state['revision']}", "papers": selected, "status": "processing"}
            state["batches"].append(batch)
            record_event(state, "materials_requested", text_for(state, "开始核对补充资料的获取途径。", "Checked access to supplementary papers."))
        _queue_new_links(batch, selection)
        if batch["status"] == "waiting":
            return scanned
        batch_id = batch["id"]

    while True:
        with workspace.edit() as state:
            batch = active_batch(state)
            if batch is None or batch["id"] != batch_id or batch["status"] != "processing":
                break
            item = next((paper for paper in batch["papers"] if paper["status"] == "queued"), None)
            if item is None:
                batch["status"] = "waiting"
                break
            # A file already downloaded in a prior attempt is rediscovered before retrying.
            existing = next((record for record in workspace.current_pdf_records(state) if _match_paper(item, record)), None)
            if existing:
                item.update(status="downloaded", auto_filename=existing["filename"])
            else:
                # A single workspace transaction prevents two sessions requesting the same PDF.
                queued = item.get("queued_pdf_urls", [])
                if queued:
                    item["open_pdf_url"] = queued.pop(0)
                    item["attempted_pdf_urls"].append(item["open_pdf_url"])
                result = papers.download_paper(workspace.root, item)
                item.update(status=result["status"], auto_filename=result.get("path"), reason=result.get("reason", ""))
                if queued and item["status"] == "needs_manual":
                    item["status"] = "queued"
    return sync_pdfs(workspace)


def begin_inquiry(workspace: Workspace, questions: list[str]) -> dict[str, Any]:
    questions = [question.strip() for question in questions]
    if not questions or len(questions) > MAX_INQUIRY_QUESTIONS or not all(questions):
        raise ValueError("Provide one to five focused questions.")
    with workspace.edit() as state:
        current = open_inquiry(state)
        if current is not None:
            if current["questions"] != questions:
                raise ValueError("Wait for the user's answers to the already-open questions.")
        else:
            if active_batch(state) is not None:
                raise ValueError("Finish processing the current materials before opening an inquiry.")
            forced = required_inquiry(state)
            if len(state["inquiries"]) >= MAX_INQUIRIES or (len(state["inquiries"]) == 1 and not forced and len(state["batches"]) < 2):
                return {"next_action": "answer_questions", "inquiry_opened": False}
            evidence = fresh_web_evidence(state)
            if not evidence:
                raise ValueError("Find fresh external evidence first. Try a different source or search for counterexamples.")
            state["inquiries"].append({
                "questions": questions, "status": "open", "required": forced, "opened_revision": state["revision"],
                "evidence_ids": evidence,
            })
            record_event(state, "clarify", text_for(state, "已提出需要用户确认的问题。", "Asked questions that need the user's input."))
    return {**workspace.publish(), "inquiry_opened": True}


def close_inquiry(workspace: Workspace, answer: str, scope: str) -> dict[str, Any]:
    if not answer.strip():
        raise ValueError("Record the user's actual response before closing the inquiry.")
    with workspace.edit() as state:
        current = open_inquiry(state)
        if current is None:
            raise ValueError("There is no open inquiry to close.")
        current.update(status="closed", answer=answer.strip(), scope=scope.strip())
        if scope.strip():
            state["scope"] = scope.strip()
        record_event(state, "scope", f"{text_for(state, '用户回复', 'User response')} · {answer.strip()}")
        offered = _offer_report(state)
    return {**workspace.publish(), "offer_report": offered}


_PDF_PAGE = re.compile(
    r"(?:\bpages?|\bp{1,2}\.?|第)\s*(\d{1,6})(?:\s*[-–—~至]\s*(\d{1,6}))?(?=\s*页|\b)", re.I,
)


def _located_text(workspace: Workspace, record: dict, locator: str) -> str:
    """For the numeric check, use only cited physical pages of the verified conversion."""
    path = papers._evidence_file(workspace.root, record.get("pages"))
    if not path:
        return ""
    try:
        page_bytes = path.read_bytes()
        if hashlib.sha256(page_bytes).hexdigest() != record.get("pages_sha256"):
            return ""
        pages = json.loads(page_bytes)
    except (OSError, ValueError):
        return ""
    if not isinstance(pages, dict):
        return ""
    selected = []
    for match in _PDF_PAGE.finditer(locator):
        first = int(match[1])
        last = int(match[2] or first)
        if first < 1 or last < first or last - first > 20:
            return ""
        for number in range(first, last + 1):
            page = pages.get(str(number))
            if not isinstance(page, str) or not page.strip():
                return ""
            selected.append(page)
    return "\n".join(selected)


def _review(workspace: Workspace, state: dict, item: dict, links: list[str], locators: dict, *, report=False) -> dict:
    sources = []
    missing_page = False
    for key in links:
        if key in state["web"]:
            sources.append(web_evidence_view(state["web"][key]))
            continue
        locator = locators.get(key, "")
        excerpt = _located_text(workspace, state["pdfs"][key], locator)
        if not excerpt:
            missing_page = True
        sources.append({"id": key, "basis": "pdf", "locator": locator, "excerpt": excerpt,
                        "title": state["pdfs"][key].get("title")})
    review = assess_answer(item["question"], item["answer"], sources, check_all_numbers=report,
                           answer_kind=item.get("answer_kind", "auto"))
    if missing_page:
        review["issues"].append("unverified_pdf_page")
    return review


def _reply_text(state: dict, item: dict) -> str:
    """Keep the approved wording and attach one short source without exposing internal IDs."""
    text = item["answer"].strip()
    if "](http" in text:
        return text
    for identifier in item["evidence_ids"]:
        if identifier in state["web"]:
            web = web_evidence_view(state["web"][identifier])
            url = quote(web["url"], safe=":/?&=%#@+;,")
            label = method_label(state, web)
            if web["basis"] == "abstract":
                label = " · ".join(filter(None, [label, text_for(state, "摘要", "Abstract")]))
            label = label or text_for(state, "来源", "Source")
            return f"{text} [{label}]({url})"
        if identifier in state["pdfs"]:
            filename = state["pdfs"][identifier]["filename"]
            locator = item["evidence_locators"].get(identifier, "")
            return f"{text} [PDF]({quote(filename)}) {locator}".strip()
    return text


def record_answers(workspace: Workspace, entries: list[dict[str, Any]], offer_now: bool) -> dict[str, Any]:
    reviews = []
    ready = {}
    revise = []
    with workspace.edit() as state:
        if required_inquiry(state):
            # After a failed supplemental search, allow grounded answers while the
            # mandatory inquiry stays pending until new external evidence arrives.
            latest = state["searches"][-1] if state["searches"] else {}
            closed = state["batches"][-1].get("closed_revision", 0)
            if latest.get("revision", 0) <= closed or fresh_web_evidence(state):
                raise ValueError("Open the focused inquiry before recording another research answer.")
        if not state["searches"]:
            raise ValueError("Log an online search attempt before recording a research answer.")
        known = {_question_key(entry["question"]): entry for entry in state["answers"]}
        originals = {question_id(q): q for q in state.get("pending_questions", [])}
        originals.update({question_id(a["question"]): a["question"] for a in state["answers"]})
        canonical = {_question_key(q): q for q in originals.values()}
        added = False
        for item in entries:
            if item.get("question_id"):
                original = originals.get(item["question_id"])
                if original is None:
                    raise ValueError("Unknown question ID. Use the original ID from pending_question_items.")
                item = {**item, "question": original}
            identity = _question_key(item["question"])
            if not identity or not item["answer"].strip():
                raise ValueError("Provide a substantive question and the answer given to the user.")
            if identity in canonical:
                item = {**item, "question": canonical[identity]}
            elif state.get("pending_questions"):
                raise ValueError("Use the matching question_id from pending_question_items. Register new questions first.")
            links = _evidence(workspace, state, item["evidence_ids"])
            locators = item.get("evidence_locators")
            if locators is None:
                previous = known.get(identity, {}).get("evidence_locators") or {}
                locators = {identifier: locator for identifier, locator in previous.items() if identifier in links}
            else:
                if any(identifier not in links or not locator.strip() for identifier, locator in locators.items()):
                    raise ValueError("Use a nonempty locator for a selected evidence ID.")
                locators = {identifier: locator.strip() for identifier, locator in locators.items()}
            review = _review(workspace, state, item, links, locators)
            reviews.append({"question_id": question_id(item["question"]), **review})
            guidance = [review[key] for key in ("concept_guidance", "evidence_guidance") if review.get(key)]
            if guidance:
                # A failed draft must not close a question, increment the report counter or replace a good answer.
                revise.extend(guidance)
                continue
            if identity not in known:
                known[identity] = {"id": f"answer-{len(state['answers']) + 1}"}
                state["answers"].append(known[identity])
                added = True
                record_event(state, "answer", f"{text_for(state, '已回答', 'Answered')} · {item['question']}")
            for field in ("displayed_answer", "displayed_at", "display_status"):
                known[identity].pop(field, None)
            known[identity].update(item, evidence_ids=links, evidence_locators=locators, quality=review, updated_at=stamp())
            ready[identity] = known[identity]
        state["pending_questions"] = [
            question for question in state.get("pending_questions", []) if _question_key(question) not in known
        ]
        report = state["report"]
        if report["status"] == "offered" and added:
            report["status"] = "continued"
            record_event(state, "report_choice", text_for(state, "继续问答。", "Continued with questions."))
        offered = not revise and _offer_report(state, offer_now)
        state.pop("pending_display", None)
        receipt = None
        if not revise and len(entries) == 1 and ready and not offered:
            item = next(iter(ready.values()))
            receipt = issue_receipt(state, item["id"], _reply_text(state, item))
    result = {**workspace.publish(), "offer_report": offered, "answer_reviews": reviews}
    if receipt:
        result["display_receipt"] = receipt
    if ready:
        result["reply_text"] = "\n\n".join(_reply_text(state, item) for item in ready.values())
    if revise:
        result["revise_required"] = True
        result["review_guidance"] = " ".join(dict.fromkeys(revise)) + text_for(
            state, " 请改正标出的问题，保留原问题 ID 再提交。", " Correct the flagged drafts and resubmit with their original IDs.")
    elif any(review["issues"] for review in reviews):
        result["review_guidance"] = text_for(
            state,
            "发出前检查提示。缩短长句，解释术语，核对数字、页码和适用条件。简答的来源只需短链接。发现问题时沿用原问题 ID 修正一次。检查代码仅内部使用。",
            "Check length, jargon, quantities, pages and scope before replying. If needed revise once using the same "
            "question ID. Keep these checks private.",
        )
    return result


def decide_report(workspace: Workspace, decision: str, reason: str, explicit_request: bool) -> dict[str, Any]:
    with workspace.edit() as state:
        report = state["report"]
        event = "report_choice"
        if decision == "continue" and report["status"] == "offered":
            report["status"] = "continued"
            label = text_for(state, "用户选择继续问答。", "The user chose to continue asking questions.")
        elif decision == "accept":
            if not state["answers"] or (report["status"] != "offered" and not explicit_request):
                raise ValueError("A report requires answered questions and the user's request or acceptance.")
            if open_inquiry(state) or required_inquiry(state) or active_batch(state):
                raise ValueError("Complete the active material or clarification step before preparing the report.")
            if report["status"] == "accepted":
                return summary(state)
            if report["status"] == "written":
                event = "report_update"
                label = text_for(state, "准备更新已保存的报告。", "Preparing an update to the saved report.")
            else:
                label = text_for(state, "用户确认整理报告。", "The user asked to prepare a report.")
            report["status"] = "accepted"
        else:
            raise ValueError("The report choice is no longer pending.")
        record_event(state, event, f"{label} {reason}".strip())
    return workspace.publish()


def _report_body(title: str, markdown: str) -> str:
    """Keep the supplied report title and demote body headings outside code fences."""
    lines = []
    fence = ""
    for line in markdown.strip().splitlines():
        delimiter = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if delimiter:
            if not fence:
                fence = delimiter[1]
            elif delimiter[1].startswith(fence) and not line[delimiter.end():].strip():
                fence = ""
        heading = re.fullmatch(r"( {0,3})#[ \t]+(.+)", line) if not fence else None
        if heading:
            if not lines and re.sub(r"[ \t]+#+[ \t]*$", "", heading[2]).strip() == title:
                continue
            line = f"{heading[1]}## {heading[2]}"
        lines.append(line)
    return "\n".join(lines).strip()


def _report_sources(state: dict[str, Any], identifiers: list[str]) -> list[str]:
    sources = {}
    for identifier in identifiers:
        if identifier in state["web"]:
            item = state["web"][identifier]
            url = item["url"]
            note = web_evidence_note(state, item)
            if url in sources:
                sources[url] += f" · `{identifier}` {note}"
            else:
                sources[url] = f"- `{identifier}` [{item['title']}]({url}) · {note}"
        else:
            filename = state["pdfs"][identifier]["filename"]
            sources[identifier] = f"- `{identifier}` [{filename}](../{quote(filename)})"
    return list(sources.values())


def _report_review(workspace: Workspace, state: dict, text: str, identifiers: list[str]) -> dict:
    # Compare the draft to the original excerpts and cited PDF pages, never to model-written answers.
    locators = {}
    for answer in state["answers"]:
        for key, position in (answer.get("evidence_locators") or {}).items():
            if key in identifiers and key in state["pdfs"]:
                locators[key] = locators.get(key, "") + "\n" + position
    draft = {"question": "\n".join(a["question"] for a in state["answers"]), "answer": text}
    review = _review(workspace, state, draft, identifiers, locators, report=True)
    problems = {"unsupported_number", "fulltext_overclaim", "overgeneralization", "metadata_only",
                "simulation_as_measurement", "correlation_as_causation", "benchmark_overreach",
                "incorrect_heat_direction", "misleading_phase_analogy", "incompatible_quantities"}
    check = {"issues": sorted(problems.intersection(review["issues"])),
             "unmatched_numbers": sorted(review["unmatched_numbers"])}
    for key in ("concept_guidance", "evidence_guidance"):
        if review.get(key):
            check[key] = review[key]
    return check


def write_report(
    workspace: Workspace, title: str, markdown: str, evidence_ids: list[str], review_note: str = "",
) -> dict[str, Any]:
    title = title.strip()
    body = _report_body(title, markdown)
    if not title or len(title.splitlines()) != 1 or not body:
        raise ValueError("Write a report title and its Markdown body.")
    with workspace.edit() as state:
        report = state["report"]
        if report["status"] != "accepted":
            raise ValueError("Record the user's choice before creating a report.")
        identifiers = _evidence(workspace, state, evidence_ids)
        check = _report_review(workspace, state, title + "\n" + body, identifiers)
        review_note = review_note.strip()
        if check["issues"] and (not review_note or report.get("pending_review") != check):
            report["pending_review"] = check
            return {
                "next_action": "review_report", "report_review": check, "saved": False,
                "message": text_for(
                    state,
                    "尚未写入。对照原文删去无依据的数值和过度结论，修正后直接重新提交。不要把数字改写成中文。"
                    "仅当正文已标明推导、假设或确认误报时，重交时在 review_note 说明可核对的理由。",
                    "Not saved. Remove unsupported figures and claims and resubmit. Only use review_note for a "
                    "clearly labeled calculation, assumption or false alarm, with the reason it is justified.",
                ),
            }
        report.pop("pending_review", None)
        report.pop("review_note", None)
        if check["issues"]:
            report["review_note"] = review_note
        lines = [f"# {title}", "", body]
        if identifiers:
            lines.extend(["", text_for(state, "## 来源索引", "## Source index"), ""])
            lines.extend(_report_sources(state, identifiers))
        workspace.save_report(state, title, "\n".join(lines) + "\n")
    return {
        **workspace.publish(),
        "next_action": "return_report",
        "message": text_for(
            state,
            "报告已保存。告知文件位置和适用范围。后续概念追问即使只聊天也用 research_open 和 "
            "research_record_answers 接续记录。只有明确要求修改报告才可再次写入。",
            "Report saved. Share its location and scope. Log follow-ups with research_open and "
            "research_record_answers even for chat only. Only edit the report on explicit request.",
        ),
    }
