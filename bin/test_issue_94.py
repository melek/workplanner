#!/usr/bin/env python3
"""Regression suite for issue #94 — breaks as list items, with a repositioning rule on start.

A break is something to observe in the day's list (a lunch, a care routine, a short pause), not a task to
check off. It has its own time and a position in the list; the position is an estimate, so starting a task
directly above or below a break moves the break to the side of the task its midpoint says it belongs on.

Run: `python3 bin/test_issue_94.py`
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_issue_60_61 import _bootstrap, _write_session, _session, _ok, _run, RENDER  # noqa: E402
import breaks as br  # noqa: E402


def task(uid, title, status="pending", est=30, started_at=None, finished_at=None):
    t = {"uid": uid, "title": title, "status": status, "estimate_min": est, "priority": "medium"}
    if started_at:
        t["started_at"] = started_at
    if finished_at:
        t["finished_at"] = finished_at
    return t


def m(hhmm):
    return br.hhmm(hhmm)


def eight_tasks(est=60):
    return [task(f"t{i}", f"Task {i}", est=est) for i in range(1, 9)]


def lunch(before):
    return {"id": "b1", "label": "Lunch", "start": "12:00", "end": "12:30", "source": "routine", "before": before}


# --- routines ---

def test_routines_combine_and_the_profile_wins_by_label():
    user = [{"label": "Care", "start": "10:00", "end": "12:00"}, {"label": "Lunch", "start": "12:00", "end": "12:30"}]
    prof = [{"label": "Lunch", "start": "13:00", "end": "13:30"}]
    got = br.routine(user, prof, "tue")
    assert [(e["label"], e["start"]) for e in got] == [("Care", "10:00"), ("Lunch", "13:00")]


def test_routines_follow_their_days_and_default_to_every_day():
    user = [{"label": "Gym", "start": "07:00", "end": "08:00", "days": ["mon", "wed"]},
            {"label": "Care", "start": "10:00", "end": "12:00"}]
    assert [e["label"] for e in br.routine(user, [], "sat")] == ["Care"]
    assert [e["label"] for e in br.routine(user, [], "wed")] == ["Gym", "Care"]


# --- placing a break ---

def test_assembly_places_lunch_where_the_tasks_in_order_would_reach_it():
    # Day starts 08:57; 60-minute tasks start 08:57, 09:57, 10:57, 11:57, 12:57 …: t4 would start at 11:57,
    # before lunch's midpoint (12:15), so lunch goes after t4.
    assert br.place(eight_tasks(), "12:00", "12:30", m("08:57")) == "t5"


def test_a_past_break_is_placed_by_finish_times_too():
    # The bug in #94: tasks finished in the afternoon without a recorded start used to sit above the break.
    tasks = [task("a", "A", "done", finished_at="17:34"), task("b", "B", "done", finished_at="15:40"),
             task("c", "C", "blocked"), task("d", "D", "done", finished_at="17:46"),
             task("e", "E", "done", started_at="17:55", finished_at="20:55")]
    assert br.place(tasks, "10:00", "12:00", m("21:00")) == "a"


def test_a_past_break_goes_after_work_done_before_it():
    tasks = [task("a", "A", "done", started_at="09:00", finished_at="09:40"), task("b", "B", "done", finished_at="13:10"),
             task("c", "C")]
    assert br.place(tasks, "10:00", "12:00", m("14:00")) == "b"


# --- the repositioning rule ---

def order(tasks, breaks):
    """The list as labels and task uids, top to bottom."""
    pos = br.by_position(tasks, breaks)
    out = []
    for i, t in enumerate(tasks):
        out += [b["label"] for b in pos.get(i, [])]
        out.append(t["uid"])
    return out + [b["label"] for b in pos.get("end", [])]


def test_starting_the_task_below_a_break_before_its_midpoint_hoists_the_task_above_it():
    tasks = eight_tasks()
    bs = [lunch("t4")]
    br.reposition(bs, tasks, "t4", m("11:40"))
    assert order(tasks, bs)[:6] == ["t1", "t2", "t3", "t4", "Lunch", "t5"]


def test_lunch_hops_forward_past_tasks_started_before_its_midpoint():
    tasks = eight_tasks()
    bs = [lunch("t4")]
    for uid, now in (("t4", "11:00"), ("t5", "12:00"), ("t6", "12:10")):
        br.reposition(bs, tasks, uid, m(now))
    assert order(tasks, bs)[:8] == ["t1", "t2", "t3", "t4", "t5", "t6", "Lunch", "t7"]


def test_lunch_slides_back_before_a_task_started_after_its_midpoint():
    tasks = eight_tasks()
    bs = [lunch("t4")]
    br.reposition(bs, tasks, "t1", m("09:00"))
    br.reposition(bs, tasks, "t2", m("11:40"))  # not adjacent: nothing moves
    assert order(tasks, bs)[:5] == ["t1", "t2", "t3", "Lunch", "t4"]
    br.reposition(bs, tasks, "t3", m("12:30"))
    assert order(tasks, bs)[:5] == ["t1", "t2", "Lunch", "t3", "t4"]
    br.reposition(bs, tasks, "t4", m("13:00"))  # no longer adjacent
    assert order(tasks, bs)[:5] == ["t1", "t2", "Lunch", "t3", "t4"]


def test_a_break_already_on_the_right_side_stays():
    tasks = eight_tasks()
    bs = [lunch("t5")]  # after t4
    assert br.reposition(bs, tasks, "t4", m("11:00")) == []
    assert bs[0]["before"] == "t5"


def test_a_break_at_the_end_is_adjacent_to_the_last_task():
    tasks = eight_tasks()
    bs = [lunch(None)]
    br.reposition(bs, tasks, "t8", m("12:20"))
    assert order(tasks, bs)[-2:] == ["Lunch", "t8"]


# --- the budget ---

def test_breaks_ahead_come_off_the_budget_merged_and_clipped():
    bs = [{"start": "10:00", "end": "12:00"}, {"start": "11:30", "end": "12:30"}, {"start": "09:00", "end": "09:15"}]
    assert br.minutes_ahead(bs, m("11:00"), m("18:00")) == 90  # 11:00–12:30, the past one and overlap not counted twice
    assert br.minutes_ahead(bs, m("13:00"), m("18:00")) == 0


# --- the command line ---

def hm(dt):
    return dt.strftime("%H:%M")


def setup(tasks, config=None, user=None):
    base = tempfile.mkdtemp(prefix="wpl-94-")
    wpl_root, profile_dir = _bootstrap(base)
    if config:
        cfg = json.loads((profile_dir / "config.json").read_text())
        cfg.update(config)
        (profile_dir / "config.json").write_text(json.dumps(cfg))
    if user is not None:
        (wpl_root / "user.json").write_text(json.dumps(user))
    _write_session(profile_dir, tasks)
    env = {"WPL_ROOT": str(wpl_root), "WPL_CHILD": "1", "TZ": "UTC"}
    return base, env, profile_dir, wpl_root


def test_break_routine_materialises_todays_routine_once():
    base, env, prof, _ = setup(eight_tasks(30), config={"protected_blocks": [{"label": "Care", "start": "23:58", "end": "23:59", "emoji": "🐾"}]})
    _ok(base, env, "break", "routine")
    _ok(base, env, "break", "routine")
    bs = _session(prof)["breaks"]
    assert [(b["label"], b["source"]) for b in bs] == [("Care", "routine")]


def test_break_add_move_and_remove():
    base, env, prof, _ = setup(eight_tasks(30))
    _ok(base, env, "break", "add", "Break", "--at", "14:30", "--for", "15m", "--after", "t4")
    b = _session(prof)["breaks"][0]
    assert (b["id"], b["start"], b["end"], b["before"]) == ("b1", "14:30", "14:45", "t5")
    _ok(base, env, "break", "move", "b1", "--after", "t6")
    assert _session(prof)["breaks"][0]["before"] == "t7"
    _ok(base, env, "break", "move", "b1", "--at", "12:24")
    b = _session(prof)["breaks"][0]
    assert (b["start"], b["end"], b["before"]) == ("12:24", "12:39", "t7")
    _ok(base, env, "break", "remove", "b1")
    assert _session(prof)["breaks"] == []


def test_a_taken_break_is_recorded_as_taken():
    base, env, prof, _ = setup(eight_tasks(30))
    _ok(base, env, "break", "add", "Break", "--at", "10:05", "--for", "15m", "--before", "t3", "--taken")
    b = _session(prof)["breaks"][0]
    assert b["source"] == "taken" and b["before"] == "t3"


def test_switch_applies_the_rule():
    now = datetime.now(timezone.utc)
    if now.hour < 2 or now.hour >= 22:
        print("  (skipped near midnight)")
        return
    base, env, prof, _ = setup(eight_tasks(30))
    later = {"id": "b1", "label": "Later", "start": hm(now + timedelta(minutes=60)),
             "end": hm(now + timedelta(minutes=90)), "source": "routine", "before": "t2"}
    s = _session(prof)
    s["breaks"] = [later]
    (prof / "session" / "current-session.json").write_text(json.dumps(s))
    _ok(base, env, "switch", "t2")
    assert _session(prof)["breaks"][0]["before"] == "t3"  # started before its midpoint: the break goes after t2


def test_switch_says_when_it_moved_a_break():
    now = datetime.now(timezone.utc)
    if now.hour < 2 or now.hour >= 22:
        print("  (skipped near midnight)")
        return
    base, env, prof, _ = setup(eight_tasks(30))
    s = _session(prof)
    s["breaks"] = [{"id": "b1", "label": "Later", "start": hm(now + timedelta(minutes=60)),
                    "end": hm(now + timedelta(minutes=90)), "source": "routine", "before": "t2"}]
    (prof / "session" / "current-session.json").write_text(json.dumps(s))
    out = _ok(base, env, "switch", "t2")
    assert "Later (b1) moved after t2" in out, out


def test_the_dashboard_shows_breaks_where_they_are_stored():
    base, env, prof, wpl_root = setup(eight_tasks(30))
    s = _session(prof)
    s["breaks"] = [{"id": "b1", "label": "Lunch", "start": "12:00", "end": "12:30", "emoji": "🍽", "source": "routine", "before": "t3"}]
    (prof / "session" / "current-session.json").write_text(json.dumps(s))
    out = _ok(base, env, script=RENDER)
    rows = [ln for ln in out.splitlines() if "Lunch" in ln or "Task 2" in ln or "Task 3" in ln]
    assert "Task 2" in rows[0] and "Lunch" in rows[1] and "12:00–12:30" in rows[1] and "Task 3" in rows[2], rows


def test_an_unmaterialised_session_still_shows_the_routine_with_the_bug_fixed():
    tasks = [task("a", "Alpha", "done", finished_at="17:34"), task("b", "Beta", "done", finished_at="15:40"),
             task("c", "Gamma", "done", started_at="17:55", finished_at="20:55")]
    now = datetime.now(timezone.utc)
    if now.hour < 21:
        tasks = [task("a", "Alpha", "done", finished_at=hm(now - timedelta(minutes=5))), task("c", "Gamma")]
        start, end = hm(now - timedelta(minutes=50)), hm(now - timedelta(minutes=20))
    else:
        start, end = "10:00", "12:00"
    base, env, prof, _ = setup(tasks, config={"protected_blocks": [{"label": "Care", "start": start, "end": end}]})
    out = _ok(base, env, script=RENDER)
    rows = [ln for ln in out.splitlines() if "Care" in ln or "Alpha" in ln]
    assert "Care" in rows[0] and "Alpha" in rows[1], rows


# --- from review ---

def with_lunch_before(prof, uid):
    s = _session(prof)
    s["breaks"] = [{"id": "b1", "label": "Lunch", "start": "12:00", "end": "12:30", "source": "routine", "before": uid}]
    (prof / "session" / "current-session.json").write_text(json.dumps(s))


def test_removing_the_task_a_break_sits_before_keeps_the_break_in_its_place():
    base, env, prof, _ = setup(eight_tasks(30))
    with_lunch_before(prof, "t3")
    _ok(base, env, "remove", "t3")
    assert _session(prof)["breaks"][0]["before"] == "t4"


def test_deferring_that_task_to_the_backlog_does_too():
    base, env, prof, _ = setup(eight_tasks(30))
    with_lunch_before(prof, "t3")
    _ok(base, env, "backlog", "--from", "t3")
    assert _session(prof)["breaks"][0]["before"] == "t4"


def test_moving_the_task_a_break_sits_before_leaves_the_break_in_its_place():
    base, env, prof, _ = setup(eight_tasks(30))
    with_lunch_before(prof, "t5")
    _ok(base, env, "move", "t5", "--to", "t2")
    assert _session(prof)["breaks"][0]["before"] == "t6"


def test_break_list_only_reads():
    base, env, prof, _ = setup(eight_tasks(30), config={"protected_blocks": [{"label": "Care", "start": "23:58", "end": "23:59"}]})
    before = (prof / "session" / "current-session.json").read_text()
    out = _ok(base, env, "break", "list")
    assert "Care" in out and (prof / "session" / "current-session.json").read_text() == before


def test_a_break_cant_go_before_a_sub_task():
    tasks = eight_tasks(30)
    tasks[3]["parent"] = 2
    base, env, prof, _ = setup(tasks)
    rc, out, err = _run(base, env, "break", "add", "Lunch", "--at", "12:00", "--for", "30m", "--before", "t4")
    assert rc != 0 and "sub-task" in (out + err)


def test_iso_task_times_still_count():
    tasks = [task("a", "A", "done", started_at="2026-12-22T15:40:00", finished_at="2026-12-22T16:00:00"), task("b", "B")]
    assert br.place(tasks, "10:00", "12:00", m("17:00")) == "a"


def test_a_taken_break_without_a_time_just_ended_before_the_next_unfinished_task():
    now = datetime.now(timezone.utc)
    if now.hour < 1:
        print("  (skipped near midnight)")
        return
    tasks = [task("t1", "One", "done", finished_at=hm(now - timedelta(minutes=40))),
             task("t2", "Two", "done", finished_at=hm(now - timedelta(minutes=20))), task("t3", "Three"), task("t4", "Four")]
    base, env, prof, _ = setup(tasks)
    _ok(base, env, "break", "add", "Break", "--for", "15m", "--taken")
    b = _session(prof)["breaks"][0]
    assert b["before"] == "t3" and b["end"] == hm(now) and b["source"] == "taken"


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{'FAILED' if failed else 'passed'}: {failed} failing")
    sys.exit(1 if failed else 0)
