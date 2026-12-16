"""Compare two completed workspaces, with identical question wording and no content in output."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from research_dialogue.workflow import _review
from research_dialogue.workspace import ARCHIVE


def _windows(events):
    starts, spans = {}, {}
    web = 0
    for event in events:
        kind = event["kind"]
        if kind == "web":
            web += 1
        question = event.get("detail", "").partition(" · ")[2]
        if kind == "question":
            starts.setdefault(question, (event.get("time"), web))
        elif kind == "answer" and question not in spans:
            start, count = starts.get(question, (None, None))
            try:
                seconds = (datetime.fromisoformat(event["time"]) - datetime.fromisoformat(start)).total_seconds()
                if seconds < 0:
                    seconds = None
            except (KeyError, TypeError, ValueError):
                seconds = None
            spans[question] = (seconds, web - count if count is not None else None)
    return spans


def _read(root: Path) -> dict:
    root = root.resolve()
    uri = (root / ARCHIVE / ".state.sqlite3").as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        state = json.loads(db.execute("SELECT state FROM workspace WHERE id=1").fetchone()[0])
    spans = _windows(state["events"])
    # Reuse the current assess_answer rules and verified PDF page excerpts on both versions.
    # Workspace initialization can create files, so supply only the root needed for page reads.
    view = SimpleNamespace(root=root)
    rows = {}
    for n, item in enumerate(state["answers"], 1):
        question = item["question"]
        seconds, web = spans.get(question, (None, None))
        displayed = item.get("displayed_answer")
        evaluated = {**item, "answer": displayed} if displayed else item
        scores = _review(view, state, evaluated, item.get("evidence_ids", []), item.get("evidence_locators") or {})
        rows[question] = {"number": n, "seconds": seconds, "web_events": web,
                          "evaluated": "display" if displayed else "draft",
                          "display_matches_reply": item.get("display_status") == "exact" if displayed else None,
                          **{key: scores[key] for key in ("body_char_count", "char_count", "sentence_count", "issues")}}
    return rows


def compare(old: Path, new: Path, *, ignore_quote_style=False) -> dict:
    left, right = _read(old), _read(new)
    pairs = [{"old": row, "new": right[q]} for q, row in left.items() if q in right]
    if ignore_quote_style:
        table = str.maketrans("“”‘’", "\"\"''")
        def unmatched(rows, other):
            groups = {}
            for question, row in rows.items():
                if question not in other:
                    groups.setdefault(question.translate(table), []).append(row)
            return groups
        a, b = unmatched(left, right), unmatched(right, left)
        # Match only one-to-one leftovers. An exact pair is never counted again.
        for key, rows in a.items():
            if len(rows) == 1 and len(b.get(key, [])) == 1:
                pairs.append({"old": rows[0], "new": b[key][0], "match": "quote_style"})
    result = {"old_answers": len(left), "new_answers": len(right), "matched": len(pairs), "pairs": pairs,
              "displayed": {side: sum(p[side]["evaluated"] == "display" for p in pairs) for side in ("old", "new")}}
    if not pairs:
        result["notice"] = "No identical saved questions were found."
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    parser.add_argument("--ignore-quote-style", action="store_true",
                        help="Also pair unambiguous questions differing only by curly vs straight quotes.")
    args = parser.parse_args()
    try:
        print(json.dumps(compare(args.old, args.new, ignore_quote_style=args.ignore_quote_style), indent=2))
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError):
        parser.error("A workspace database is missing, unreadable or incompatible.")
