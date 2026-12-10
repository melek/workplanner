#!/usr/bin/env python3
"""Render the workplanner dashboard from current-session.json.

Resolves the target profile using the same precedence chain as
transition.py (CLI flag / $WPL_PROFILE / cwd-based match), falling back
to the legacy ``active`` symlink only for manual invocations from a
path that no profile claims. Writes dashboard-view.txt (atomic: .tmp
then mv) under the resolved profile root.

Python 3.9+ stdlib only.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

WPL_ROOT = Path(os.environ["WPL_ROOT"]) if os.environ.get("WPL_ROOT") else Path.home() / ".workplanner"


# Import profile resolution from transition.py so render_dashboard.py honours
# the same precedence chain (CLI flag / $WPL_PROFILE / cwd-based match) rather
# than blindly following the `active` symlink. This is the split-brain fix
# from issue #16: the parent `wpl` invocation may have resolved profile A via
# cwd, but if we read `active` here we render dashboard for profile B.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from transition import (  # noqa: E402
        resolve_profile_root as _transition_resolve_profile_root,
        _find_profile_by_name,
        _resolve_by_cwd,
        _iter_profile_dirs,
        _profile_workspaces,
        _normalize_path,
    )
    _HAS_TRANSITION = True
except ImportError:
    _HAS_TRANSITION = False


def _active_symlink_fallback():
    """Last-resort: the `active` symlink. Used only when path-based resolution
    fails and no override is in scope. Preserves backward-compat with manual
    invocations outside any declared workspace."""
    active = WPL_ROOT / "profiles" / "active"
    if active.is_symlink() and active.resolve().is_dir():
        return active.resolve()
    if active.is_dir() and not active.is_symlink():
        return active
    return None


def resolve_active_profile():
    """Resolve the target profile, matching transition.py's precedence.

    Order:
      1. ``$WPL_PROFILE`` env var (set by ``transition.py::render()`` before
         spawning us as a subprocess, or set by the user for their shell).
      2. Path-based match against each profile's declared ``workspaces``.
      3. Single-profile-without-workspaces fallback.
      4. Legacy ``active`` symlink — kept so manual invocations from an
         unassociated cwd don't break.
    """
    # (1) env var override — parent `wpl` invocation threads its resolved
    #     profile name through to us this way.
    override = os.environ.get("WPL_PROFILE", "").strip() or None
    if override and _HAS_TRANSITION:
        target = _find_profile_by_name(override)
        if target is not None:
            return target
        # Fall through: a bad override name shouldn't silently fall through
        # to the wrong profile — but we also don't want to crash the render,
        # which is called as a side-effect of every mutation. Let the next
        # tier handle it; worst case we render the legacy active.

    # (2) cwd-based path match
    if _HAS_TRANSITION:
        matched, _ws = _resolve_by_cwd()
        if matched is not None:
            return matched

        # (3) single-profile fallback (mirror transition.py)
        all_profiles = list(_iter_profile_dirs())
        if len(all_profiles) == 1 and not _profile_workspaces(all_profiles[0]):
            return all_profiles[0]

    # (4) legacy symlink fallback
    return _active_symlink_fallback()


def get_paths():
    root = resolve_active_profile()
    if root is None:
        return None
    return {
        "session": root / "session" / "current-session.json",
        "config": root / "config.json",
        "dashboard": root / "session" / "dashboard-view.txt",
        "events": root / "session" / "events.json",
        "backlog": root / "backlog.json",
    }


def _get_path(key):
    """Return a single path by key, or None if no active profile."""
    paths = get_paths()
    if paths is None:
        return None
    return paths[key]


# Module-level __getattr__ for dynamic path resolution.
# dashboard_tui.py imports rd.SESSION, rd.EVENTS, rd.DASHBOARD as Path objects.
# These are resolved on each attribute access so they always reflect the active profile.
_SENTINEL = Path("/dev/null")

def __getattr__(name):
    _map = {"SESSION": "session", "EVENTS": "events", "DASHBOARD": "dashboard"}
    if name in _map:
        p = _get_path(_map[name])
        return p if p is not None else _SENTINEL
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

RESET = "\033[0m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
DIM = "\033[2m"
CYAN = "\033[36m"
ORANGE = "\033[38;5;203m"
UNDERLINE = "\033[4m"

STATUS_ICON = {
    "done": f"{GREEN}[x]{RESET}",
    "in_progress": f"{YELLOW}[\u25b6]{RESET}",
    "dispatched": f"{YELLOW}[\u21c4]{RESET}",
    "pending": "[ ]",
    "blocked": f"{CYAN}[!]{RESET}",
    "deferred": f"{CYAN}[~]{RESET}",
    "dropped": f"{CYAN}[\u2717]{RESET}",
}


def _status_key(task):
    """Return the icon key for a task, accounting for dispatched flag."""
    if task.get("dispatched") and task.get("status") == "in_progress":
        return "dispatched"
    return task.get("status", "pending")


# ── Helpers ──────────────────────────────────────────────────────────


def parse_hhmm(s):
    """Parse 'HH:MM' or an ISO 8601 timestamp to total minutes since midnight."""
    if not s:
        return None
    if "T" in s:
        dt = datetime.fromisoformat(s)
        return dt.hour * 60 + dt.minute
    parts = s.split(":")
    return int(parts[0]) * 60 + int(parts[1])


def fmt_duration(mins):
    """Format minutes as Xm or XhYm."""
    if mins is None:
        return ""
    mins = int(mins)
    if mins >= 60:
        h = mins // 60
        m = mins % 60
        return f"{h}h{m:02d}m" if m else f"{h}h"
    return f"{mins}m"


def elapsed_minutes(started_at_str):
    """Wall-clock minutes from HH:MM to now."""
    if not started_at_str:
        return 0
    try:
        now = datetime.now()
        parts = started_at_str.split(":")
        start = now.replace(hour=int(parts[0]), minute=int(parts[1]), second=0, microsecond=0)
        diff = now - start
        return max(0, int(diff.total_seconds() / 60))
    except Exception:
        return 0


def _get_idle_periods(date_str):
    """Parse pmset log for display off/on periods on the given date.
    Returns list of (off_dt, on_dt) tuples. on_dt is None if still off."""
    try:
        result = subprocess.run(
            ["pmset", "-g", "log"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return []
    except Exception:
        return []

    periods = []
    off_time = None
    for line in result.stdout.splitlines():
        if "Display is turned off" in line or "Display is turned on" in line:
            m = re.match(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", line)
            if not m:
                continue
            ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            if ts.strftime("%Y-%m-%d") != date_str:
                continue
            if "Display is turned off" in line:
                off_time = ts
            elif "Display is turned on" in line and off_time is not None:
                periods.append((off_time, ts))
                off_time = None
    if off_time is not None:
        periods.append((off_time, None))
    return periods


def _idle_minutes_in_range(start_dt, end_dt, idle_periods):
    """Sum idle minutes overlapping [start_dt, end_dt]."""
    if end_dt is None:
        end_dt = datetime.now()
    total = 0
    for off, on in idle_periods:
        if on is None:
            on = datetime.now()
        clip_start = max(off, start_dt)
        clip_end = min(on, end_dt)
        if clip_start < clip_end:
            total += (clip_end - clip_start).total_seconds() / 60
    return int(total)


def active_elapsed_minutes(started_at_str, idle_periods):
    """Elapsed minutes minus idle overlap. Returns (active, idle)."""
    wall = elapsed_minutes(started_at_str)
    if not idle_periods or not started_at_str:
        return wall, 0
    try:
        now = datetime.now()
        parts = started_at_str.split(":")
        start = now.replace(hour=int(parts[0]), minute=int(parts[1]), second=0, microsecond=0)
        idle = _idle_minutes_in_range(start, now, idle_periods)
        return max(0, wall - idle), idle
    except Exception:
        return wall, 0


def assign_ids(tasks):
    """Assign positional IDs (t1, t2, ...) to tasks. Mutates in place."""
    for i, t in enumerate(tasks):
        t["id"] = f"t{i + 1}"


def get_parent_id(t):
    """Get parent display ID from a task's 'parent' field (index into tasks array)."""
    idx = t.get("parent")
    if idx is None:
        return None
    return f"t{idx + 1}"


def load_config():
    """Load config.json, returning empty dict on failure."""
    config_path = _get_path("config")
    if config_path is None:
        return {}
    try:
        with open(config_path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def apply_profile_timezone(config=None):
    """Use the profile's timezone for every datetime.now() here (#82).

    Task times are stored in the profile timezone; comparing them with
    the system clock skewed the dashboard when the two differ.
    """
    tz_name = (config if config is not None else load_config()).get("timezone")
    if not tz_name:
        # Same user.json fallback as the CLI's load_config().
        try:
            root = Path(os.environ.get("WPL_ROOT") or (Path.home() / ".workplanner"))
            tz_name = json.loads((root / "user.json").read_text()).get("timezone")
        except (OSError, ValueError, AttributeError):
            tz_name = None
    if not tz_name:
        return
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz_name)
    except Exception:
        return
    os.environ["TZ"] = tz_name
    import time as _time
    if hasattr(_time, "tzset"):
        _time.tzset()


# ── Events / Alerts ──────────────────────────────────────────────────


def _load_events():
    events_path = _get_path("events")
    if events_path is None:
        return []
    try:
        with open(events_path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save_events(events):
    events_path = _get_path("events")
    if events_path is None:
        return
    tmp = str(events_path) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(events, f, indent=2)
    os.rename(tmp, str(events_path))


def _active_events(events):
    now = datetime.now()
    active = []
    for ev in events:
        if ev.get("dismissed"):
            continue
        ttl = ev.get("ttl_min")
        if ttl is not None:
            try:
                created = datetime.fromisoformat(ev["created_at"])
                if now > created + timedelta(minutes=ttl):
                    continue
            except (ValueError, KeyError):
                continue
        active.append(ev)
    return active


def _prune_expired(events):
    now = datetime.now()
    kept = []
    for ev in events:
        if ev.get("dismissed"):
            kept.append(ev)
            continue
        ttl = ev.get("ttl_min")
        if ttl is not None:
            try:
                created = datetime.fromisoformat(ev["created_at"])
                if now > created + timedelta(minutes=ttl):
                    continue
            except (ValueError, KeyError):
                continue
        kept.append(ev)
    return kept


def _parents_with_children(tasks):
    parents = set()
    for t in tasks:
        pid = get_parent_id(t)
        if pid:
            parents.add(pid)
    return parents


def _countable_tasks(tasks):
    parents = _parents_with_children(tasks)
    return [t for t in tasks if t["id"] not in parents]


def _detect_alerts(session, existing_events, idle_periods=None):
    now = datetime.now()
    existing_ids = {ev["id"] for ev in existing_events}
    new_events = []
    tasks = session.get("tasks", [])
    eod = session.get("eod_target", "17:00")

    for t in tasks:
        if t.get("status") != "in_progress":
            continue
        est = t.get("estimate_min")
        if not est:
            continue
        if idle_periods:
            el, _ = active_elapsed_minutes(t.get("started_at"), idle_periods)
        else:
            el = elapsed_minutes(t.get("started_at"))
        if el > est * 1.5:
            eid = f"overrun_{t['id']}"
            if eid not in existing_ids:
                new_events.append({
                    "id": eid,
                    "type": "warning",
                    "message_template": "overrun",
                    "message": "",
                    "task_id": t["id"],
                    "created_at": now.isoformat(timespec="seconds"),
                    "ttl_min": 30,
                    "dismissed": False,
                })

    eod_min = parse_hhmm(eod)
    now_min = now.hour * 60 + now.minute
    time_left = max(0, eod_min - now_min) if eod_min else 0

    countable = _countable_tasks(tasks)
    remaining_min = sum(
        t.get("estimate_min", 0) or 0
        for t in countable
        if t.get("status") in ("pending", "in_progress", "blocked")
    )

    if remaining_min > 0 and remaining_min > time_left:
        eid = f"budget_shortfall_{now.strftime('%H')}"
        if eid not in existing_ids:
            new_events.append({
                "id": eid,
                "type": "alert",
                "message_template": "budget_shortfall",
                "message": "",
                "created_at": now.isoformat(timespec="seconds"),
                "ttl_min": 60,
                "dismissed": False,
            })

    return new_events


def _overrun_message(task_id, session, idle_periods=None):
    if not task_id:
        return None
    for t in session.get("tasks", []):
        if t["id"] == task_id and t.get("status") == "in_progress":
            est = t.get("estimate_min")
            if not est:
                return None
            if idle_periods:
                el, _ = active_elapsed_minutes(t.get("started_at"), idle_periods)
            else:
                el = elapsed_minutes(t.get("started_at"))
            if el > est * 1.5:
                return f"{task_id} over estimate ({el}m/{est}m)"
    return None


def _budget_shortfall_message(session):
    tasks = session.get("tasks", [])
    eod = session.get("eod_target", "17:00")
    eod_min = parse_hhmm(eod)
    now = datetime.now()
    now_min = now.hour * 60 + now.minute
    time_left = max(0, eod_min - now_min) if eod_min else 0
    countable = _countable_tasks(tasks)
    remaining_min = sum(
        t.get("estimate_min", 0) or 0
        for t in countable
        if t.get("status") in ("pending", "in_progress", "blocked")
    )
    if remaining_min > 0 and remaining_min > time_left:
        return f"~{fmt_duration(remaining_min)} of tasks, {fmt_duration(time_left)} until EOD"
    return None


def _render_alerts(events, session=None, idle_periods=None):
    active = _active_events(events)
    if not active:
        return []
    lines = []
    for ev in active:
        msg = ev.get("message") or ""
        template = ev.get("message_template")
        if template == "budget_shortfall" and session:
            msg = _budget_shortfall_message(session)
            if not msg:
                continue
        elif template == "overrun" and session:
            msg = _overrun_message(ev.get("task_id"), session, idle_periods)
            if not msg:
                continue
        if msg:
            lines.append(f"  {ORANGE}! {msg}{RESET}")
    return lines


# ── Protected blocks ─────────────────────────────────────────────────


def _protected_block_minutes(config, now_min, eod_min):
    """Sum protected-block minutes between now and EOD."""
    total = 0
    for block in config.get("protected_blocks", []):
        b_start = parse_hhmm(block.get("start"))
        b_end = parse_hhmm(block.get("end"))
        if b_start is None or b_end is None:
            continue
        # Clip to [now, eod]
        clip_start = max(b_start, now_min)
        clip_end = min(b_end, eod_min)
        if clip_start < clip_end:
            total += clip_end - clip_start
    return total


def _find_block_insert_position(tasks, block_start_min, block_end_min=None):
    """Determine the task index where a protected block separator should be inserted.

    A block that has already ended is anchored by recorded times: it goes
    before the first task started at or after its end, else before the
    remaining (not-done) work. Projecting from estimates would keep moving
    a past block as the day goes on (issue #2).

    A current or upcoming block walks forward through tasks, accumulating
    wall-clock time from started_at of the first in_progress task (or
    current time for pending tasks). The block goes between the last task
    that finishes before the block and the first that finishes after.
    """
    now_min = datetime.now().hour * 60 + datetime.now().minute
    if block_end_min is not None and block_end_min <= now_min:
        for i, t in enumerate(tasks):
            started = parse_hhmm(t.get("started_at"))
            if started is not None and started >= block_end_min:
                return i
        for i, t in enumerate(tasks):
            if t.get("status") != "done":
                return i
        return len(tasks)

    # Insert before the first pending task whose cumulative start would
    # fall after the block start time.
    cursor = now_min
    for i, t in enumerate(tasks):
        status = t.get("status", "pending")
        if status == "done":
            # Done tasks are in the past, skip
            continue
        if status == "in_progress":
            # Current task — its start is known
            started = parse_hhmm(t.get("started_at"))
            if started is not None:
                cursor = started + (t.get("estimate_min") or 0)
            else:
                cursor = now_min + (t.get("estimate_min") or 0)
            if cursor > block_start_min:
                return i
            continue
        # pending / blocked / deferred
        if cursor >= block_start_min:
            return i
        cursor += t.get("estimate_min") or 0
        if cursor > block_start_min:
            return i
    return len(tasks)


def _block_separator(block):
    emoji = block.get("emoji", "")
    prefix = f" {emoji}" if emoji else ""
    return (f"──{prefix} {block.get('start', '')}–{block.get('end', '')} "
            f"{block.get('label', '')} ──")


# ── Task rendering ───────────────────────────────────────────────────


def _task_right(t, idle_periods=None):
    """Right-side status/timing string for a task line."""
    status = t.get("status", "pending")
    if status == "done":
        actual = t.get("actual_min")
        if actual is not None:
            return f"  {GREEN}{fmt_duration(actual)}{RESET}"
        return f"  {GREEN}done{RESET}"
    elif status == "in_progress":
        est = t.get("estimate_min")
        notes = t.get("notes") or ""
        if "agent" in notes.lower() or "parallel" in notes.lower():
            return f"  {YELLOW}~ agent{RESET}"
        active, idle = active_elapsed_minutes(t.get("started_at"), idle_periods)
        idle_tag = f" {DIM}(-{idle}m idle){RESET}" if idle > 0 else ""
        if est:
            over = active > est
            color = RED if over else YELLOW
            return f"  {color}{active}m/{est}m{RESET}{idle_tag}"
        return f"  {YELLOW}{active}m{RESET}{idle_tag}"
    elif status == "pending":
        est = t.get("estimate_min")
        if est:
            return f"  ~{fmt_duration(est)}"
        return ""
    elif status == "blocked":
        return f"  {CYAN}blocked{RESET}"
    elif status == "deferred":
        return f"  {CYAN}deferred{RESET}"
    elif status == "dropped":
        return f"  {CYAN}dropped{RESET}"
    return ""


def _ref_tag(t):
    """The task's ref tag. When the task has a url, the tag is underlined to
    mark the row as clickable (tmux binding + `wpl open --line`, #87); a task
    with a url but no ref gets an underlined arrow instead."""
    ref = t.get("ref")
    if not t.get("url"):
        return f" [{ref}]" if ref else ""
    return f" {UNDERLINE}[{ref}]{RESET}" if ref else f" {UNDERLINE}\u2197{RESET}"


def _render_children(lines, children, idle_periods=None):
    for i, child in enumerate(children):
        is_last = (i == len(children) - 1)
        connector = "\u2514\u2500\u2500" if is_last else "\u251c\u2500\u2500"
        c_icon = STATUS_ICON.get(_status_key(child), "?")
        c_title = child["title"]
        ref_tag = _ref_tag(child)
        c_right = _task_right(child, idle_periods)
        lines.append(f" {connector} {c_icon}  {child['id']:<5}{c_title}{ref_tag}{c_right}")


# ── Main render ──────────────────────────────────────────────────────


def _closed_label(date_str):
    """'Session closed', qualified by how long ago when not today."""
    try:
        days = (datetime.now().date() - datetime.strptime(date_str, "%Y-%m-%d").date()).days
    except ValueError:
        return "Session closed"
    if days <= 0:
        return "Session closed"
    if days == 1:
        return "Session closed yesterday"
    return f"Session closed {days} days ago"


def render(session, config=None, idle_periods=None):
    if config is None:
        config = {}
    tasks = session.get("tasks", [])
    assign_ids(tasks)
    date_str = session.get("date", "")
    week = session.get("week", "")
    eod = session.get("eod_target", "18:00")

    # Parse date for header
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        header_date = dt.strftime("%a %d %b")
    except Exception:
        header_date = date_str

    now_clock = datetime.now().strftime("%H:%M")
    # Append resolved profile name to the header. Uses the same resolver
    # the rest of this module uses (not the `active` symlink) so the
    # header reflects whichever profile's state we actually rendered.
    profile_name = ""
    resolved = resolve_active_profile()
    if resolved is not None:
        profile_name = f" [{resolved.name}]"
    closed_tag = "  CLOSED" if session.get("checkpoint") == "closed" else ""
    header = f" WORKPLAN  {header_date} \u2014 {week}{profile_name}{closed_tag}"
    cols = int(os.environ.get("COLUMNS", 0)) or shutil.get_terminal_size((50, 24)).columns
    pad = max(0, cols - len(header) - len(now_clock))
    header = f"{header}{' ' * pad}{DIM}{now_clock}{RESET}"

    lines = [header, "\u2500" * 29]

    # Determine protected block insert positions. A position may hold
    # several blocks, and a position that lands on a sub-task moves to the
    # next top-level task, since separators render between top-level rows.
    protected_blocks = config.get("protected_blocks", [])
    block_inserts = {}  # task_index -> [block info, ...] in start order
    for block in sorted(protected_blocks, key=lambda b: parse_hhmm(b.get("start")) or 0):
        b_start = parse_hhmm(block.get("start"))
        if b_start is None:
            continue
        pos = _find_block_insert_position(tasks, b_start, parse_hhmm(block.get("end")))
        while pos < len(tasks) and get_parent_id(tasks[pos]) is not None:
            pos += 1
        block_inserts.setdefault(pos, []).append(block)

    # Group tasks: parent/child via 'parent' field
    parent_children = {}
    standalone = []
    for t in tasks:
        pid = get_parent_id(t)
        if pid:
            parent_children.setdefault(pid, [])
            parent_children[pid].append(t)
        else:
            standalone.append(t)

    # Map standalone tasks to their original indices for block insertion
    standalone_indices = []
    for t in tasks:
        if get_parent_id(t) is None:
            standalone_indices.append(tasks.index(t))

    # Render each standalone task, inserting protected block separators
    for si, t in enumerate(standalone):
        orig_idx = standalone_indices[si] if si < len(standalone_indices) else si

        # Check if protected blocks go before this task
        for block in block_inserts.get(orig_idx, []):
            lines.append(_block_separator(block))

        tid = t["id"]
        has_children = tid in parent_children

        if has_children:
            children = parent_children[tid]
            all_done = all(c["status"] in ("done", "dropped") for c in children)
            any_in_progress = any(c["status"] == "in_progress" for c in children)
            if all_done:
                icon = STATUS_ICON["done"]
            elif any_in_progress:
                icon = STATUS_ICON["in_progress"]
            else:
                icon = STATUS_ICON["pending"]
            ref_tag = _ref_tag(t)
            lines.append(f" {icon}  {tid:<4} {t['title']}{ref_tag}")
            _render_children(lines, children, idle_periods)
        else:
            icon = STATUS_ICON.get(_status_key(t), "?")
            ref_tag = _ref_tag(t)
            title = t["title"] + ref_tag
            right = _task_right(t, idle_periods)
            lines.append(f" {icon}  {tid:<4} {title}  {right}")

    # Blocks that go after all tasks
    for block in block_inserts.get(len(tasks), []):
        lines.append(_block_separator(block))

    lines.append("\u2500" * 29)

    # Summary — exclude parent tasks that have children
    countable = _countable_tasks(tasks)
    done_count = sum(1 for t in countable if t["status"] == "done")
    total_count = len(countable)
    dropped_count = sum(1 for t in countable if t["status"] == "dropped")
    dropped_str = f" \u00b7 {dropped_count} dropped" if dropped_count else ""

    remaining_min = sum(
        t.get("estimate_min", 0) or 0
        for t in countable
        if t["status"] in ("pending", "in_progress", "blocked")
    )

    now = datetime.now()
    eod_min = parse_hhmm(eod)
    now_min = now.hour * 60 + now.minute
    raw_time_left = max(0, eod_min - now_min) if eod_min else 0

    # Subtract protected blocks that fall between now and EOD
    protected_min = _protected_block_minutes(config, now_min, eod_min or 0)
    time_left = max(0, raw_time_left - protected_min)

    remaining_str = fmt_duration(remaining_min) if remaining_min > 0 else "0m"

    buffer_min = time_left - remaining_min
    if buffer_min > 30:
        buffer_label = f"{GREEN}OK{RESET}"
    elif buffer_min > 0:
        buffer_label = f"{YELLOW}Tight{RESET}"
    elif remaining_min == 0:
        buffer_label = f"{GREEN}OK{RESET}"
    elif buffer_min < 0:
        buffer_label = f"{RED}Over{RESET}"
    else:
        buffer_label = f"{YELLOW}Tight{RESET}"

    buffer_detail = fmt_duration(abs(buffer_min))

    # Backlog count
    backlog_path = _get_path("backlog")
    bl_count = 0
    try:
        with open(backlog_path) as f:
            bl_count = len(json.load(f).get("items", []))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    bl_str = f"  \u2502  Backlog: {bl_count}" if bl_count > 0 else ""

    # A closed session is between days: EOD target, buffer and alerts
    # describe a workday that is over, so show what carries over instead
    # (issue #48).
    if session.get("checkpoint") == "closed":
        carrying = sum(1 for t in countable
                       if t["status"] in ("pending", "in_progress", "blocked", "deferred"))
        lines.append(f" Done: {GREEN}{done_count}{RESET}/{total_count}{dropped_str}"
                     f"  \u2502  Carrying over: {carrying}{bl_str}")
        lines.append(f" {DIM}{_closed_label(date_str)} \u2014 next: /workplanner:start{RESET}")
        return "\n".join(lines) + "\n"

    # "Budget" is the summed estimate of unfinished tasks, not wall-clock
    # time; the wall-clock side is EOD and Buffer (issue #50).
    lines.append(f" Done: {GREEN}{done_count}{RESET}/{total_count}{dropped_str}  \u2502  Budget: ~{remaining_str}{bl_str}")
    lines.append(f" EOD: {eod}  \u2502  Buffer: {buffer_label} ({buffer_detail})")

    # Alerts
    events = _active_events(_load_events())
    alert_lines = _render_alerts(events, session, idle_periods)
    if alert_lines:
        lines.append("")
        lines.extend(alert_lines)

    return "\n".join(lines) + "\n"


# ── Alert log (--alert-log) ──────────────────────────────────────────


def render_alert_log(session, idle_periods=None):
    events = _load_events()
    if idle_periods is None:
        idle_periods = _get_idle_periods(session.get("date", ""))
    now_clock = datetime.now().strftime("%H:%M")
    cols = int(os.environ.get("COLUMNS", 0)) or shutil.get_terminal_size((50, 24)).columns
    header = " ALERT LOG"
    pad = max(0, cols - len(header) - len(now_clock))
    header = f"{header}{' ' * pad}{DIM}{now_clock}{RESET}"

    lines = [header, "\u2500" * 29]

    if not events:
        lines.append(f"  {DIM}No alerts{RESET}")
    else:
        for ev in reversed(events):
            template = ev.get("message_template")
            msg = ev.get("message") or ""
            if template == "budget_shortfall":
                msg = _budget_shortfall_message(session) or "(resolved)"
            elif template == "overrun":
                msg = _overrun_message(ev.get("task_id"), session, idle_periods) or "(resolved)"

            created = ev.get("created_at", "")[:16].replace("T", " ")
            dismissed = ev.get("dismissed", False)
            ttl = ev.get("ttl_min")
            expired = False
            if ttl is not None:
                try:
                    ct = datetime.fromisoformat(ev["created_at"])
                    expired = datetime.now() > ct + timedelta(minutes=ttl)
                except (ValueError, KeyError):
                    pass

            if dismissed:
                state = f"{DIM}dismissed{RESET}"
            elif expired:
                state = f"{DIM}expired{RESET}"
            else:
                state = f"{ORANGE}active{RESET}"

            time_short = created[11:16] if len(created) >= 16 else created
            lines.append(f"  {ORANGE}!{RESET} {time_short}  {msg}")
            lines.append(f"          {state}  ttl:{ttl or '~'}m  id:{ev.get('id', '?')}")

    lines.append("\u2500" * 29)
    return "\n".join(lines) + "\n"


# ── Main ─────────────────────────────────────────────────────────────


def main():
    alert_log_mode = "--alert-log" in sys.argv

    paths = get_paths()
    if paths is None:
        sys.stderr.write("workplanner: no active profile found\n")
        sys.exit(0)

    config = load_config()
    apply_profile_timezone(config)

    try:
        with open(paths["session"]) as f:
            session = json.load(f)
    except FileNotFoundError:
        _write_dashboard("No active session\n")
        return
    except json.JSONDecodeError:
        _write_dashboard("No active session\n")
        return

    assign_ids(session.get("tasks", []))

    if alert_log_mode:
        print(render_alert_log(session))
        return

    idle_periods = _get_idle_periods(session.get("date", ""))

    # Detect new alerts and update events file
    events = _load_events()
    new_events = _detect_alerts(session, events, idle_periods)
    if new_events:
        events.extend(new_events)
    events = _prune_expired(events)
    _save_events(events)

    rendered = render(session, config, idle_periods)

    _write_dashboard(rendered)
    print(rendered)


def _write_dashboard(content):
    """Atomic write to dashboard file."""
    dashboard_path = _get_path("dashboard")
    if dashboard_path is None:
        return
    dashboard_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(dashboard_path) + ".tmp"
    with open(tmp, "w") as f:
        f.write(content)
    os.rename(tmp, str(dashboard_path))


if __name__ == "__main__":
    main()
