---
name: worksheet
description: "Present a pre-planned task as rounds on a local page: the person answers a round and sends it, Claude does its part and opens the next. Use for a task with several steps that need the person's decisions, edits or approval (decide, build, review, publish), instead of a long back-and-forth in chat."
argument-hint: "[task — t3, or what the worksheet is for]"
allowed-tools: Read, Write, Edit, Bash
---

# Worksheet

A worksheet is a local page for one task, laid out as rounds. In the person's rounds they pick options, edit drafts, tick what may go ahead and leave notes, then send the round from the page. In Claude's rounds the page shows the plan first: the person annotates it and presses **Go ahead**, and can send notes while Claude works. The page becomes the person's interface to Claude for that task.

**Tool:** `python3 ${CLAUDE_PLUGIN_ROOT}/bin/worksheet.py` (below: `worksheet.py`). Python 3.9+ standard library; served on 127.0.0.1 only.

## When to use one

- A pre-planned task with steps that depend on the person: an EA handing over a task to complete step by step, a release with drafts to approve, a review of a set of items that need a human call, a batch of updates to post.
- Not for a single question or a single draft: ask those in chat.

## How

1. **Write the spec.** `worksheet.py new <dir> "<title>"` makes `<dir>/worksheet.json` (a skeleton if there is none), builds the page, serves it and opens the browser. Use the task's own working folder, never the plugin's. Then edit `worksheet.json` and run `worksheet.py build <dir>`: the open page reloads by itself. The format is in the tool's docstring (`worksheet.py --help` lists the commands); `docs/examples/worksheet-example.json` shows every kind of step.
2. **Wait for the person.** Run `worksheet.py wait <dir>` in the background. It returns when they send a round, press Go ahead, or send notes, and prints the answers: choices by label, drafts in full, ticks, notes.
3. **Do the round's work.** In Claude's rounds, set what you're doing with `worksheet.py status <dir> "<what>" [--minutes N]` at each step, and keep a `wait` running so notes reach you.
4. **Open the next round.** Write its steps into `worksheet.json`, then `worksheet.py next <dir> "<one-line result>"` (Markdown links allowed). A Claude round opens as a plan for the person to annotate; start only after Go ahead.
5. **Act on approvals.** `worksheet.py actions <dir> [round]` prints the ticked steps as JSON: target, the person's final wording, and their note. Do exactly those, in order.
6. **Close.** `worksheet.py close <dir> --summary "<line>" [--summary ...]` writes `WORKSHEET-CLOSED.html` (read-only, works from `file://`) and stops the server. Summary lines are outcomes with links, 2–4 of them.

## Rules

- **Sending a round is the person's go** for what that round's `sends` text says, including posts on steps they ticked Ready. Say exactly what it covers. Nothing else is approved by it. When the round's choices lead to different outcomes, the `sends` text says what sending does for each ("Sending closes the worksheet; if you pick *Claude merges it*, Claude merges first").
- **Drafts that depend on a round's answers go in the next round,** written after it's sent, not as its last card.
- **Notes are messages.** A note on any step, the **Message for Claude** box on the send card, or a note sent while Claude works counts the same as a message in chat: read it before acting (`wait` prints the message first, as MESSAGE), add the steps it asks for, and answer it on the page in the next round if it raises a question.
- **Who acts.** Prose on the page speaks to the person as "you". Options are the person's lines, so they read in the first person, like dialogue choices: "I'll review and merge it", "Claude merges it". Name Claude in the third person in options; never write "I" or "myself" for Claude.
- **Recommend, don't decide.** A `rec` is preselected and marked; the page flags every answer still at its untouched default ("default, not changed"), and so does `wait`, so a clicked-through round is visible. Leave `rec` out when the answer must be the person's own. On a `severity: high` step the recommendation is shown but not preselected: the person has to choose. Use high only for steps that need a deliberate answer.
- **Severity is for review worksheets,** where Claude judged a set of items and only some need the person: it orders their attention. A step-by-step task rarely needs it.
- **Ticks.** `confirm` is a tick the round can't be sent without ("I read the diff"); `ready` is an optional approval of an action.
- **Check before you write it down.** Every fact on the page is checked against its source first; if it isn't, the step says so.
- **Plain language.** Short, concrete step titles; no slogans.
- **Local.** Keep the folder with the task's data; if it holds anything sensitive, keep it out of version control.
