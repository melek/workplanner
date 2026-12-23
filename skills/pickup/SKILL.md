---
name: pickup
description: "Pick up an workplanner task in this session. Reads task context from the session, marks it in_progress, and starts planning the work. Use when opening a new Claude session to work on a specific task."
argument-hint: "[task — t3, index, or search term]"
allowed-tools: Read, Write, Edit, Glob, Grep, Bash, AskUserQuestion, Agent, ToolSearch
---

# Pickup

Pick up an workplanner task in this Claude session. Collects task context and starts planning.

**Plugin root:** `${CLAUDE_PLUGIN_ROOT}`
**Transition CLI:** `${CLAUDE_PLUGIN_ROOT}/bin/transition.py`

## Profile resolution

Resolve `PROFILE_ROOT` once and reuse. Do not hardcode `~/.workplanner/profiles/active/…`.

```bash
PROFILE_ROOT=$(wpl profile whoami --print-root)
```

## Arguments

`$ARGUMENTS`

- Task ID like `t3` → pick up task at index 2
- Integer like `2` → pick up task at index 2
- Search term like `API` or `dashboard` → find matching task by title/ref
- Empty → show available tasks and ask which one

## Procedure

### Step 1: Load session state

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/bin/transition.py" status
```

Parse the JSON output. If no session exists, stop: "No active session. Run `/workplanner:start` first."


### Profile addenda for this skill

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/bin/transition.py" addenda --for pickup
```

Sections it prints are this profile's overrides for `/pickup` (issue #82). Apply each one at the step it names, in place of the default behavior described here. "No profile addenda for pickup." means there are none.

Also read the authorization scope: `python3 "${CLAUDE_PLUGIN_ROOT}/bin/transition.py" authorization`. Step 6 uses it.

### Step 2: Identify the task

**If argument is a task ID or index:** look it up directly in the status output.

**If argument is a search term:** match against task titles and refs (case-insensitive). If multiple matches, list them and ask.

**If no argument:** list all pending and in_progress tasks, ask which one.

If the task is already `done`, `blocked`, or `deferred`, warn and confirm before proceeding.

**If the task is a parent (has children):** the children are related sub-steps that share the parent's gate. Read them alongside the parent and present the whole group in Step 6 rather than picking up the parent in isolation. Children are tasks whose `parent` field points at this task's index; `wpl status` renders them nested below the parent.

### Step 3: Mark in_progress

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/bin/transition.py" switch <index>
```

### Step 4: Check for existing briefing

Look for a pre-generated briefing in `$PROFILE_ROOT/briefings/{session.date}/`:

```bash
ls "$PROFILE_ROOT/briefings/{session.date}/" 2>/dev/null | grep "{task.uid}"
```

A briefing matches if the filename contains the task's UID.

**If a briefing exists:** Read it and use its Context, Key Decisions, Draft Plan, and Ready to Execute sections as the primary context source. Skip or abbreviate Step 5's live context gathering — the briefing already did this research.

**If no briefing exists:** Proceed to Step 5 for live context gathering. Optionally note: "No pre-plan briefing found. Gathering context now..."

### Step 5: Gather context (skip if briefing covers it)

Read the task object from session state. For each available context source:

- **`ref` field** (Linear issue): fetch the issue via Linear MCP (`get_issue`) for description, comments, status
- **`url` field**: note it for reference
- **`notes` field**: read for any handoff instructions or prior context
- **Related files**: if notes mention file paths, read them

If a briefing was found in Step 4, only fetch context for things the briefing flagged as needing fresh data (e.g., "Ready to Execute: No — check Linear for update from Sam").

### Step 6: Present and plan

Present a summary:

```
## Picking up: t3 — <title>
**Source:** <source> | **Estimate:** ~<est>m
**Briefing:** <"pre-planned" with relative age, or "live context">

### What I understand
<1-3 sentences about what this task involves>

### Key decisions
<from briefing or gathered context — bullet list of open questions>

### Suggested approach
<proposed steps — from briefing's Draft Plan if available, refined with any fresh context>

### Needs its own yes
<each step above that the authorization scope says needs separate approval (posting, publishing, merging, pushing, writes to shared systems…), one per line; "None" if there are none>
```

Then ask: "Ready to start, or want to adjust the approach?" A yes to this covers the plan's local, reversible steps. The items under **Needs its own yes** still need their own yes, each when you reach it (issue #82).

**Breaks.** Starting the task (`wpl switch`) may shift an adjacent break to the other side of it; the output says so. See "Breaks" in `/workplanner:start` for how to handle breaks the person mentions.

**Offer a worksheet when it fits.** If the approach has ordered steps that need the user's decisions, edits or approval along the way (decide, then build, then review, then publish), add one line offering to run it as an ergonomic worksheet instead of a back-and-forth in chat: a local page laid out as rounds that they answer and send (`/workplanner:worksheet`, issue #92). Only offer; start one only if they say so.

## Notes

- This skill is the local-session counterpart of `/workplanner:dispatch` (which spawns a new tmux pane)
- The user may run this from a different Claude session than the one that ran `/workplanner:start`
- Always use `transition.py` for state changes, never edit the session JSON directly. Opening the day (`/start` assembly) is the one place a skill writes it; closing uses `wpl session close`
- To record context while working (a link to where the task was resolved, a follow-up detail), use `wpl edit tN --append-notes "..."` or `--url`. If the task turns out to need no work, close it with `wpl drop tN --reason "..."` rather than `done`
