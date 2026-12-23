#!/usr/bin/env python3
"""Breaks in the day's list (issue #94).

A break is something to observe (a lunch, a care routine, a short pause), not a task to check off. It
has its own time and a position in the list: `before` names the uid of the top-level task it sits in
front of, or None for the end. The position is an estimate, since tasks aren't time-bound: the list is a
recommended order. Three rules keep it roughly right:

- placing: a break goes before the first task that would start at or after its midpoint, if the tasks
  were done in order (upcoming), or before the first task recorded as started or finished at or after
  its midpoint (past);
- repositioning on start: starting a task directly above or below a break puts the break after the task
  when the time is before the break's midpoint, and before it otherwise;
- budget: breaks still ahead come off the time left, overlaps merged.

Pure functions, so the rules can be tested without a clock. Times are minutes since midnight.
"""
from __future__ import annotations

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DONE = ("done", "dropped", "deferred")


def hhmm(s) -> int | None:
    """Minutes since midnight from HH:MM, or from an ISO 8601 time (older sessions store those)."""
    if not s:
        return None
    s = str(s)
    if "T" in s:
        s = s.split("T", 1)[1][:5]
    try:
        h, m = s.split(":")[:2]
        return int(h) * 60 + int(m[:2])
    except (ValueError, AttributeError):
        return None


def fmt(mins: int) -> str:
    mins = max(0, min(int(mins), 24 * 60 - 1))
    return f"{mins // 60:02d}:{mins % 60:02d}"


def routine(user_blocks: list | None, profile_blocks: list | None, weekday: str) -> list:
    """Today's routine: the person's (user.json) and the profile's protected blocks, combined. A profile
    entry replaces a user entry with the same label; an entry with `days` applies only on those days."""
    merged = {}
    for b in (user_blocks or []) + (profile_blocks or []):
        if not b.get("label") or hhmm(b.get("start")) is None or hhmm(b.get("end")) is None:
            continue
        merged[b["label"]] = b
    out = [b for b in merged.values() if not b.get("days") or weekday in [d.lower()[:3] for d in b["days"]]]
    return sorted(out, key=lambda b: hhmm(b["start"]))


def top_level(tasks: list) -> list:
    """The tasks a break can sit between: sub-tasks render under their parent."""
    return [t for t in tasks if not isinstance(t.get("parent"), int)]


def midpoint(b: dict) -> int:
    return (hhmm(b["start"]) + hhmm(b["end"])) // 2


def place(tasks: list, start: str, end: str, now_min: int, extra: list | None = None) -> str | None:
    """The uid of the task a break from `start` to `end` goes before, or None for the end of the list.
    `extra`: breaks already placed, whose time the projection adds when it passes them."""
    mid = (hhmm(start) + hhmm(end)) // 2
    tops = top_level(tasks)
    if hhmm(end) <= now_min:  # past: go by what was recorded
        for t in tops:
            when = hhmm(t.get("started_at")) if t.get("started_at") else hhmm(t.get("finished_at"))
            if when is not None:
                if when >= mid:
                    return t.get("uid")
            elif t.get("status") not in DONE:
                return t.get("uid")  # not started yet: it comes after
        return None
    cursor = now_min
    ahead = {}
    for b in extra or []:
        if hhmm(b["end"]) > now_min:
            ahead.setdefault(b.get("before"), []).append(hhmm(b["end"]) - hhmm(b["start"]))
    for t in tops:
        cursor += sum(ahead.get(t.get("uid"), []))
        status = t.get("status", "pending")
        if status in DONE:
            continue
        if status == "in_progress":
            started = hhmm(t.get("started_at"))
            begin = started if started is not None else cursor
            if begin >= mid:
                return t.get("uid")
            cursor = max(cursor, begin + (t.get("estimate_min") or 0))
            continue
        if cursor >= mid:
            return t.get("uid")
        cursor += t.get("estimate_min") or 0
    return None


def _next_uid(tasks: list, uid: str) -> str | None:
    tops = [t.get("uid") for t in top_level(tasks)]
    i = tops.index(uid)
    return tops[i + 1] if i + 1 < len(tops) else None


def _top_uid(tasks: list, uid: str) -> str | None:
    """A sub-task stands for its parent."""
    for t in tasks:
        if t.get("uid") == uid:
            p = t.get("parent")
            return tasks[p].get("uid") if isinstance(p, int) and 0 <= p < len(tasks) else uid
    return None


def reposition(breaks: list, tasks: list, started_uid: str, now_min: int) -> list:
    """Apply the rule for a task just started. Returns [(break id, old before, new before)] for what moved."""
    uid = _top_uid(tasks, started_uid)
    if uid is None:
        return []
    nxt = _next_uid(tasks, uid)
    moved = []
    for b in breaks:
        above, below = b.get("before") == uid, b.get("before") == nxt
        if not (above or below):
            continue
        want = nxt if now_min < midpoint(b) else uid  # after the task, or before it
        if b.get("before") != want:
            moved.append((b.get("id"), b.get("before"), want))
            b["before"] = want
    return moved


def task_leaving(breaks: list, tasks: list, uid: str) -> None:
    """Call before a task leaves its place (removed, moved, sent to the backlog): a break in front of it
    stays in its slot, in front of the next top-level task."""
    tops = [t.get("uid") for t in top_level(tasks)]
    if uid not in tops:
        return
    i = tops.index(uid)
    nxt = tops[i + 1] if i + 1 < len(tops) else None
    for b in breaks:
        if b.get("before") == uid:
            b["before"] = nxt


def first_unfinished(tasks: list) -> str | None:
    for t in top_level(tasks):
        if t.get("status") not in DONE:
            return t.get("uid")
    return None


def by_position(tasks: list, breaks: list) -> dict:
    """{index in tasks: [breaks before that task]} plus "end", each list in time order. A break whose task
    is gone goes to the end."""
    index = {t.get("uid"): i for i, t in enumerate(tasks)}
    out = {}
    for b in sorted(breaks, key=lambda b: hhmm(b.get("start")) or 0):
        out.setdefault(index.get(b.get("before"), "end"), []).append(b)
    return out


def minutes_ahead(breaks: list, now_min: int, eod_min: int) -> int:
    """Minutes of break between now and EOD, overlapping breaks counted once."""
    spans = sorted((max(hhmm(b["start"]), now_min), min(hhmm(b["end"]), eod_min)) for b in breaks
                   if hhmm(b.get("start")) is not None and hhmm(b.get("end")) is not None)
    total, cur_s, cur_e = 0, None, None
    for s, e in spans:
        if s >= e:
            continue
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    return total + ((cur_e - cur_s) if cur_e is not None else 0)


def new_id(breaks: list) -> str:
    used = {b.get("id") for b in breaks}
    n = 1
    while f"b{n}" in used:
        n += 1
    return f"b{n}"


def materialise(breaks: list, tasks: list, entries: list, now_min: int) -> list:
    """Add today's routine entries not already in the list, placed in time order. Returns what was added."""
    have = {b.get("label") for b in breaks if b.get("source") == "routine"}
    added = []
    for e in entries:
        if e["label"] in have:
            continue
        b = {"id": new_id(breaks), "label": e["label"], "start": e["start"], "end": e["end"], "source": "routine",
             "before": place(tasks, e["start"], e["end"], now_min, extra=breaks)}
        if e.get("emoji"):
            b["emoji"] = e["emoji"]
        breaks.append(b)
        added.append(b)
    return added
