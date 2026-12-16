"""Confirm a single DSH reply without treating model output as source material."""

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import sys
import time
from pathlib import Path

from .workspace import ARCHIVE, Workspace, stamp


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _link_spacing(text: str) -> str:
    # A renderer may remove the space before a trailing source. Keep numbers, wording and URLs intact.
    return re.sub(r"\s+(?=\[[^\]\n]+\]\(https?://[^\s]+?\)$)", "", text)


def issue_receipt(state: dict, answer_id: str, reply: str) -> str:
    token = secrets.token_hex(32)
    state["pending_display"] = {
        "answer_id": answer_id, "digest": _digest(token), "expected": _digest(reply.strip()),
        "formatted": _digest(_link_spacing(reply.strip())), "expires": time.time() + 300,
    }
    return token


def record_display(payload: dict) -> None:
    if not isinstance(payload, dict) or not all(
        isinstance(payload.get(k), str) for k in ("workspace", "receipt", "text")
    ):
        raise ValueError("Missing display fields.")
    token = payload["receipt"]
    text = payload["text"].strip()
    root = Path(payload["workspace"])
    if not re.fullmatch("[a-f0-9]{64}", token) or not 0 < len(text) <= 32768 or token in text or re.search(
        r"</?(?:think|analysis|system|tool_call)\b|display_receipt|reply_text|research_record_answers|answer_reviews|revise_required", text, re.I
    ):
        raise ValueError("Invalid display message.")
    if not root.is_absolute() or not (root / ARCHIVE / ".state.sqlite3").is_file():
        raise ValueError("Missing local research workspace.")
    workspace = Workspace(root)
    with workspace.edit() as state:
        pending = state.pop("pending_display", None)
        if not pending or pending["expires"] < time.time() or not hmac.compare_digest(pending["digest"], _digest(token)):
            raise ValueError("Unknown or expired display receipt.")
        answer = next(item for item in state["answers"] if item["id"] == pending["answer_id"])
        answer["displayed_answer"] = text
        answer["displayed_at"] = stamp()
        status = "changed"
        if pending["expected"] == _digest(text):
            status = "exact"
        elif pending.get("formatted") == _digest(_link_spacing(text)):
            status = "formatting"
        answer["display_status"] = status
    workspace.publish()


if __name__ == "__main__":
    try:
        record_display(json.loads(sys.stdin.buffer.read(256 * 1024).decode("utf-8")))
    except (ValueError, OSError, KeyError, StopIteration, sqlite3.Error):
        sys.exit(1)
