#!/usr/bin/env python3
"""Worksheets: present a pre-planned task as rounds on a local page (issue #92).

The person answers a round on the page and sends it; the assistant does its part and opens the next
round. The assistant edits only the spec file, `<dir>/worksheet.json`; this tool builds, serves,
waits, advances and closes. See skills/worksheet/SKILL.md for when and how to use one.

    worksheet.py new     <dir> "<title>"     skeleton spec (if none), build, serve on 127.0.0.1, open the browser
    worksheet.py build   <dir>               check the spec and rebuild the page (after editing worksheet.json)
    worksheet.py wait    <dir>               block until the person sends; print the round's answers (run in the
                                             background, in the assistant's rounds too: notes arrive the same way)
    worksheet.py status  <dir> ["<text>"] [--minutes N]   what the assistant is doing, shown on the page; no text clears it
    worksheet.py next    <dir> "<result>"    record the open round's one-line result and open the next round
    worksheet.py actions <dir> [round]       the ticked steps of a round as JSON, with the person's final wording
    worksheet.py close   <dir> --summary "<line>" [--summary ...]   read-only copy of the final page, server stopped
    worksheet.py serve   <dir> [--port N]    serve in the foreground (`new` starts this for you)
    worksheet.py stop    <dir>               stop the server

Spec (worksheet.json): {"title", "intro", "footer", "rounds": [round, ...]}, Markdown in text fields.
  round: {"name", "who": "person"|"assistant", "sends": "what sending approves", "steps": [step, ...]}
  step:  {"id", "title", "why"?, "fields"?: [...], "ready"?: "tick label (optional authorisation)",
          "confirm"?: "tick label the round can't be sent without", "target"?: "what the action acts on",
          "owner"?: "person"|"assistant", "severity"?: "high"|"medium"|"low", "links"?: [{"label","url"}],
          "details"?: [{"summary","text"}]}
  field: {"choice": id, "q", "options": [...], "rec"?} | {"draft": id, "label", "text", "copy"?: "plain"|"rich"}
         | {"line": id, "label", "value"?}
A choice's "rec" is preselected and marked, and answers left at their untouched default are flagged on the
page and in `wait`; on a severity "high" step the recommendation is shown but not preselected.
Sending a round is the person's approval for what its "sends" text says. Drafts that depend on a round's
answers belong in the next round. Notes on any step, and the "Message for Claude" box on each send card (printed first by `wait`), are messages
to the assistant: read them first. Options are the person's lines ("I'll merge it", "Claude merges it").
"""
from __future__ import annotations

import argparse
import html
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import time
import webbrowser
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAGE, CLOSED, SPEC = "WORKSHEET.html", "WORKSHEET-CLOSED.html", "worksheet.json"
E = lambda s: html.escape(str(s), quote=True)  # noqa: E731


class SpecError(ValueError):
    pass


# --- the spec ---------------------------------------------------------------------------------------

KEYS = {
    "sheet": {"title", "intro", "footer", "rounds"},
    "round": {"name", "who", "sends", "steps"},
    "step": {"id", "title", "why", "fields", "ready", "confirm", "target", "owner", "severity", "links", "details"},
    "choice": {"choice", "q", "options", "rec"},
    "draft": {"draft", "label", "text", "copy"},
    "line": {"line", "label", "value"},
}


def _keys(obj: dict, kind: str, where: str) -> None:
    if not isinstance(obj, dict):
        raise SpecError(f"{where}: expected an object")
    for k in obj:
        if k not in KEYS[kind]:
            raise SpecError(f"{where}: unknown key '{k}' (allowed: {', '.join(sorted(KEYS[kind]))})")


def field_kind(f: dict) -> str:
    kinds = [k for k in ("choice", "draft", "line") if k in f]
    if len(kinds) != 1:
        raise SpecError(f"a field needs exactly one of choice, draft or line: {json.dumps(f)[:80]}")
    return kinds[0]


def validate(s: dict) -> dict:
    """Check a spec; raise SpecError with the first problem, in words the assistant can act on."""
    _keys(s, "sheet", "worksheet")
    for k in ("title", "rounds"):
        if not s.get(k):
            raise SpecError(f"worksheet: '{k}' is missing")
    seen = {"step": set(), "field": set()}  # steps and fields are named apart; a field may share its step's id

    def new_id(i: str, where: str, kind: str) -> None:
        if not isinstance(i, str) or not re.fullmatch(r"[A-Za-z][\w-]*", i):
            raise SpecError(f"{where}: id {i!r} must start with a letter and use letters, digits, _ or -")
        if kind == "field" and re.search(r"_(note|ready|confirm)$", i):
            raise SpecError(f"{where}: field id '{i}' can't end in _note, _ready or _confirm (the page uses those)")
        if i in seen[kind]:
            raise SpecError(f"{where}: id '{i}' is used twice")
        seen[kind].add(i)

    for r_i, r in enumerate(s["rounds"], 1):
        where = f"round {r_i}"
        _keys(r, "round", where)
        if not r.get("name") or not r.get("steps"):
            raise SpecError(f"{where}: needs a name and at least one step")
        if r.get("who") not in ("person", "assistant"):
            raise SpecError(f"{where}: 'who' must be person or assistant")
        if r["who"] == "person" and not r.get("sends"):
            raise SpecError(f"{where}: add 'sends', which says what sending it approves")
        for st in r["steps"]:
            w = f"{where}, step {st.get('id', '?') if isinstance(st, dict) else '?'}"
            _keys(st, "step", w)
            if not st.get("title"):
                raise SpecError(f"{w}: 'title' is missing")
            new_id(st.get("id"), w, "step")
            if st.get("severity") not in (None, "high", "medium", "low"):
                raise SpecError(f"{w}: severity must be high, medium or low")
            if st.get("owner") not in (None, "person", "assistant"):
                raise SpecError(f"{w}: owner must be person or assistant")
            for ln in st.get("links", []):
                if set(ln) != {"label", "url"} or not str(ln["url"]).startswith(("https://", "http://", "file://")):
                    raise SpecError(f"{w}: each link needs a label and an http(s) or file url")
            for dt in st.get("details", []):
                if set(dt) != {"summary", "text"}:
                    raise SpecError(f"{w}: each detail needs a summary and a text")
            for f in st.get("fields", []):
                kind = field_kind(f)
                _keys(f, kind, w)
                new_id(f[kind], w, "field")
                if kind == "choice":
                    if not f.get("q") or not f.get("options"):
                        raise SpecError(f"{w}: choice '{f['choice']}' needs q and options")
                    if "rec" in f and f["rec"] not in f["options"]:
                        raise SpecError(f"{w}: rec {f['rec']!r} is not one of the options")
                elif kind == "draft" and f.get("copy", "plain") not in ("plain", "rich"):
                    raise SpecError(f"{w}: copy must be plain or rich")
    return s


def load(d: Path) -> dict:
    try:
        return validate(json.loads((d / SPEC).read_text()))
    except json.JSONDecodeError as e:
        raise SpecError(f"{SPEC} isn't valid JSON: {e}") from e


def progress(d: Path) -> dict:
    try:
        p = json.loads((d / "progress.json").read_text())
    except (OSError, ValueError):
        p = {}
    return {"now": p.get("now", 1), "started": p.get("started", False), "done": p.get("done", {})}


def _save_progress(d: Path, p: dict) -> None:
    t = d / "progress.tmp"
    t.write_text(json.dumps(p, indent=1))
    os.replace(t, d / "progress.json")


def state(d: Path) -> dict:
    try:
        return json.loads((d / "state.json").read_text())
    except (OSError, ValueError):
        return {}


# --- Markdown (the small subset the pages need) -------------------------------------------------------

LINK = re.compile(r"\[([^\]]+)\]\(((?:https?|file)://[^)\s]+)\)")


def md(s: str) -> str:
    out, last = [], 0
    s = str(s)
    for m in LINK.finditer(s):
        out.append(E(s[last:m.start()]))
        out.append(f'<a href="{E(m.group(2))}">{E(m.group(1))}</a>')
        last = m.end()
    out.append(E(s[last:]))
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", "".join(out))
    return re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)


def md_block(text: str) -> str:
    """Paragraphs, headings, bullet and numbered lists, tables."""
    out = []
    for blk in re.split(r"\n\s*\n", str(text).strip()):
        lines = blk.split("\n")
        h = re.match(r"(#{1,4})\s+(.*)", lines[0])
        if h and len(lines) == 1:
            n = min(len(h.group(1)) + 2, 6)
            out.append(f"<h{n}>{md(h.group(2))}</h{n}>")
            continue
        if all(ln.lstrip().startswith("|") for ln in lines):
            rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in lines
                    if not re.fullmatch(r"\|?[\s:|-]+\|?", ln.strip())]
            out.append("<table><tr>" + "".join(f"<th>{md(c)}</th>" for c in rows[0]) + "</tr>"
                       + "".join("<tr>" + "".join(f"<td>{md(c)}</td>" for c in r) + "</tr>" for r in rows[1:]) + "</table>")
            continue
        bullet = re.compile(r"\s*([*-]|\d+\.)\s+")
        if bullet.match(lines[0]):
            items, kind = [], "ol" if re.match(r"\s*\d+\.", lines[0]) else "ul"
            for ln in lines:
                m = bullet.match(ln)
                if m:
                    items.append(ln[m.end():])
                elif items:
                    items[-1] += " " + ln.strip()
            out.append(f"<{kind}>" + "".join(f"<li>{md(i)}</li>" for i in items) + f"</{kind}>")
            continue
        out.append("<p>" + "<br>".join(md(ln) for ln in lines) + "</p>")
    return "".join(out)


# --- rendering --------------------------------------------------------------------------------------

def _preselect(f: dict, high: bool):
    """The recommendation stands in for an answer, except on a high-severity step: there the person chooses."""
    return None if high else f.get("rec")


def _untouched(fid: str, st: dict) -> bool:
    return not st.get(f"_touched_{fid}")


def _field(f: dict, st: dict, closed: bool, high: bool = False) -> str:
    kind = field_kind(f)
    fid = f[kind]
    dis = " disabled" if closed else ""
    if kind == "choice":
        rows, pre = "", _preselect(f, high)
        saved = any(f"{fid}__{j}" in st for j in range(len(f["options"])))
        for i, o in enumerate(f["options"]):
            rid = f"{fid}__{i}"
            on = st[rid] if rid in st else (o == pre and not saved)
            rec = " <em>Recommended</em>" if o == f.get("rec") else ""
            rows += (f'<label class="opt"><input{dis} type="radio" name="{E(fid)}" id="{E(rid)}" data-label="{E(o)}"'
                     f'{" checked" if on else ""}><span>{md(o)}{rec}</span></label>')
        mark = ('<span class="untouched">default, not changed</span>'
                if pre and _untouched(fid, st) and not closed else "")
        return f'<fieldset class="choice" data-field="{E(fid)}"><legend>{md(f["q"])}{mark}</legend>{rows}</fieldset>'
    if kind == "line":
        val = st.get(fid, f.get("value", ""))
        return (f'<label class="flab" for="{E(fid)}">{md(f["label"])}</label>'
                f'<input{dis} type="text" class="line" id="{E(fid)}" value="{E(val)}">')
    val = st.get(fid, f.get("text", ""))
    if closed:
        return f'<div class="flab">{md(f["label"])}</div><div class="md">{md_block(val) or "<p>(empty)</p>"}</div>'
    rich = f.get("copy") == "rich"
    b = f'<button type="button" class="copy" data-for="{E(fid)}"{" data-rich" if rich else ""}>{"Copy as rich text" if rich else "Copy"}</button>'
    return f'<div class="flab">{md(f["label"])} {b}</div><textarea id="{E(fid)}" rows="3" data-md>{E(val)}</textarea>'


def _step(num: int, s: dict, st: dict, closed: bool) -> str:
    sid, dis = s["id"], " disabled" if closed else ""
    sev = s.get("severity")
    badge = f'<span class="sev {sev}">{sev}</span>' if sev else ""
    owner = {"person": "You do this", "assistant": "The assistant does this"}.get(s.get("owner"), "")
    meta = []
    if owner:
        meta.append(f'<span class="owner">{owner}</span>')
    if s.get("target"):
        meta.append(f'<span>{md(s["target"])}</span>')
    meta += [f'<a href="{E(ln["url"])}">{E(ln["label"])}</a>' for ln in s.get("links", [])]
    ticks = ""
    for key, cls in (("confirm", "confirm"), ("ready", "ready")):
        if s.get(key):
            on = " checked" if st.get(f"{sid}_{key}") else ""
            ticks += f'<label class="tick {cls}"><input{dis} type="checkbox" id="{E(sid)}_{key}"{on}> {md(s[key])}</label>'
    raw = "".join(f'<details class="raw"><summary>{E(dt["summary"])}</summary><pre>{E(dt["text"])}</pre></details>'
                  for dt in s.get("details", []))
    note = st.get(f"{sid}_note", "")
    if closed:
        note_html = f'<details class="note has" open><summary>Note</summary><div class="md">{md_block(note)}</div></details>' if note.strip() else ""
    else:
        note_html = (f'<details class="note"><summary>Note for Claude</summary>'
                     f'<textarea id="{E(sid)}_note" rows="2">{E(note)}</textarea></details>')
    return (f'<section id="sec-{E(sid)}" data-step="{E(sid)}"{f" class={chr(34)}sev-{sev}{chr(34)}" if sev else ""}>'
            f'<h2><span class="n">{num}</span>{E(s["title"])}{badge}</h2>'
            + (f'<div class="meta">{" · ".join(meta)}</div>' if meta else "")
            + f'<div class="why">{md_block(s.get("why", ""))}</div>{"".join(_field(f, st, closed, sev == "high") for f in s.get("fields", []))}'
            f'{raw}{ticks}{note_html}</section>')


def render(d: Path, closed: bool = False, summary: list | None = None) -> str:
    s, p, st = load(d), progress(d), state(d)
    rounds, now, started = s["rounds"], p["now"], p["started"]
    num, parts, bar = 0, [], []
    for i, r in enumerate(rounds, 1):
        status = "done" if (i < now or closed) else "now" if i == now else "later"
        who = "You" if r["who"] == "person" else "Claude"
        first, body = num + 1, ""
        for step in r["steps"]:
            num += 1
            body += _step(num, step, st, closed or status != "now")
        span = str(first) if first == num else f"{first}–{num}"
        bar.append(f'<li class="{status}"><a href="#round-{i}"><b>{i}. {E(r["name"])}</b><span>{who} · steps {span}</span></a></li>')
        plan = r["who"] == "assistant" and not started
        if status == "now" and not closed:
            if r["who"] == "person":
                label, extra, text = f"Send round {i} to Claude", "", md(r["sends"])
            elif plan:
                label, extra = f"Go ahead with round {i}", ""
                text = ("This is what Claude plans to do. Add a note to any step you want changed, then press Go ahead. "
                        + md(r.get("sends", "")))
            else:
                label, extra = "Send notes to Claude", " data-notes"
                text = "Notes on these steps reach Claude while it works. The page stays open, and you can send more."
            msg = E(st.get(f"_msg_{i}", ""))
            body += (f'<div class="send"><div class="sendrow"><button type="button" id="send"{extra} data-round="{i}">{label}</button>'
                     f'<div><span id="missing"></span><p>{text}</p></div></div>'
                     f'<details class="msg"{" open" if msg else ""}><summary>Message for Claude</summary>'
                     f'<textarea id="_msg_{i}" rows="2" placeholder="Anything not about one step: a new step, a change of plan, a question">{msg}</textarea></details></div>')
        label = {"done": md(p["done"].get(str(i), "Done")),
                 "now": "Your turn" if r["who"] == "person" else "Your turn: review the plan" if plan else "Claude is working on this",
                 "later": f"Opens after round {i - 1}"}[status]
        parts.append(f'<details class="round {status}" id="round-{i}"{" open" if status == "now" or closed else ""}>'
                     f'<summary><b>Round {i}: {E(r["name"])}</b> <span>{label}</span></summary>{body}</details>')
    turn = not closed and now <= len(rounds) and (rounds[now - 1]["who"] == "person" or not started)
    head = (f'<header><h1>{E(s["title"])}</h1><div class="hb"><span id="saved"></span></div></header>')
    if closed:
        items = "".join(f"<li>{md(x)}</li>" for x in summary or [])
        head += (f'<section class="closed"><h2><span class="n">✓</span>Worksheet closed'
                 f'<span class="when">{date.today().isoformat()} · read-only</span></h2><ul>{items}</ul></section>')
    script = "" if closed else (f"<script>const NAME={json.dumps(d.name)},NOW={now};{JS}</script>"
                                + (f"<script>{(HERE / 'worksheet_assets' / 'preview.js').read_text()}</script>"
                                   if " data-md>" in "".join(parts) else ""))
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{"● " if turn else ""}{E(s["title"])}</title><style>{CSS}</style></head><body><main>{head}'
            f'<div class="intro">{md_block(s.get("intro", ""))}</div><ol class="bar">{"".join(bar)}</ol>{"".join(parts)}'
            f'<footer>{md_block(s.get("footer", ""))}</footer></main>{script}</body></html>')


def _write(path: Path, text: str) -> None:
    t = path.with_suffix(".tmp")
    t.write_text(text)
    os.replace(t, path)


def build(d: Path) -> Path:
    d = Path(d)
    page = render(d)
    s, p = load(d), progress(d)
    rounds = s["rounds"]
    if p["now"] > len(rounds) or rounds[p["now"] - 1]["who"] == "person" or not p["started"]:
        (d / "STATUS").unlink(missing_ok=True)  # the person's turn, or every round done: nothing is running
    _write(d / PAGE, page)
    return d / PAGE


# --- the cycle --------------------------------------------------------------------------------------

def write_status(d: Path, text: str, minutes: int | None = None) -> None:
    (Path(d) / "STATUS").write_text(json.dumps({"text": text, "since": time.time(), "minutes": minutes}))


def read_status(d: Path) -> dict | None:
    try:
        s = json.loads((Path(d) / "STATUS").read_text())
    except (OSError, ValueError):
        return None
    return {"text": s["text"], "minutes": s.get("minutes"), "seconds": time.time() - s["since"]}


def next_round(d: Path, result: str) -> Path:
    """Record the open round's result and open the next one (an assistant round opens as a plan)."""
    d = Path(d)
    load(d)  # a spec that doesn't check out changes nothing, not even the round counter
    p = progress(d)
    p["done"][str(p["now"])] = result
    p["now"] += 1
    p["started"] = False
    _save_progress(d, p)
    for f in ("LOCK", "SENT", "STATUS"):
        (d / f).unlink(missing_ok=True)
    return build(d)


def _round(d: Path, rnd: int) -> dict:
    rounds = load(d)["rounds"]
    if not 1 <= rnd <= len(rounds):
        raise SpecError(f"there is no round {rnd}")
    return rounds[rnd - 1]


def _values(step: dict, st: dict) -> dict:
    out, high = {}, step.get("severity") == "high"
    for f in step.get("fields", []):
        kind = field_kind(f)
        fid = f[kind]
        if kind == "choice":
            picked = [o for i, o in enumerate(f["options"]) if st.get(f"{fid}__{i}")]
            pre = _preselect(f, high)
            if not picked and not any(f"{fid}__{i}" in st for i in range(len(f["options"]))):
                picked = [pre] if pre else []
            out[fid] = picked[0] if picked else None
        elif kind == "line":
            out[fid] = st.get(fid, f.get("value", ""))
        else:
            out[fid] = st.get(fid, f.get("text", ""))
    return out


def answers(d: Path, rnd: int) -> str:
    """A round's answers, readable: choices by label, drafts in full, ticks and notes."""
    st, lines = state(d), []
    if st.get(f"_msg_{rnd}", "").strip():
        lines.append("MESSAGE: " + st[f"_msg_{rnd}"].strip())
    for step in _round(d, rnd)["steps"]:
        got = []
        defaults = {f["choice"] for f in step.get("fields", []) if "choice" in f
                    and _preselect(f, step.get("severity") == "high") and _untouched(f["choice"], st)}
        for fid, v in _values(step, st).items():
            if "\n" in str(v) or len(str(v)) > 80:
                got.append(f"{fid}:\n{v}")
            else:
                shown = v if v is not None else "(no answer)"
                got.append(f"{fid} = {shown}" + (" (default, not changed)" if fid in defaults and v is not None else ""))
        for key in ("confirm", "ready"):
            if step.get(key):
                got.append(("TICKED" if st.get(f"{step['id']}_{key}") else "not ticked") + f" ({key})")
        if st.get(f"{step['id']}_note", "").strip():
            got.append("NOTE: " + st[f"{step['id']}_note"].strip())
        lines.append(f"{step['id']}: " + " | ".join(got))
    return "\n".join(lines)


def actions(d: Path, rnd: int | None = None) -> list:
    """The ticked steps of a round (default: the open one), with the person's final wording, in order."""
    rnd = rnd or progress(d)["now"]
    st, out = state(d), []
    for step in _round(d, rnd)["steps"]:
        if step.get("ready") and st.get(f"{step['id']}_ready"):
            vals = {k: v for k, v in _values(step, st).items()}
            out.append({"step": step["id"], "title": step["title"], "target": step.get("target", ""),
                        "fields": vals, "note": st.get(f"{step['id']}_note", "").strip()})
    return out


def close(d: Path, summary: list) -> Path:
    d = Path(d)
    _write(d / CLOSED, render(d, closed=True, summary=summary))
    stop(d)
    return d / CLOSED


def stop(d: Path) -> None:
    try:
        info = json.loads((Path(d) / ".server").read_text())
        os.kill(info["pid"], 15)
    except (OSError, ValueError, KeyError):
        pass
    (Path(d) / ".server").unlink(missing_ok=True)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


SKELETON = {
    "title": "", "intro": "What this worksheet is for, in one or two sentences.",
    "footer": "Generated by Claude. Local file only.",
    "rounds": [{"name": "Decide", "who": "person", "sends": "Say what sending this round approves.",
                "steps": [{"id": "first", "title": "The first decision", "why": "Why it matters.",
                           "fields": [{"choice": "first_choice", "q": "Which way?", "options": ["A", "B"], "rec": "A"}]}]}],
}


def new(d: Path, title: str, serve_it: bool = True, open_it: bool = True) -> str:
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    if not (d / SPEC).exists():
        (d / SPEC).write_text(json.dumps({**SKELETON, "title": title}, indent=1, ensure_ascii=False))
    build(d)
    url = (d / PAGE).as_uri()
    if serve_it:
        stop(d)
        port = _free_port()
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "serve", str(d), "--port", str(port)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        (d / ".server").write_text(json.dumps({"pid": proc.pid, "port": port}))
        url = f"http://127.0.0.1:{port}/"
        time.sleep(0.3)
    if open_it:
        webbrowser.open(url)
    return url


# --- the server -------------------------------------------------------------------------------------

def serve(d: Path, port: int) -> None:
    d = Path(d)
    page, statef, lock, sent = d / PAGE, d / "state.json", d / "LOCK", d / "SENT"
    origin = f"http://127.0.0.1:{port}"
    rev = lambda: str(page.stat().st_mtime_ns)  # noqa: E731

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def out(self, code, body=b"{}", ctype="application/json"):
            self.send_response(code)
            for k, v in (("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{port}":
                return self.out(403)
            if self.path == "/":
                saved = json.dumps(state(d), ensure_ascii=False).replace("</", "<\\/")
                inject = (f"<script>window.WS_SAVED={saved};</script>" + LOCK_JS % json.dumps(rev())).encode()
                return self.out(200, page.read_bytes().replace(b"<body>", b"<body>" + inject, 1), "text/html; charset=utf-8")
            if self.path == "/state":
                return self.out(200, statef.read_bytes() if statef.exists() else b"{}")
            if self.path == "/status":
                msg = (lock.read_text().strip() or "Claude is working on this page: editing is paused.") if lock.exists() else ""
                return self.out(200, json.dumps({"locked": msg, "rev": rev(), "status": read_status(d)}).encode())
            self.out(404)

        def do_POST(self):
            h = self.headers
            if h.get("Host") != f"127.0.0.1:{port}" or h.get("Origin") != origin or h.get("Content-Type") != "application/json":
                return self.out(403)
            if lock.exists():
                return self.out(423)
            if h.get("X-Page-Rev") != rev():
                return self.out(409)
            data = json.loads(self.rfile.read(int(h["Content-Length"])))
            if self.path == "/state":
                st = state(d)
                st.update(data)
                _write(statef, json.dumps(st, indent=1, ensure_ascii=False))
                return self.out(200)
            if self.path == "/send":
                rnd = int(data["round"])
                p = progress(d)
                if rnd != p["now"]:
                    return self.out(409)
                r = load(d)["rounds"][rnd - 1]
                if data.get("notes"):
                    kind = "notes"
                elif r["who"] == "assistant" and not p["started"]:
                    kind = "go"
                    p["started"] = True
                    _save_progress(d, p)
                    build(d)
                    write_status(d, "starting on the plan")
                else:
                    kind = "answers"
                    lock.write_text(f"Round {rnd} sent. Claude is working; this page opens the next round by itself.")
                    write_status(d, "reading your answers")
                sent.write_text(json.dumps({"round": rnd, "kind": kind}))
                return self.out(200)
            self.out(404)

    http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


def wait(d: Path) -> str:
    d = Path(d)
    while not (d / "SENT").exists():
        time.sleep(1)
    info = json.loads((d / "SENT").read_text())
    (d / "SENT").unlink()
    head = {"answers": "sent.", "go": "go ahead (the plan as annotated).", "notes": "notes sent, the page is still open."}[info["kind"]]
    return f"Round {info['round']}: {head}\n" + answers(d, info["round"])


# --- page assets ------------------------------------------------------------------------------------

CSS = """
:root{--bg:#fff;--card:#f7f7f8;--fg:#1c1c1e;--muted:#63636a;--line:#dcdce1;--accent:#2f5fd0;--ok:#1f8a4c;--hl:#fff6d6;--high:#c62828;--medium:#b26a00;--low:#8a8a90}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--card:#1d1d20;--fg:#ececee;--muted:#a2a2a9;--line:#34343a;--accent:#7aa2ff;--ok:#4cc27e;--hl:#3a3320;--high:#ef6b6b;--medium:#e0a24a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:880px;margin:0 auto;padding:16px 16px 64px}a{color:var(--accent)}
header{display:flex;justify-content:space-between;align-items:center;gap:12px;position:sticky;top:0;background:var(--bg);padding:8px 0;border-bottom:1px solid var(--line);z-index:2}
h1{font-size:20px;margin:0}.hb{display:flex;gap:8px;align-items:center;flex:none}#saved{color:var(--muted);font-size:13px}
.bar{list-style:none;display:flex;flex-wrap:wrap;gap:8px;padding:0;margin:14px 0}.bar li{flex:1;min-width:150px}
.bar a{display:block;height:100%;border:1px solid var(--line);border-radius:8px;padding:8px 10px;text-decoration:none;color:var(--fg)}.bar span{display:block;color:var(--muted);font-size:13px}
.bar .now a{border:2px solid var(--accent)}.bar .done a{border-color:var(--ok)}.bar .done b::after{content:" ✓";color:var(--ok)}.bar .later{opacity:.65}
.round{margin:14px 0}.round>summary{cursor:pointer;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card)}.round>summary span{color:var(--muted)}
.round.now>summary{border-color:var(--accent)}.round.later section{opacity:.7}
section{border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:12px 0}
section.sev-high{border-left:4px solid var(--high)}section.sev-medium{border-left:4px solid var(--medium)}section.sev-low{border-left:4px solid var(--low)}
.sev{font-size:12px;font-weight:600;border-radius:4px;padding:0 6px;margin-left:auto;color:#fff;text-transform:uppercase}.sev.high{background:var(--high)}.sev.medium{background:var(--medium)}.sev.low{background:var(--low)}
.meta{color:var(--muted);font-size:13px;margin:-2px 0 6px}.owner{font-weight:600}
h2{font-size:17px;margin:0 0 6px;display:flex;gap:10px;align-items:center}.n{background:var(--accent);color:#fff;border-radius:12px;min-width:24px;height:24px;padding:0 6px;display:inline-flex;align-items:center;justify-content:center;font-size:13px;flex:none}
.why p,.md p{margin:6px 0}.why ul,.why ol,.md ul,.md ol{margin:6px 0;padding-left:20px}table{border-collapse:collapse;margin:8px 0}td,th{border:1px solid var(--line);padding:4px 8px;text-align:left;font-size:14px}
.untouched{font-size:12px;font-weight:600;color:var(--medium);border:1px dashed var(--medium);border-radius:4px;padding:0 6px;margin-left:8px}.choice{border:0;padding:0;margin:10px 0 0}.choice legend{background:var(--hl);padding:3px 8px;border-radius:4px;font-weight:600;margin-bottom:6px}
.opt{display:flex;gap:8px;padding:4px 0;cursor:pointer}.opt input{margin-top:5px;flex:none}.opt em{font-style:normal;font-size:12px;color:var(--ok);border:1px solid var(--ok);border-radius:4px;padding:0 5px;margin-left:4px}
.flab{display:block;font-size:13px;color:var(--muted);margin:12px 0 2px}textarea,input.line{width:100%;color:var(--fg);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px 10px;margin-top:4px;font:14px/1.5 inherit;font-family:inherit}textarea{resize:vertical;overflow:hidden}
.md{border:1px solid var(--line);border-radius:6px;padding:6px 12px;background:var(--card);margin-top:4px}
.tick{display:flex;align-items:center;gap:8px;margin-top:10px;font-weight:600}.tick input{width:18px;height:18px;accent-color:var(--ok)}
.raw{margin-top:8px}.raw summary,.note summary{cursor:pointer;font-size:13px;color:var(--muted)}.raw pre{max-height:420px;overflow:auto}
.note{margin-top:10px}.note.has summary{color:var(--accent);font-weight:600}
code{background:var(--card);padding:0 4px;border-radius:3px;font-size:13px}pre{white-space:pre-wrap;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:8px;font-size:13px;margin:6px 0}
button{font:inherit;font-size:13px;padding:4px 10px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:var(--fg);cursor:pointer}button:disabled{opacity:.5;cursor:default}
.send{border:2px solid var(--accent);border-radius:10px;padding:12px 16px}.sendrow{display:flex;gap:14px;align-items:center}.msg{margin-top:10px}.msg summary{cursor:pointer;font-size:13px;color:var(--accent);font-weight:600}.send p{margin:0;color:var(--muted);font-size:14px}.send button{background:var(--accent);border-color:var(--accent);color:#fff;font-size:15px;padding:8px 16px;flex:none}
.closed{border-left:4px solid var(--ok)}.closed ul{margin:4px 0 0 18px;padding:0}.when{margin-left:auto;color:var(--muted);font-size:13px;font-weight:400}
input:disabled,textarea:disabled{opacity:1}
@media (prefers-color-scheme:dark){.n,.send button{color:#10131c}}
footer{color:var(--muted);font-size:13px;margin-top:24px}
"""

JS = r"""
const $$=(q,r=document)=>[...r.querySelectorAll(q)];const FIELDS='input[id],textarea[id]';
const cur=document.querySelector('.round.now'),saved=document.getElementById('saved'),send=document.getElementById('send');
const isCheck=i=>i.type==='checkbox'||i.type==='radio';let timer=null,pending=Promise.resolve();
const grow=t=>{const y=window.scrollY;t.style.height='auto';t.style.height=(t.scrollHeight+2)+'px';if(window.scrollY!==y)window.scrollTo(0,y)};
const refitOnWidth=ts=>{if(!window.ResizeObserver)return;const w=new WeakMap();const ro=new window.ResizeObserver(es=>es.forEach(e=>{const t=e.target,x=t.clientWidth,seen=w.has(t);if(w.get(t)!==x){w.set(t,x);if(seen)grow(t)}}));ts.forEach(t=>ro.observe(t))};
const touched={};
const applySaved=s=>{if(!cur||!s)return;$$(FIELDS,cur).forEach(i=>{if(i.id in s){if(isCheck(i))i.checked=!!s[i.id];else i.value=s[i.id]}});Object.keys(s).forEach(k=>{if(k.startsWith('_touched_')){const f=k.slice(9);touched[f]=1;const u=cur.querySelector('.choice[data-field="'+f+'"] .untouched');if(u)u.style.display='none'}})};
const collect=()=>{const s={};if(cur)$$(FIELDS,cur).forEach(i=>s[i.id]=isCheck(i)?i.checked:i.value);Object.keys(touched).forEach(k=>s['_touched_'+k]=true);return s};
function missing(){if(!cur)return [];const m=[];$$('section',cur).forEach(s=>{const n=s.querySelector('.n').textContent;
 if($$('.choice',s).some(c=>!c.querySelector('input:checked'))||$$('.confirm input',s).some(c=>!c.checked))m.push(n)});return m}
const isNotes=send&&'notes' in send.dataset,notes=()=>cur?$$('.note textarea,.msg textarea',cur).map(n=>n.value.trim()).join('\n'):'';let sentNotes='';
function render(){if(isNotes)send.disabled=!notes().trim()||notes()===sentNotes;else if(send){const m=missing();send.disabled=m.length>0;document.getElementById('missing').textContent=m.length?'Still to answer: step '+m.join(', '):''}
 $$('.note').forEach(d=>d.classList.toggle('has',!!d.querySelector('textarea')?.value.trim()))}
const post=(u,b)=>fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
async function save(){saved.textContent='Saving…';let ok=false;try{ok=(await post('/state',collect())).ok}catch(e){}saved.textContent=ok?'Saved':'Not saved';return ok}
const esc=s=>s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'),LK=/\[([^\]]+)\]\((https?:[^)]+)\)/g;
const rich=t=>'<meta charset="utf-8">'+esc(t).replace(LK,'<a href="$2">$1</a>').replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>').replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\n/g,'<br>');
const plain=t=>t.replace(LK,'$1').replace(/\*\*([^*]+)\*\*/g,'$1').replace(/`([^`]+)`/g,'$1');
const flash=(b,t)=>{const o=b.dataset.o||(b.dataset.o=b.textContent);b.textContent=t;setTimeout(()=>b.textContent=o,1200)};
async function copy(b,t,r){try{if(r)await navigator.clipboard.write([new ClipboardItem({'text/html':new Blob([rich(t)],{type:'text/html'}),'text/plain':new Blob([plain(t)],{type:'text/plain'})})]);else await navigator.clipboard.writeText(t);flash(b,'Copied')}catch(e){flash(b,'Copy failed')}}
(async()=>{
applySaved(window.WS_SAVED);
$$('.round:not(.now) input,.round:not(.now) textarea').forEach(i=>i.disabled=true);
$$('.note').forEach(d=>{if(d.querySelector('textarea')?.value.trim())d.open=true});$$('textarea').forEach(grow);refitOnWidth($$('textarea'));$$('details').forEach(d=>d.addEventListener('toggle',()=>$$('textarea',d).forEach(grow)));
if(cur)$$(FIELDS,cur).forEach(i=>i.addEventListener(isCheck(i)?'change':'input',()=>{if(i.tagName==='TEXTAREA')grow(i);const fs=i.closest('.choice');if(fs){touched[fs.dataset.field]=1;const u=fs.querySelector('.untouched');if(u)u.style.display='none'}clearTimeout(timer);timer=setTimeout(()=>{pending=save()},300);render()}));
$$('.copy').forEach(b=>b.onclick=()=>copy(b,document.getElementById(b.dataset.for).value,'rich' in b.dataset));
$$('.bar a').forEach(a=>a.onclick=()=>{document.querySelector(a.getAttribute('href')).open=true});
if(isNotes)send.onclick=async()=>{clearTimeout(timer);await pending;const n=notes();if(!await save())return;try{if(!(await post('/send',{round:NOW,notes:true})).ok)throw 0;sentNotes=n;flash(send,'Sent')}catch(e){saved.textContent='Not sent'}render()};
else if(send)send.onclick=async()=>{clearTimeout(timer);await pending;send.disabled=true;if(!await save()){render();return}try{if(!(await post('/send',{round:NOW})).ok)throw 0;send.textContent='Sent'}catch(e){saved.textContent='Not sent';render()}};
render();if(cur&&NOW>1)cur.scrollIntoView()})();
"""

LOCK_JS = """<div id="statusbar" role="status" style="display:none;position:fixed;right:14px;bottom:14px;z-index:9;max-width:360px;padding:8px 12px;border-radius:8px;background:#1d4ed8;color:#fff;font:14px system-ui"></div><div id="lockbar" style="display:none;position:sticky;top:0;z-index:9;padding:8px 12px;background:#b45309;color:#fff;font:600 14px system-ui"></div>
<script>(()=>{const REV=%s;const f0=window.fetch.bind(window);window.fetch=(u,o)=>{if(o&&o.method==='POST')o.headers=Object.assign({},o.headers,{'X-Page-Rev':REV});return f0(u,o)};
let was=null;const set=l=>{if(l===was)return;was=l;const b=document.getElementById('lockbar');b.style.display=l?'block':'none';b.textContent=l;
document.querySelectorAll('textarea,input,select,button').forEach(e=>{if(l){e.dataset.lk=e.disabled?'1':'';e.disabled=true}else if(e.dataset.lk!==undefined){e.disabled=e.dataset.lk==='1';delete e.dataset.lk}})};
const mins=x=>x<1?'under a minute':Math.floor(x)+' min';
const show=w=>{const b=document.getElementById('statusbar');b.style.display=w?'block':'none';if(!w)return;const m=w.seconds/60;
b.textContent='Claude: '+w.text+' · '+(!w.minutes?mins(m)+' so far':m<=w.minutes?mins(m)+' of about '+w.minutes+' min':mins(m)+', longer than the '+w.minutes+' min estimated')};
const poll=async()=>{try{const s=await(await f0('/status',{cache:'no-store'})).json();if(s.rev!==REV&&!s.locked){location.reload();return}set(s.locked);show(s.status)}catch(e){}setTimeout(poll,2000)};setTimeout(poll,400)})();</script>"""


# --- command line -----------------------------------------------------------------------------------

def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="Worksheets: a pre-planned task as rounds on a local page.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("new"); p.add_argument("dir"); p.add_argument("title")
    p.add_argument("--no-open", action="store_true"); p.add_argument("--no-serve", action="store_true")
    for name in ("build", "wait", "stop"):
        sub.add_parser(name).add_argument("dir")
    p = sub.add_parser("status"); p.add_argument("dir"); p.add_argument("text", nargs="?"); p.add_argument("--minutes", type=int)
    p = sub.add_parser("next"); p.add_argument("dir"); p.add_argument("result")
    p = sub.add_parser("actions"); p.add_argument("dir"); p.add_argument("round", nargs="?", type=int)
    p = sub.add_parser("close"); p.add_argument("dir"); p.add_argument("--summary", action="append", required=True)
    p = sub.add_parser("serve"); p.add_argument("dir"); p.add_argument("--port", type=int, default=8830)
    a = ap.parse_args(argv)
    d = Path(a.dir).expanduser().resolve()
    try:
        if a.cmd == "new":
            print(new(d, a.title, serve_it=not a.no_serve, open_it=not a.no_open))
        elif a.cmd == "build":
            print(build(d))
        elif a.cmd == "wait":
            print(wait(d))
        elif a.cmd == "status":
            if a.text:
                write_status(d, a.text, a.minutes)
            else:
                (d / "STATUS").unlink(missing_ok=True)
        elif a.cmd == "next":
            print(next_round(d, a.result))
        elif a.cmd == "actions":
            print(json.dumps(actions(d, a.round), indent=1, ensure_ascii=False))
        elif a.cmd == "close":
            print(close(d, a.summary))
        elif a.cmd == "serve":
            serve(d, a.port)
        elif a.cmd == "stop":
            stop(d)
    except SpecError as e:
        print(f"worksheet.json: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
