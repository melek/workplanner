# workplanner

A Claude Code plugin for daily work-planning. Sweeps your inboxes each morning, builds a prioritized agenda with time estimates, tracks task transitions via CLI throughout the day, and consolidates end-of-day updates. Supports multiple life contexts (work, home, side projects) through a profile system.

## Install

Add via the marketplace entry in `~/.claude/settings.json`:

```json
"extraKnownMarketplaces": {
  "melek-claude-code-plugins": {
    "source": { "source": "github", "repo": "melek/workplanner" },
    "autoUpdate": true
  }
},
"enabledPlugins": {
  "workplanner@melek-claude-code-plugins": true
}
```

Or install from a local clone:

```bash
claude plugin add .    # from the repo root
```

## Usage

### Skills

Eight skills handle distinct phases of the day:

```
/workplanner:start      # Morning assembly — inbox sweep, triage, agenda build
/workplanner:eod        # End-of-day — finalize tasks, draft updates, close session
/workplanner:pre-plan   # Generate task briefings ahead of time
/workplanner:pickup     # Resume a task with pre-planned context
/workplanner:dispatch   # Hand off a task to a new tmux session
/workplanner:horizon    # Review and manage the backlog
/workplanner:freeze     # Save/restore tmux sessions across reboots
/workplanner:worksheet  # Present a pre-planned task as rounds on a local page
```

**Worksheets** turn a pre-planned task into a local page laid out as rounds. In your rounds you pick options, edit drafts, tick what may go ahead and leave notes, then send the round from the page; in Claude's rounds you review its plan, press Go ahead, and can send notes while it works. Claude edits only a small spec file (`worksheet.json`) and drives the page with `bin/worksheet.py` (`new`, `wait`, `status`, `next`, `actions`, `close`). It is served on 127.0.0.1 only, uses no external assets, and a closed worksheet is a read-only file. Example spec: [`docs/examples/worksheet-example.json`](docs/examples/worksheet-example.json).

### Breaks

A routine you keep every day (a lunch, a care routine) goes in `protected_blocks`, in `user.json` for every profile or in a profile's `config.json` for that context only, with optional `"days": ["mon", …]`. Each morning `/start` places the day's breaks in the list where you'd reach them doing the tasks in order. A break is something to observe, not to check off: it shows as a divider with its own time (`── 🍽 12:00–12:30 Lunch ──`).

The list is a recommended order, so a break's place is an estimate. Starting a task directly above or below a break moves the break to the right side of it: after the task if you start before the break's midpoint, before it otherwise. A lunch at 12:00–12:30 therefore hops past tasks you start before 12:15 and stays put after that. Breaks ahead of you come off the time budget. `wpl break add | move | remove` handles one-off breaks and corrections (issue #94).

### CLI

Task transitions during the day go through the `wpl` CLI:

```bash
wpl done                              # Mark current task done, advance
wpl blocked "waiting on deploy"       # Mark blocked with reason
wpl defer                             # Defer to tomorrow
wpl add "Quick PR review" --est 15    # Add a task
wpl switch t3                         # Switch focus to task 3
wpl move t5 --to t2                   # Reorder tasks
wpl backlog "Future idea" --target next-week  # Send to backlog
wpl status                            # Print session summary
wpl undo                              # Undo last mutation
```

The `wpl` wrapper lives at `~/.workplanner/wpl`. Add it to your PATH:

```bash
echo 'export PATH="$HOME/.workplanner:$PATH"' >> ~/.zshrc
```

### Profiles

Workplanner supports multiple contexts via profiles. Each profile has independent config, session state, and backlog:

```bash
wpl profile list                  # Show all profiles
wpl profile create home           # Create a new profile
wpl profile switch home           # Switch active profile
wpl profile delete old-project    # Remove a profile
```

First-run setup creates your initial profile through a guided interview.

### Dashboard

A tmux pane shows live task progress:

```
 WORKPLAN  Mon 03 Mar — W10
------------------------------
 t1  API review            25m  done
 t2  Classifier tuning   14m/30m  active
 t3  Team channel reply     ~15m
 -- 12:00-13:00 Lunch --
 t4  Benchmark analysis     ~1h
 t5  Weekly check-in       ~30m
------------------------------
 Done: 1/5  |  Budget: ~2h15m
 EOD: 17:00 |  Buffer: OK
```

Opened automatically during morning assembly. Uses `fswatch` for live updates (polls without it).

#### Clickable task links

A task with a `url` shows its ref tag underlined (`[PROJ-123]`), or an underlined `↗` when it has no ref. `wpl open t3` opens a task's url in the browser. To open it by clicking the row in the dashboard pane, add this binding to `~/.tmux.conf` (tmux 3.2+, with `set -g mouse on`):

```
bind -n MouseDown1Pane if -F '#{m:*bin/dashboard*,#{pane_start_command}}' { select-pane -t = ; run-shell -b "cd #{q:pane_current_path} && ~/.workplanner/bin/wpl open --line #{q:mouse_line}" } { select-pane -t = ; send-keys -M }
```

In the dashboard pane, a click hands the clicked row to `wpl open --line`, which opens the url of the task on it and does nothing for any other row. The command runs in the dashboard pane's directory, so `wpl` resolves the same profile the dashboard shows. tmux runs `run-shell` in the session's start directory otherwise, and `run-shell -c` does not expand formats. In every other pane the binding keeps tmux's default click behaviour. If your config already binds `MouseDown1Pane`, merge its commands into the second block.

The binding uses tmux rather than terminal hyperlinks (OSC 8), which not every terminal supports, so it works in any terminal that reports mouse clicks to tmux.

## Architecture

Three-layer separation:

- **Engine** (`bin/`) — CLI and state management. Methodology-agnostic. Atomic JSON writes.
- **Methodology** (`docs/methodology.md`) — Productivity philosophy. Seven principles. Customizable via config; deviations tracked in the decision log.
- **Integrations** (inbox runbooks in `docs/`) — Config-driven data source procedures. No hardcoded MCP servers.

State lives in `~/.workplanner/profiles/<name>/`. The session JSON is the single source of truth — dashboard and agenda are derived views.

For full architecture details, see [SPECIFICATION.md](SPECIFICATION.md).

## Methodology

Workplanner ships with a GTD-influenced productivity methodology covering triage, estimation, deferral reckoning, and more. Every default is overridable; changes are recorded in the decision log with rationale.

See [docs/methodology.md](docs/methodology.md) for the full philosophy.

## Dependencies

- **Python 3.9+** (stdlib only, no pip packages)
- **Claude Code** (plugin host)
- **Optional:** MCP servers for inbox sources (Linear, Gmail, Google Calendar, Slack, GitHub). All integrations degrade gracefully.
- **Optional:** `fswatch` for responsive dashboard updates (polls without it)
- **Optional:** `tmux` for dashboard pane and task dispatch

## Development

**Source:** https://github.com/melek/workplanner
**Issues:** [GitHub Issues](https://github.com/melek/workplanner/issues)

No build step, no test suite, no linter. Run the CLI directly:

```bash
python3 bin/transition.py status
python3 bin/transition.py profile list
python3 bin/transition.py decision list
```

## License

MIT
