"""Shortening the result of an operation until its reader accepts it: the longest repair diffs, the oldest log lines
and the ends of long findings give way.

``excess`` answers how many bytes the document holding them is over its limit now.
"""

from __future__ import annotations

from typing import Callable

SHORTENED_DIFF_NOTE = (
    "Diff shortened to fit the executor's reply: "
    "applying makes the whole change, not only the part shown."
)


def shorten_diffs(repairs, excess: Callable[[], int]) -> None:
    """The longest diff gives way first, cut at a line end, and its repair's note says so."""
    repairs = [
        repair for repair in repairs or []
        if isinstance(repair, dict) and isinstance(repair.get("diff"), str) and repair["diff"]
    ]
    while repairs:
        over = excess()
        if over <= 0:
            break
        repair = max(repairs, key=lambda item: len(item["diff"]))
        note = str(repair.get("note") or "")
        if SHORTENED_DIFF_NOTE not in note:
            repair["note"] = f"{note}; {SHORTENED_DIFF_NOTE}" if note else SHORTENED_DIFF_NOTE
            continue
        kept = repair["diff"][: max(0, len(repair["diff"]) - over)]
        repair["diff"] = kept[: kept.rfind("\n") + 1]
        if not repair["diff"]:
            repairs.remove(repair)


def shorten_findings(findings, excess: Callable[[], int]) -> None:
    """The ends of the longest texts give way, all to the same length; every finding keeps its name and level."""
    for length in (1000, 500, 250, 120, 60, 20):
        if excess() <= 0:
            return
        for finding in findings or []:
            for key in ("message", "fix"):
                if len(finding.get(key) or "") > length:
                    finding[key] = finding[key][:length].rstrip("…") + "…"


def shorten_logs(result: dict, excess: Callable[[], int]) -> None:
    """The oldest lines of ``result["logs"]`` give way.

    JSON escapes non-ASCII text to six bytes a character, so a tail that is under
    the character cap can still be over the limit.
    """
    text = result["logs"]
    while text:
        over = excess()
        if over <= 0:
            break
        text = text[max(1, over // 6 + 1):]
        newline = text.find("\n")
        # From the next whole line on; of one long last line, its end.
        text = text[newline + 1:]
        result["logs"] = text
