#!/usr/bin/env python3
"""Regression suite for issue #87 — clickable task links in the dashboard.

`wpl open` opens a task's url; `--line` takes a dashboard row as a tmux mouse
binding passes it. The dashboard underlines the ref tag of tasks with a url.

Run: `python3 bin/test_issue_87.py`
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_issue_60_61 import Ctx, _write_session, _task  # noqa: E402
import render_dashboard as rd  # noqa: E402

URL1 = "https://example.com/issue/PROJ-1"
URL3 = "https://example.com/doc/3"


def _ctx_with_opener(c):
    """Point WPL_OPENER at a script that records the url it was given."""
    out = Path(c.base) / "opened.txt"
    script = Path(c.base) / "opener.sh"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >> {out}\n')
    script.chmod(0o755)
    c.env["WPL_OPENER"] = str(script)
    return out


def _opened(out):
    for _ in range(50):  # the opener runs detached
        if out.exists():
            return out.read_text().split()
        time.sleep(0.05)
    return []


def _tasks():
    return [
        _task("aaaa0001", "Linked", ref="PROJ-1", url=URL1),
        _task("aaaa0002", "No url", ref="PROJ-2"),
        _task("aaaa0003", "Url, no ref", url=URL3),
    ]


def test_open_by_target():
    with Ctx() as c:
        _write_session(c.profile_dir, _tasks())
        out = _ctx_with_opener(c)
        rc, _, err = c.run("open", "t1")
        assert rc == 0, err
        assert _opened(out) == [URL1]


def test_open_print():
    with Ctx() as c:
        _write_session(c.profile_dir, _tasks())
        rc, out, err = c.run("open", "aaaa0003", "--print")
        assert rc == 0 and out.strip() == URL3, (out, err)


def test_open_target_without_url_fails():
    with Ctx() as c:
        _write_session(c.profile_dir, _tasks())
        rc, _, err = c.run("open", "t2")
        assert rc != 0 and "has no url" in err, err


def test_open_line_uses_row_task_id():
    with Ctx() as c:
        _write_session(c.profile_dir, _tasks())
        rc, out, err = c.run("open", "--print", "--line", " [ ]  t3   Url, no ref ↗  ~15m")
        assert rc == 0 and out.strip() == URL3, (out, err)
        child = " └── [ ]  t1   Linked [PROJ-1]"
        rc, out, err = c.run("open", "--print", "--line", child)
        assert rc == 0 and out.strip() == URL1, (out, err)


def test_open_line_is_silent_without_task_or_url():
    """A click on any other row must not print anything: tmux shows run-shell
    output over the pane."""
    with Ctx() as c:
        _write_session(c.profile_dir, _tasks())
        for line in (" WORKPLAN  Thu 10 Dec — W50", "", " [ ]  t2   No url [PROJ-2]",
                     " [ ]  t9   Out of range", " Budget-t1x not an id"):
            rc, out, err = c.run("open", "--line", line)
            assert rc == 0 and out == "" and err == "", (line, out, err)


def test_render_underlines_linked_refs():
    old = os.environ.get("WPL_ROOT")
    with Ctx() as c:
        os.environ["WPL_ROOT"] = c.env["WPL_ROOT"]
        try:
            _write_session(c.profile_dir, _tasks())
            import json
            session = json.loads((c.profile_dir / "session" / "current-session.json").read_text())
            text = rd.render(session)
        finally:
            if old is None:
                os.environ.pop("WPL_ROOT", None)
            else:
                os.environ["WPL_ROOT"] = old
    assert f"{rd.UNDERLINE}[PROJ-1]{rd.RESET}" in text, text
    assert " [PROJ-2]" in text and f"{rd.UNDERLINE}[PROJ-2]" not in text, text
    assert f"{rd.UNDERLINE}↗{rd.RESET}" in text, text


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"ok   {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    sys.exit(1 if failed else 0)
