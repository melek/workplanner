#!/usr/bin/env python3
"""Deterministic state mutations for workplanner.

All commands: read session -> validate -> mutate -> atomic write -> render -> print confirmation.
Exit 0 on success, 1 on precondition failure.

Python 3.9+ stdlib only.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # Windows: no advisory locks; run single-writer as before.
    fcntl = None

WPL_ROOT = Path(os.environ["WPL_ROOT"]) if os.environ.get("WPL_ROOT") else Path.home() / ".workplanner"
# An overridden root (tests, sandboxes) must not touch machine-global state:
# the /tmp/wp legacy symlinks or the one-time ~/work-planning migration.
WPL_ROOT_OVERRIDDEN = bool(os.environ.get("WPL_ROOT"))


# ── Profile resolution ──────────────────────────────────────────────
#
# Profile selection is path-based: each profile declares which filesystem
# paths it serves via its config.json "workspaces: [...]" list. The cwd
# determines the profile by longest-prefix match, with no consultation of
# the global `active` symlink. This eliminates the race where concurrent
# sessions in different profiles clobber each other via symlink flips
# (issue #10). Escape hatches: `--profile NAME` CLI flag, `WPL_PROFILE`
# env var, and a single-profile-without-workspaces fallback.

# Set by main() from the top-level --profile flag, if provided. Overrides
# env-var and path-based resolution.
PROFILE_OVERRIDE = None


def resolved_via_source():
    """Describe how the current process resolved its profile.

    Returns one of: "cli-flag", "env-var", "cwd-match",
    "single-profile-fallback", or "unresolved". Mirrors the precedence
    ladder in `resolve_profile_root()` without re-running any side
    effects. Surfaced in JSON responses (finding 8) and in the --profile
    breadcrumb printed to stdout when an override is active.
    """
    if PROFILE_OVERRIDE:
        return "cli-flag"
    if os.environ.get("WPL_PROFILE", "").strip():
        return "env-var"
    cwd = _normalize_path(os.getcwd())
    matched, _ = _resolve_by_cwd(cwd)
    if matched is not None:
        return "cwd-match"
    all_profiles = list(_iter_profile_dirs())
    if len(all_profiles) == 1 and not _profile_workspaces(all_profiles[0]):
        return "single-profile-fallback"
    return "unresolved"


def resolved_via_human(source):
    """Human-readable label for the breadcrumb line.

    Distinct from `resolved_via_source()` because the stdout line uses
    prose ("via --profile flag") while the JSON field uses a stable
    machine identifier ("cli-flag").
    """
    return {
        "cli-flag": "via --profile flag",
        "env-var": "via $WPL_PROFILE",
        "cwd-match": "via cwd match",
        "single-profile-fallback": "via single-profile fallback",
        "unresolved": "unresolved",
    }.get(source, source)


def _normalize_path(raw):
    """Return the absolute, symlink-resolved form of a path string.

    `~` is expanded; the path is not required to exist (realpath handles
    missing components on modern systems). Used both for cwd and for
    workspace paths declared in profile configs.
    """
    return os.path.realpath(os.path.expanduser(str(raw)))


def _path_is_prefix(prefix, path):
    """True iff `path` equals `prefix` or is nested under it.

    Uses path-component matching so `/foo/bar` does NOT match `/foo/barn`.
    Both arguments should already be normalized via `_normalize_path`.
    """
    if prefix == path:
        return True
    # Ensure the prefix ends with the separator so we compare components,
    # not substring bytes. `/` is already separator-terminated in effect.
    if prefix.endswith(os.sep):
        return path.startswith(prefix)
    return path.startswith(prefix + os.sep)


def _iter_profile_dirs():
    """Yield profile directory Paths, skipping the `active` alias."""
    profiles_dir = WPL_ROOT / "profiles"
    if not profiles_dir.is_dir():
        return
    for d in sorted(profiles_dir.iterdir()):
        if d.is_dir() and d.name != "active":
            yield d


def _read_profile_config(profile_dir):
    """Load `config.json` for a profile, returning `{}` on any failure.

    Used by profile-resolution code that can't call `load_config()` (which
    itself depends on profile resolution — circular).
    """
    try:
        with open(profile_dir / "config.json") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _profile_workspaces(profile_dir):
    """Return the normalized `workspaces: [...]` list for a profile.

    Non-string entries are skipped silently; the validator (`wpl profile
    validate`, not implemented in this pass) would surface the problem.
    """
    cfg = _read_profile_config(profile_dir)
    raw = cfg.get("workspaces") or []
    if not isinstance(raw, list):
        return []
    out = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            continue
        out.append(_normalize_path(entry))
    return out


def _detect_workspace_overlaps():
    """Return a list of (path, [profile_name, ...]) for duplicate workspace claims.

    Two profiles claiming the *identical* workspace path is an
    unresolvable ambiguity. Proper-prefix cases are intentional
    (longest-match wins) and are not reported here.
    """
    by_path = {}
    for d in _iter_profile_dirs():
        for ws in _profile_workspaces(d):
            by_path.setdefault(ws, []).append(d.name)
    return [(path, names) for path, names in sorted(by_path.items())
            if len(names) > 1]


def _resolve_by_cwd(cwd=None):
    """Longest-prefix match of cwd against declared workspaces.

    Returns (profile_dir, matched_workspace_path) or (None, None).
    """
    if cwd is None:
        cwd = _normalize_path(os.getcwd())
    best = None  # (length, profile_dir, workspace_path)
    for d in _iter_profile_dirs():
        for ws in _profile_workspaces(d):
            if _path_is_prefix(ws, cwd):
                # Length ranks by string length; since all are normalized
                # absolute paths, longer string = deeper path.
                if best is None or len(ws) > best[0]:
                    best = (len(ws), d, ws)
    if best is None:
        return None, None
    return best[1], best[2]


def _find_profile_by_name(name):
    """Return the profile directory for `name`, or None."""
    candidate = WPL_ROOT / "profiles" / name
    if candidate.is_dir() and candidate.name != "active":
        return candidate
    return None


def _first_run_prompt(cwd):
    """Interactive prompt when cwd isn't associated with any profile.

    Returns the resolved profile directory (after association/creation) or
    None if the user cancels. Called only when stdin is a TTY and
    $WPL_CHILD != "1".
    """
    print(f"Current directory '{cwd}' isn't associated with any profile.",
          file=sys.stderr)
    existing = [d.name for d in _iter_profile_dirs()]
    if existing:
        print("", file=sys.stderr)
        print("Existing profiles:", file=sys.stderr)
        for name in existing:
            wss = _profile_workspaces(WPL_ROOT / "profiles" / name)
            if wss:
                print(f"  - {name}: {', '.join(wss)}", file=sys.stderr)
            else:
                print(f"  - {name}: (no workspaces)", file=sys.stderr)
        print("", file=sys.stderr)
    print("Options:", file=sys.stderr)
    print("  [1] Associate this directory with an existing profile",
          file=sys.stderr)
    print("  [2] Create a new profile here", file=sys.stderr)
    print("  [3] Cancel", file=sys.stderr)
    try:
        choice = input("Choice [1/2/3]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None

    if choice == "1":
        if not existing:
            print("No existing profiles to associate.", file=sys.stderr)
            return None
        try:
            name = input(f"Profile name ({'/'.join(existing)}): ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        target = _find_profile_by_name(name)
        if target is None:
            print(f"Profile '{name}' does not exist.", file=sys.stderr)
            return None
        # Check overlap before writing.
        for d in _iter_profile_dirs():
            if d.name == name:
                continue
            if cwd in _profile_workspaces(d):
                print(f"Profile '{d.name}' already claims '{cwd}'. "
                      f"Disassociate it first.", file=sys.stderr)
                return None
        _add_workspace_to_profile(target, cwd)
        print(f"Associated '{cwd}' with profile '{name}'.", file=sys.stderr)
        return target
    elif choice == "2":
        try:
            name = input("New profile name: ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not name:
            return None
        if not (name.isidentifier() or name.replace("-", "").isalnum()):
            print(f"Invalid profile name '{name}'.", file=sys.stderr)
            return None
        if _find_profile_by_name(name) is not None:
            print(f"Profile '{name}' already exists.", file=sys.stderr)
            return None
        target = _create_profile(name, workspaces=[cwd])
        print(f"Created profile '{name}' associated with '{cwd}'.",
              file=sys.stderr)
        return target
    else:
        return None


def _quiet_profile_root():
    """Resolution steps 1–3 only: no prompt, no error output (#82).

    For best-effort lookups that must not change what a command prints,
    such as applying the profile timezone before the command runs.
    Returns None where resolve_profile_root() would prompt or fail.
    """
    override = PROFILE_OVERRIDE or os.environ.get("WPL_PROFILE", "").strip() or None
    if override:
        return _find_profile_by_name(override)
    matched, _ws = _resolve_by_cwd(_normalize_path(os.getcwd()))
    if matched is not None:
        return matched
    all_profiles = list(_iter_profile_dirs())
    if len(all_profiles) == 1 and not _profile_workspaces(all_profiles[0]):
        return all_profiles[0]
    return None


def resolve_profile_root():
    """Resolve the active profile directory.

    Resolution order:
      1. Explicit override: `--profile NAME` CLI flag (PROFILE_OVERRIDE)
         or `$WPL_PROFILE` env var. Bypasses path resolution entirely.
      2. Path-based: longest-prefix match of cwd against each profile's
         declared `workspaces: [...]`.
      3. Single-profile fallback: if exactly one profile exists and it
         has no workspaces declared, use it (low-friction single setup).
      4. First-run prompt: if stdin is a TTY and `$WPL_CHILD != "1"`,
         prompt the user to associate or create.
      5. Fail loudly with a diagnostic listing known profiles.

    The `active` symlink is NOT consulted. It's preserved for backward
    compatibility with external integrations (`wpl profile switch` still
    updates it) but no longer participates in resolution.
    """
    # (1) Explicit override — CLI flag wins over env var.
    override = PROFILE_OVERRIDE or os.environ.get("WPL_PROFILE", "").strip() or None
    if override:
        target = _find_profile_by_name(override)
        if target is None:
            fail(f"Profile '{override}' does not exist. "
                 f"Known: {', '.join(d.name for d in _iter_profile_dirs()) or '(none)'}.")
        return target

    # (2) Path-based match.
    cwd = _normalize_path(os.getcwd())
    matched, _ws = _resolve_by_cwd(cwd)
    if matched is not None:
        return matched

    # (3) Single-profile fallback (only if that profile declares no workspaces).
    all_profiles = list(_iter_profile_dirs())
    if len(all_profiles) == 1 and not _profile_workspaces(all_profiles[0]):
        return all_profiles[0]

    # (4) First-run prompt if interactive and not a subprocess.
    is_tty = sys.stdin.isatty() if hasattr(sys.stdin, "isatty") else False
    is_child = os.environ.get("WPL_CHILD", "") == "1"
    if is_tty and not is_child and all_profiles:
        result = _first_run_prompt(cwd)
        if result is not None:
            return result

    # (5) Fail with a helpful diagnostic.
    lines = [f"Current directory '{cwd}' is not associated with any profile."]
    if all_profiles:
        lines.append("")
        lines.append("Known profiles and their workspaces:")
        for d in all_profiles:
            wss = _profile_workspaces(d)
            if wss:
                lines.append(f"  - {d.name}: {', '.join(wss)}")
            else:
                lines.append(f"  - {d.name}: (no workspaces declared)")
        lines.append("")
        lines.append("To fix, run one of:")
        lines.append(f"  wpl profile associate <name> {cwd}")
        lines.append(f"  wpl --profile <name> <command>")
        lines.append(f"  WPL_PROFILE=<name> wpl <command>")
    else:
        lines.append("No profiles exist yet. Run /workplanner:start to set up, "
                     "or: wpl profile create <name> --workspace <path>")
    fail("\n".join(lines))


def _add_workspace_to_profile(profile_dir, workspace_path):
    """Append a workspace path to a profile's config.json, writing atomically.

    Normalizes the path, checks for overlap with other profiles (same-path
    conflict only — proper-prefix overlaps are intentional), and fails
    loudly on conflict. No-op if the path is already present.
    """
    workspace_path = _normalize_path(workspace_path)
    # Overlap check — same path claimed by another profile is ambiguous.
    for d in _iter_profile_dirs():
        if d == profile_dir:
            continue
        if workspace_path in _profile_workspaces(d):
            fail(f"Workspace '{workspace_path}' is already claimed by "
                 f"profile '{d.name}'. Disassociate it there first.")
    config_path = profile_dir / "config.json"
    cfg = _read_profile_config(profile_dir)
    current = cfg.get("workspaces") or []
    if not isinstance(current, list):
        current = []
    # Normalize for comparison; store the normalized form too.
    normalized = [_normalize_path(p) for p in current
                  if isinstance(p, str) and p.strip()]
    if workspace_path in normalized:
        return  # already present
    normalized.append(workspace_path)
    cfg["workspaces"] = normalized
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(config_path) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.rename(tmp, str(config_path))


def _remove_workspace_from_profile(profile_dir, workspace_path):
    """Remove a workspace path from a profile's config.json. Idempotent."""
    workspace_path = _normalize_path(workspace_path)
    config_path = profile_dir / "config.json"
    cfg = _read_profile_config(profile_dir)
    current = cfg.get("workspaces") or []
    if not isinstance(current, list):
        return
    filtered = [_normalize_path(p) for p in current
                if isinstance(p, str) and p.strip()
                and _normalize_path(p) != workspace_path]
    cfg["workspaces"] = filtered
    tmp = str(config_path) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.rename(tmp, str(config_path))


def _create_profile(name, workspaces=None):
    """Create a new profile directory with baseline config. Returns the dir.

    Overlap checks run *before* any filesystem mutation so a rejected
    create leaves the `profiles/` tree untouched.
    """
    profiles_dir = WPL_ROOT / "profiles"
    target = profiles_dir / name
    cfg = {}
    normalized = []
    if workspaces:
        normalized = [_normalize_path(w) for w in workspaces]
        for ws in normalized:
            for d in _iter_profile_dirs():
                if ws in _profile_workspaces(d):
                    fail(f"Workspace '{ws}' is already claimed by "
                         f"profile '{d.name}'.")
        cfg["workspaces"] = normalized
    profiles_dir.mkdir(parents=True, exist_ok=True)
    target.mkdir()
    (target / "session").mkdir()
    (target / "session" / "agendas" / "archive").mkdir(parents=True)
    (target / "briefings").mkdir()
    with open(target / "config.json", "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    with open(target / "backlog.json", "w") as f:
        f.write('{"schema_version": 1, "items": []}\n')
    # If no active symlink, set this as active (preserves backward compat
    # for anything reading the symlink directly, though resolution no
    # longer relies on it).
    active_link = profiles_dir / "active"
    if not active_link.exists():
        active_link.symlink_to(name)
    return target


def resolve_paths():
    """Return a namespace of resolved paths for the active profile."""
    root = resolve_profile_root()
    class P:
        PROFILE_ROOT = root
        PROFILE_NAME = root.name  # concrete name, not the 'active' alias
        SESSION = root / "session" / "current-session.json"
        CONFIG = root / "config.json"
        BACKLOG = root / "backlog.json"
        UNDO_LOG = root / "undo.jsonl"
        ARCHIVE_DIR = root / "session" / "agendas" / "archive"
        DASHBOARD = root / "session" / "dashboard-view.txt"
        EVENTS = root / "session" / "events.json"
        AGENDAS = root / "session" / "agendas"
        BRIEFINGS = root / "briefings"
        # Session-handoff docs (local narrative) live under the *concrete*
        # profile-name path, never under profiles/active/. This sidesteps the
        # known profile-symlink race (issue #10) for this artifact.
        HANDOFFS = root / "handoffs"
        LOCK = root / ".wpl.lock"
        MUTATION_LOG = root / "mutations.jsonl"
    return P


# Held for the rest of the process once taken, so a command's whole
# load → mutate → save cycle is serialized against other wpl processes
# on the same profile (issue #54). Released by the OS at exit.
_PROFILE_LOCK = None
LOCK_TIMEOUT_S = 10


def lock_profile():
    """Take the exclusive per-profile lock, waiting up to LOCK_TIMEOUT_S."""
    global _PROFILE_LOCK
    if _PROFILE_LOCK is not None or fcntl is None:
        return
    paths = resolve_paths()
    try:
        fd = open(paths.LOCK, "a")
    except OSError:
        return  # fail open: an unwritable profile dir shouldn't block reads
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() > deadline:
                fd.close()
                fail(f"Another wpl process has held the {paths.PROFILE_NAME} "
                     f"profile lock for over {LOCK_TIMEOUT_S}s. Retry, or check "
                     f"for a hung wpl process.")
            time.sleep(0.05)
    _PROFILE_LOCK = fd


USER_JSON = WPL_ROOT / "user.json"
DECISION_LOG = WPL_ROOT / "decision-log.json"
RENDER = Path(__file__).resolve().parent / "render_dashboard.py"
MAX_UNDO = 20


# ── Utilities ────────────────────────────────────────────────────────


def generate_uid():
    """8-char stable UID for a task."""
    return uuid.uuid4().hex[:8]


def backfill_uids(session):
    """Ensure all tasks have a uid (migration safety)."""
    changed = False
    for task in session.get("tasks", []):
        if "uid" not in task:
            task["uid"] = generate_uid()
            changed = True
    return changed


def load_user_json():
    """Load user.json, returning empty dict on failure."""
    try:
        with open(USER_JSON) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


# One-shot flag so the inbox_slack_channels deprecation warning fires at
# most once per process even if load_config() runs multiple times.
_INBOX_SLACK_CHANNELS_WARNED = False


def _fold_inbox_slack_channels(config):
    """Merge legacy `inbox_slack_channels` into canonical `slack_channel_ids`.

    The two fields held identical channel-name -> ID maps in every profile
    the plugin has shipped against; keeping both as live config creates a
    drift risk (update one, forget the other) and a lookup ambiguity for
    skill authors. See https://github.com/melek/workplanner/issues/27.

    Behavior:
    - If only `slack_channel_ids` is present: no-op.
    - If only `inbox_slack_channels` is present: copy it to `slack_channel_ids`,
      emit a one-time stderr warning, leave the legacy key in place so the
      user's config.json is untouched.
    - If both are present: canonical (`slack_channel_ids`) wins on any key
      conflict; non-conflicting keys from the legacy map are folded in; one-
      time warning fires. Legacy key is left in place.

    Skills should read `slack_channel_ids` exclusively from this point on.
    """
    global _INBOX_SLACK_CHANNELS_WARNED
    if not isinstance(config, dict):
        return
    legacy = config.get("inbox_slack_channels")
    if not isinstance(legacy, dict):
        return
    canonical = config.get("slack_channel_ids")
    if not isinstance(canonical, dict):
        canonical = {}
        config["slack_channel_ids"] = canonical
    # Canonical wins on conflict; pull in only keys the canonical map lacks.
    for k, v in legacy.items():
        if k not in canonical:
            canonical[k] = v
    if _INBOX_SLACK_CHANNELS_WARNED:
        return
    _INBOX_SLACK_CHANNELS_WARNED = True
    print(
        "warning: config.inbox_slack_channels is deprecated; its entries have "
        "been merged into config.slack_channel_ids for this run. "
        "See https://github.com/melek/workplanner/issues/27. "
        "Remove config.inbox_slack_channels from config.json to silence this warning.",
        file=sys.stderr,
    )


def load_config():
    """Load profile config with user.json fallback for timezone/eod_target."""
    paths = resolve_paths()
    try:
        with open(paths.CONFIG) as f:
            config = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        config = {}
    user = load_user_json()
    for key in ("timezone", "eod_target"):
        if key not in config and key in user:
            config[key] = user[key]
    _fold_inbox_slack_channels(config)
    return config


def load_decision_log():
    """Load decision-log.json, returning empty list on failure."""
    try:
        with open(DECISION_LOG) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_decision_log(log):
    """Atomic write of decision log."""
    DECISION_LOG.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(DECISION_LOG) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(log, f, indent=2)
        f.write("\n")
    os.rename(tmp, str(DECISION_LOG))


METHODOLOGY_DEFAULTS = {
    "triage.filter.task_cap": 10,
    "triage.deferrals.reckoning_threshold": 3,
    "triage.source_priority.carryover": "medium",
    "triage.source_priority.linear-p1": "critical",
    "triage.source_priority.linear-p2": "high",
    "triage.source_priority.slack-ping": "high",
    "triage.estimates.slack-ping": 5,
    "triage.estimates.github": 15,
    "triage.estimates.linear-high": 30,
    "triage.estimates.linear-low": 15,
    "triage.estimates.manual": 30,
    "triage.estimates.focus": 30,
    "triage.pre_work.min_minutes_for_task": 5,
    "eod_target": "18:00",
}


def _config_get_nested(config, key):
    """Get a dotted key from nested dict. E.g., 'triage.filter.task_cap'."""
    parts = key.split(".")
    val = config
    for p in parts:
        if isinstance(val, dict):
            val = val.get(p)
        else:
            return None
    return val


def _config_set_nested(config, key, value):
    """Set a dotted key in nested dict, creating intermediate dicts."""
    parts = key.split(".")
    d = config
    for p in parts[:-1]:
        if p not in d or not isinstance(d[p], dict):
            d[p] = {}
        d = d[p]
    # Try to parse value as JSON for proper typing
    try:
        d[parts[-1]] = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        d[parts[-1]] = value


# Module-level flag so the UTC-fallback warning fires at most once per
# process — local_today() is called many times per invocation (status
# header, date fields in payloads, parse_relative_date, decision log,
# etc.), and one warning is plenty.
_TZ_FALLBACK_WARNED = False


def local_today(config=None):
    """Return today's date in the configured timezone.

    Falls back to UTC when no `timezone` key is set on the resolved
    profile. A one-time stderr warning fires on the first fall-through
    per process so the LLM / user can see that the `date` field on the
    header and every JSON payload is UTC-based — not local — and can be
    off by a day. The default stays UTC: guessing the system timezone
    heuristically would violate the "context compiler, not decision
    engine" stance (issue #18, finding 9). The user fixes it
    deliberately via `wpl config set timezone America/Los_Angeles
    --rationale "..."`.
    """
    global _TZ_FALLBACK_WARNED
    cfg = config or {}
    tz_name = cfg.get("timezone")
    if not tz_name:
        if not _TZ_FALLBACK_WARNED:
            _TZ_FALLBACK_WARNED = True
            print(
                "warning: profile has no 'timezone' set; using UTC. "
                "Run 'wpl config set timezone America/Los_Angeles "
                "--rationale \"...\"' to fix.",
                file=sys.stderr,
            )
        tz_name = "UTC"
    return datetime.now(ZoneInfo(tz_name)).date()


# Module-level flag so the stale-session warning fires at most once per
# process, no matter how many times load_session() is called within a
# single invocation.
_STALE_SESSION_WARNED = False


def session_staleness(session, config=None):
    """Return (is_stale, offset_days) for a loaded session.

    `offset_days` is positive when the session's date is older than
    today (the common case), negative if somehow ahead. Missing or
    unparseable `date` returns (False, 0) — no noise, nothing to warn
    about. "Stale" means offset_days >= 1.
    """
    date_str = (session or {}).get("date")
    if not date_str:
        return False, 0
    try:
        session_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return False, 0
    today = local_today(config)
    offset = (today - session_date).days
    return offset >= 1, offset


def load_session():
    """Load current-session.json for the resolved profile.

    On miss, fails with a recovery hint that names `/workplanner:start`
    so an LLM hitting a clean profile knows the next step (issue #18).
    On stale session (date older than today), emits a one-line stderr
    warning — once per process — but does not block. Callers that want
    the staleness state programmatically can call `session_staleness()`.
    """
    global _STALE_SESSION_WARNED
    paths = resolve_paths()
    lock_profile()
    try:
        with open(paths.SESSION) as f:
            session = json.load(f)
    except FileNotFoundError:
        fail(
            "No session file found. Run /workplanner:start to build today's agenda.",
            next_action="/workplanner:start",
        )
    except json.JSONDecodeError as e:
        fail(f"Session JSON parse error: {e}")
    if backfill_uids(session):
        save_session(session, undo=False)
    # Stale-session warning. Fires once per process; the command still
    # runs (graceful degradation). Emitted to stderr regardless of
    # output format — stderr is a separate channel, so JSON consumers
    # parsing stdout are unaffected. JSON consumers also get `is_stale`
    # and `session_date_offset_days` on the status payload for
    # programmatic detection.
    if not _STALE_SESSION_WARNED:
        try:
            is_stale, offset = session_staleness(session, load_config())
        except SystemExit:
            is_stale, offset = False, 0
        if is_stale:
            _STALE_SESSION_WARNED = True
            date_str = session.get("date", "(unknown)")
            noun = "day" if offset == 1 else "days"
            print(
                f"warning: session is from {date_str} ({offset} {noun} old). "
                f"Run /workplanner:start to open today's session.",
                file=sys.stderr,
            )
    return session


def save_undo(session):
    """Append current state to undo log before mutation."""
    paths = resolve_paths()
    try:
        entry = json.dumps({"ts": datetime.now().isoformat(), "state": session})
        with open(paths.UNDO_LOG, "a") as f:
            f.write(entry + "\n")
        # Truncate to MAX_UNDO entries
        lines = paths.UNDO_LOG.read_text().splitlines()
        if len(lines) > MAX_UNDO:
            paths.UNDO_LOG.write_text("\n".join(lines[-MAX_UNDO:]) + "\n")
    except OSError:
        pass  # non-fatal


def save_session(session, undo=True):
    """Atomic write: tmp file then mv. Resolves symlinks to avoid replacing them."""
    paths = resolve_paths()
    if undo:
        try:
            with open(paths.SESSION) as f:
                old = json.load(f)
            save_undo(old)
        except (FileNotFoundError, json.JSONDecodeError):
            pass
    paths.SESSION.parent.mkdir(parents=True, exist_ok=True)
    target = paths.SESSION.resolve()
    tmp = str(target) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(session, f, indent=2)
        f.write("\n")
    os.rename(tmp, str(target))


def render():
    """Re-render dashboard after mutation.

    Threads the resolved profile name through to the subprocess via
    $WPL_PROFILE so render_dashboard.py reads/writes the same profile
    this invocation mutated — not whatever the `active` symlink happens
    to point at. Fixes the split-brain described in issue #16.
    """
    env = dict(os.environ)
    try:
        env["WPL_PROFILE"] = resolve_paths().PROFILE_NAME
    except SystemExit:
        # Resolution failed (no profile), let the subprocess inherit
        # whatever ambient env says; it handles missing-profile itself.
        pass
    subprocess.run([sys.executable, str(RENDER)], capture_output=True, env=env)


def fail(msg, **extra):
    # Route through emit_error so JSON mode emits structured errors.
    # Falls back to the historical "error: ..." line in text mode. Extra
    # kwargs (e.g. next_action=...) are attached to the JSON error object;
    # they're ignored in text mode so the human-facing line stays clean.
    emit_error(msg, **extra)


def apply_profile_timezone():
    """Run this process in the profile's timezone (#82).

    `local_today()` dates things in `config.timezone`, while clock times
    (`started_at`, `actual_min`, the dashboard's "now", log timestamps)
    came from the system clock. When the two differ (travel, a home-zone
    profile on a remote machine) a task could land on the wrong day and
    elapsed times were off by the offset. Setting TZ once makes every
    naive `datetime.now()` in this process, and in the dashboard
    subprocess that inherits the environment, agree. No-op when the
    profile has no timezone or can't be resolved.
    """
    root = _quiet_profile_root()
    if root is None:
        return
    try:
        cfg = json.loads((root / "config.json").read_text())
    except (OSError, ValueError):
        cfg = {}
    tz_name = cfg.get("timezone")
    if not tz_name:
        try:
            tz_name = json.loads((WPL_ROOT / "user.json").read_text()).get("timezone")
        except (OSError, ValueError, AttributeError):
            tz_name = None
    if not tz_name:
        return
    try:
        ZoneInfo(tz_name)
    except Exception:
        return
    os.environ["TZ"] = tz_name
    if hasattr(time, "tzset"):
        time.tzset()


def now_local(config=None):
    """Current local time (the profile's timezone once apply_profile_timezone ran)."""
    return datetime.now()


def now_hhmm():
    return now_local().strftime("%H:%M")


def current_task(session):
    """Return (index, task_dict) for the current task, or (None, None)."""
    idx = session.get("current_task_index")
    tasks = session.get("tasks", [])
    if idx is None or idx < 0 or idx >= len(tasks):
        return None, None
    return idx, tasks[idx]


def advance_target(session, raw):
    """Resolve the task a done/blocked/defer/reckon acts on.

    An explicit target (`t3` or a uid) wins and leaves the current-task
    pointer alone, so side completions and concurrent agents don't fight
    over it (issue #54). Without one, the current task is used.
    """
    if raw:
        return parse_task_target(raw, session)
    idx, task = current_task(session)
    if task is None:
        fail("No current task. Name the task instead, e.g. `wpl done t3` "
             "(see `wpl status` for IDs).")
    return idx, task


def settle_current(session):
    """Keep `current_task_index` pointing at an in-progress task.

    If the current task has left `in_progress`, fall back to the one other
    in-progress, non-dispatched task when there is exactly one; otherwise
    clear the pointer. Stops the pointer and task status from disagreeing
    after a task finishes (issue #54).
    """
    idx, task = current_task(session)
    if task is not None and task.get("status") == "in_progress":
        return
    live = [i for i, t in enumerate(session.get("tasks", []))
            if t.get("status") == "in_progress" and not t.get("dispatched")]
    session["current_task_index"] = live[0] if len(live) == 1 else None


def parent_refs(tasks):
    """Capture each sub-task's parent as an object reference.

    `parent` is stored as a positional index into `tasks`, so any insert,
    move or removal invalidates it. Call this before mutating the list and
    `reindex_parents` after (issues #53, #55). A `parent` of None, or one
    that doesn't point at a task, is ignored.
    """
    refs = []
    for t in tasks:
        p = t.get("parent")
        if isinstance(p, int) and 0 <= p < len(tasks):
            refs.append((t, tasks[p]))
    return refs


def reindex_parents(tasks, refs):
    """Rewrite `parent` indices from refs captured by `parent_refs`.

    A sub-task whose parent is no longer in `tasks` becomes top-level.
    """
    pos = {id(t): i for i, t in enumerate(tasks)}
    for child, parent in refs:
        if id(child) not in pos:
            continue
        if id(parent) in pos:
            child["parent"] = pos[id(parent)]
        else:
            child.pop("parent", None)


def elapsed_minutes(started_at):
    """Wall-clock minutes from HH:MM to now."""
    if not started_at:
        return 0
    try:
        now = datetime.now()
        parts = started_at.split(":")
        start = now.replace(hour=int(parts[0]), minute=int(parts[1]), second=0, microsecond=0)
        return max(0, int((now - start).total_seconds() / 60))
    except Exception:
        return 0


def measured_minutes(task):
    """Minutes actually measured on a task, or None if it was never started.

    `actual_min` records a measurement. A task closed without ever being
    switched to has no start time, so there is nothing to measure — 0
    would be a fabricated number that skews estimate-accuracy data (#61).
    """
    if not task.get("started_at"):
        return None
    return elapsed_minutes(task.get("started_at"))


def fmt_actual(actual):
    """Render actual_min for humans: '—' when unmeasured (None)."""
    return "\u2014" if actual is None else f"{actual}m"


def tid(index):
    """Display ID from 0-based index."""
    return f"t{index + 1}"


def parse_task_target(raw, session):
    """Parse a task target string. Accepts 't3' (display ID), '2' (0-based index),
    or an 8-char uid. Returns (0-based index, task dict)."""
    tasks = session.get("tasks", [])
    was_tid = False
    if raw.startswith("t") and raw[1:].isdigit():
        target = int(raw[1:]) - 1
        was_tid = True
    elif raw.isdigit():
        target = int(raw)
    else:
        # Try uid lookup
        for i, t in enumerate(tasks):
            if t.get("uid") == raw:
                return i, t
        fail(f"Invalid task target: {raw}. "
             f"Use `wpl status` to see valid IDs and UIDs.")
        return None, None  # unreachable

    if target < 0 or target >= len(tasks):
        # Echo the input in the user's own vocabulary. If they typed `tN`,
        # reply with the valid `tN` range; if they typed a bare integer,
        # reply with the 0-based range they were using.
        if was_tid:
            if tasks:
                valid = f"valid: t1–t{len(tasks)}"
            else:
                valid = "no tasks in this session"
            fail(f"{raw} out of range ({valid}). "
                 f"Use `wpl status` to see valid IDs and UIDs.")
        else:
            if tasks:
                valid = f"0-{len(tasks) - 1}"
            else:
                valid = "no tasks in this session"
            fail(f"Index {target} out of range ({valid}). "
                 f"Use `wpl status` to see valid IDs and UIDs.")
    return target, tasks[target]


def parse_position(raw, num_tasks):
    """Parse a position string for --at/--to. Accepts 't3', '2', 'top', 'end'.
    Returns a 0-based insertion index (may equal num_tasks for end)."""
    if raw == "top":
        return 0
    if raw == "end":
        return num_tasks
    if raw.startswith("t") and raw[1:].isdigit():
        return int(raw[1:]) - 1
    if raw.isdigit():
        return int(raw)
    fail(f"Invalid position: {raw}")
    return 0  # unreachable


def hhmm_diff(start_hhmm, end_hhmm):
    """Minutes between two HH:MM strings."""
    sh, sm = map(int, start_hhmm.split(":"))
    eh, em = map(int, end_hhmm.split(":"))
    return max(0, (eh * 60 + em) - (sh * 60 + sm))


def hhmm_arg(value):
    """argparse type for an HH:MM clock time (00:00-23:59)."""
    try:
        h, m = value.split(":")
        if len(m) != 2 or not (0 <= int(h) <= 23 and 0 <= int(m) <= 59):
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected HH:MM, got {value!r}")
    return f"{int(h):02d}:{m}"


def stored_hhmm(value):
    """HH:MM from a stored time, which may be HH:MM or ISO 8601. None if unset or unreadable."""
    if not value:
        return None
    try:
        if "T" in value:
            return datetime.fromisoformat(value).strftime("%H:%M")
        return hhmm_arg(value)
    except (ValueError, argparse.ArgumentTypeError):
        return None


def hhmm_subtract(hhmm, minutes):
    """Subtract minutes from an HH:MM string, returning HH:MM."""
    h, m = map(int, hhmm.split(":"))
    total = max(0, h * 60 + m - minutes)
    return f"{total // 60:02d}:{total % 60:02d}"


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


def load_backlog():
    """Load backlog.json, creating it if missing."""
    paths = resolve_paths()
    lock_profile()
    try:
        with open(paths.BACKLOG) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"schema_version": 1, "last_reviewed": None, "items": []}
    except json.JSONDecodeError:
        return {"schema_version": 1, "last_reviewed": None, "items": []}


def save_backlog(backlog, undo=True):
    """Atomic write for backlog.json."""
    paths = resolve_paths()
    if undo:
        try:
            with open(paths.BACKLOG) as f:
                old = json.load(f)
            entry = json.dumps({"ts": datetime.now().isoformat(), "type": "backlog", "state": old})
            with open(paths.UNDO_LOG, "a") as f:
                f.write(entry + "\n")
            lines = paths.UNDO_LOG.read_text().splitlines()
            if len(lines) > MAX_UNDO:
                paths.UNDO_LOG.write_text("\n".join(lines[-MAX_UNDO:]) + "\n")
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass
    paths.BACKLOG.parent.mkdir(parents=True, exist_ok=True)
    target = paths.BACKLOG.resolve() if paths.BACKLOG.exists() else paths.BACKLOG
    tmp = str(target) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(backlog, f, indent=2)
        f.write("\n")
    os.rename(tmp, str(target))


def parse_relative_date(raw, today=None):
    """Parse a date string: YYYY-MM-DD, 'tomorrow', weekday name, 'next-week'.
    Returns a date object or None."""
    if today is None:
        today = local_today(load_config())
    raw = raw.strip().lower()
    if raw == "tomorrow":
        return today + timedelta(days=1)
    if raw == "next-week":
        # Next Monday
        days_ahead = 7 - today.weekday()
        return today + timedelta(days=days_ahead)
    weekdays = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
                "friday": 4, "saturday": 5, "sunday": 6}
    if raw in weekdays:
        target_day = weekdays[raw]
        days_ahead = (target_day - today.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7  # next occurrence, not today
        return today + timedelta(days=days_ahead)
    # Try ISO date
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def backlog_count():
    """Return number of items in the backlog (for dashboard)."""
    bl = load_backlog()
    return len(bl.get("items", []))


def remaining_summary(session):
    """Return string like 'Budget: ~3h' — the summed estimate of unfinished
    tasks. Not wall-clock time; that's the EOD field (issue #50)."""
    tasks = session.get("tasks", [])
    remaining = sum(
        t.get("estimate_min", 0) or 0
        for t in tasks
        if t.get("status") in ("pending", "in_progress", "blocked")
    )
    return f"Budget: ~{fmt_duration(remaining)}"


def done_summary(tasks):
    """'Done: X/Y', plus '· N dropped' when any task was closed without doing it.

    Dropped tasks stay out of the done count — they are decisions, not
    completed work (#61) — but are shown so the total still adds up.
    """
    done_count = sum(1 for t in tasks if t.get("status") == "done")
    dropped_count = sum(1 for t in tasks if t.get("status") == "dropped")
    text = f"Done: {done_count}/{len(tasks)}"
    if dropped_count:
        text += f" \u00b7 {dropped_count} dropped"
    return text


def status_line(session, config=None):
    """Build the one-line status string, marked CLOSED after `session close` (#82)."""
    line = _status_line_core(session, config)
    if session.get("checkpoint") == "closed":
        at = session.get("closed_at")
        line += f" | CLOSED{(' ' + at) if at else ''}"
    return line


def _status_line_core(session, config=None):
    """Build the one-line status string."""
    tasks = session.get("tasks", [])
    idx, task = current_task(session)
    eod = session.get("eod_target", "18:00")

    total_count = len(tasks)

    remaining = sum(
        t.get("estimate_min", 0) or 0
        for t in tasks
        if t.get("status") in ("pending", "in_progress", "blocked")
    )

    # Timezone-aware date for display
    today = local_today(config)
    date_str = today.strftime("%a %b %d")
    tz_name = (config or {}).get("timezone", "")
    tz_tag = f" ({tz_name})" if tz_name else ""

    if task:
        est = task.get("estimate_min")
        est_str = f" (~{est}m)" if est else ""
        dispatch_str = " (dispatched)" if task.get("dispatched") else ""
        return (
            f"\u25b6 {tid(idx)} \u2014 {task['title']}{est_str}{dispatch_str}"
            f" | {date_str}{tz_tag}"
            f" | {done_summary(tasks)}"
            f" | Budget: ~{fmt_duration(remaining)}"
            f" | EOD: {eod}"
        )
    # No in_progress task. Distinguish "all done" from "nothing active but
    # pending remain" so the header doesn't lie after a switch->done
    # sequence that didn't auto-advance. "All tasks complete" fires only
    # when every task landed in `done`; anything else (pending, blocked,
    # deferred left over) gets a "No active task" variant with the
    # residual pending count.
    pending_count = sum(1 for t in tasks if t.get("status") == "pending")
    closed_count = sum(1 for t in tasks if t.get("status") in ("done", "dropped"))
    if total_count and closed_count == total_count:
        return (
            f"All tasks complete"
            f" | {date_str}{tz_tag}"
            f" | {done_summary(tasks)}"
            f" | EOD: {eod}"
        )
    if pending_count:
        header = f"No active task — {pending_count} pending"
    elif total_count:
        # Only blocked/deferred tasks left (nothing pending, not all done).
        header = "No active task"
    else:
        header = "No tasks"
    return (
        f"{header}"
        f" | {date_str}{tz_tag}"
        f" | {done_summary(tasks)}"
        f" | Budget: ~{fmt_duration(remaining)}"
        f" | EOD: {eod}"
    )


# ── Output format / shared formatter ─────────────────────────────────

# Set by main() from the top-level --format argument. Commands read it
# to decide between glyph-friendly text output and a structured JSON
# response. Default "text" preserves backward-compatible behaviour.
OUTPUT_FORMAT = "text"


STATUS_GLYPH = {
    "in_progress": "▶",
    "done":        "✓",
    "blocked":     "⚠",
    "deferred":    "↷",
    "dropped":     "✗",
    "pending":     " ",
}


def _task_record(idx, task):
    """Compact dict representation of a task for JSON emission.

    ``defer_reason`` is included only when present so non-deferred tasks
    don't carry a null field (keeps the common case small). This matches
    how the text-mode one-liner only appends the reason when set.
    """
    record = {
        "tid": tid(idx),
        "index": idx,
        "uid": task.get("uid"),
        "title": task.get("title"),
        "status": task.get("status"),
        "estimate_min": task.get("estimate_min"),
        "actual_min": task.get("actual_min"),
        "source": task.get("source"),
        "ref": task.get("ref"),
        "url": task.get("url"),
        "notes": task.get("notes"),
        "started_at": task.get("started_at"),
        "finished_at": task.get("finished_at"),
        "dispatched": bool(task.get("dispatched")),
        "deferral_count": task.get("deferral_count", 0),
        "parent": task.get("parent"),
    }
    defer_reason = task.get("defer_reason")
    if defer_reason:
        record["defer_reason"] = defer_reason
    original_title = task.get("original_title")
    if original_title:
        record["original_title"] = original_title
    drop_reason = task.get("drop_reason")
    if drop_reason:
        record["drop_reason"] = drop_reason
    return record


def session_records(session):
    """Return per-task records list for JSON output."""
    tasks = session.get("tasks", [])
    return [_task_record(i, t) for i, t in enumerate(tasks)]


def format_task_list(session, config=None):
    """Return a list of lines representing the full compact task list.

    Format per Stream A (Q1/Q8): every task on its own line with glyph,
    display ID, UID, title, estimate/actual, and source/ref. Footer line
    matches the existing remaining_summary/status_line shape.

    Shared by every mutating command so the stdout channel carries the
    full post-mutation state. Do not duplicate formatting elsewhere.
    """
    tasks = session.get("tasks", [])
    cur_idx = session.get("current_task_index")
    lines = []

    for i, t in enumerate(tasks):
        status = t.get("status", "pending")
        if i == cur_idx and status == "in_progress":
            glyph = STATUS_GLYPH["in_progress"]
        else:
            glyph = STATUS_GLYPH.get(status, " ")

        uid = (t.get("uid") or "?")[:8]
        title = t.get("title") or "?"

        est = t.get("estimate_min")
        actual = t.get("actual_min")
        if status == "done":
            if actual is not None and est:
                time_str = f"({actual}m/{est}m)"
            elif actual is not None:
                time_str = f"({actual}m)"
            elif est:
                time_str = f"(\u2014/{est}m)"
            else:
                time_str = ""
        elif status == "dropped":
            time_str = f"(dropped: {t.get('drop_reason')})" if t.get("drop_reason") else "(dropped)"
        else:
            time_str = f"(~{est}m)" if est else ""

        ref = t.get("ref")
        source = t.get("source")
        if ref:
            src_str = f" [{ref}]"
        elif source and source != "manual":
            src_str = f" [{source}]"
        else:
            src_str = ""

        dispatch_str = " (dispatched)" if t.get("dispatched") else ""
        parent = t.get("parent")
        parent_str = f" (child of {tid(parent)})" if parent is not None else ""

        line = f"  [{glyph}] {tid(i)}  {uid}  {title}  {time_str}{dispatch_str}{parent_str}{src_str}".rstrip()
        lines.append(line)

    remaining = sum(
        t.get("estimate_min", 0) or 0
        for t in tasks
        if t.get("status") in ("pending", "in_progress", "blocked")
    )
    eod = session.get("eod_target", "18:00")
    footer = (
        f"  {done_summary(tasks)}"
        f" | Budget: ~{fmt_duration(remaining)}"
        f" | EOD: {eod}"
    )
    if not lines:
        lines.append("  (no tasks)")
    lines.append(footer)
    return lines


def print_task_list(session, config=None):
    """Print the full compact task list to stdout."""
    for line in format_task_list(session, config):
        print(line)


def _status_payload(session, config=None):
    """Build the structured status payload used by --format json."""
    tasks = session.get("tasks", [])
    idx, task = current_task(session)
    eod = session.get("eod_target", "18:00")
    today = local_today(config)
    tz_name = (config or {}).get("timezone", "")

    done_count = sum(1 for t in tasks if t.get("status") == "done")
    total_count = len(tasks)
    remaining = sum(
        t.get("estimate_min", 0) or 0
        for t in tasks
        if t.get("status") in ("pending", "in_progress", "blocked")
    )

    def records_by_status(want):
        return [_task_record(i, t) for i, t in enumerate(tasks)
                if t.get("status") == want]

    current = _task_record(idx, task) if task else None

    # Staleness: expose programmatically so JSON consumers can detect a
    # day-old session without hunting through stderr for the warning
    # load_session() already emitted.
    is_stale, offset_days = session_staleness(session, config)

    # Profile resolution breadcrumb for JSON consumers. An LLM
    # inspecting profile B with `wpl --profile other status` then
    # forgetting to re-assert the override on a follow-up mutation
    # can land writes on the cwd-resolved profile; `profile_name` and
    # `resolved_via` let the consumer detect that gap programmatically.
    try:
        profile_name = resolve_paths().PROFILE_NAME
    except SystemExit:
        profile_name = None

    return {
        "date": today.isoformat(),
        "session_date": session.get("date"),
        "is_stale": is_stale,
        "session_date_offset_days": offset_days,
        "timezone": tz_name,
        "eod_target": eod,
        "checkpoint": session.get("checkpoint"),
        "profile_name": profile_name,
        "resolved_via": resolved_via_source(),
        "current_task": current,
        "current_task_index": idx,
        "tasks": session_records(session),
        "pending": records_by_status("pending"),
        "done": records_by_status("done"),
        "blocked": records_by_status("blocked"),
        "deferred": records_by_status("deferred"),
        "dropped": records_by_status("dropped"),
        "in_progress": records_by_status("in_progress"),
        "counts": {
            "done": done_count,
            "dropped": sum(1 for t in tasks if t.get("status") == "dropped"),
            "total": total_count,
            "remaining_min": remaining,
        },
    }


MAX_MUTATION_LOG = 1000


def log_mutation(action, affected):
    """Append one line per mutation to mutations.jsonl (issue #54).

    Records who (pid/ppid, plus $WPL_AGENT if the caller sets one), when,
    the exact argv, and the affected tasks' resulting state, so contention
    between agents can be reconstructed after the fact. Non-fatal.
    """
    try:
        paths = resolve_paths()
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "action": action,
            "argv": sys.argv[1:],
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "agent": os.environ.get("WPL_AGENT"),
            "affected": [
                {"uid": t.get("uid"), "tid": tid(i), "title": t.get("title"),
                 "status": t.get("status")}
                for (i, t) in (affected or [])
            ],
        }
        with open(paths.MUTATION_LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")
        lines = paths.MUTATION_LOG.read_text().splitlines()
        if len(lines) > MAX_MUTATION_LOG:
            paths.MUTATION_LOG.write_text("\n".join(lines[-MAX_MUTATION_LOG:]) + "\n")
    except (OSError, SystemExit):
        pass


def emit_mutation(action, session, affected=None, config=None, human_line=None):
    """Emit a mutation's stdout — text (one-liner + full list) or JSON.

    `action` is the wpl subcommand that ran. `affected` is a list of
    (index, task) tuples whose identity should be echoed in the JSON
    response. `human_line` is the one-line confirmation printed first
    in text mode.
    """
    log_mutation(action, affected)
    _closed_session_notice(session, action)
    if OUTPUT_FORMAT == "json":
        try:
            profile_name = resolve_paths().PROFILE_NAME
        except SystemExit:
            profile_name = None
        payload = {
            "result": "ok",
            "action": action,
            # `profile_name` and `resolved_via` at the top level make
            # every mutation response self-describing — an LLM chaining
            # `wpl --profile other status` with a follow-up mutation
            # can verify the second call landed on the same profile
            # (finding 8).
            "profile_name": profile_name,
            "resolved_via": resolved_via_source(),
            "affected": [
                {"uid": t.get("uid"), "tid": tid(i), "title": t.get("title")}
                for (i, t) in (affected or [])
            ],
            "session": _status_payload(session, config),
        }
        print(json.dumps(payload))
        return
    if human_line:
        print(human_line)
    print_task_list(session, config)


_CLOSED_NOTICE_SHOWN = False


def _closed_session_notice(session, action):
    """One stderr line when a mutation lands on a closed session (#82).

    Post-EOD work is legitimate, so the change goes through. But the
    handoff and any drafts were written at close, so say so once per
    process instead of letting the change land silently.
    """
    global _CLOSED_NOTICE_SHOWN
    if _CLOSED_NOTICE_SHOWN or action.startswith("session"):
        return
    if (session or {}).get("checkpoint") != "closed":
        return
    _CLOSED_NOTICE_SHOWN = True
    at = session.get("closed_at") or "EOD"
    what = "the handoff" if session.get("eod_handoff_written") else "a handoff (none was written)"
    msg = (f"today's session was closed at {at}; this change is not in {what}. "
           f"To log post-close work, run `wpl session reopen --reason \"...\"`, "
           f"update the handoff, then `wpl session close`.")
    if OUTPUT_FORMAT == "json":
        print(json.dumps({"notice": msg, "checkpoint": "closed"}), file=sys.stderr)
    else:
        print(f"notice: {msg}", file=sys.stderr)


def emit_error(msg, **extra):
    """Emit an error — text to stderr or JSON to stderr, then exit 1."""
    if OUTPUT_FORMAT == "json":
        payload = {"error": msg}
        payload.update(extra)
        print(json.dumps(payload), file=sys.stderr)
    else:
        print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def _title_matches(actual, echoed):
    """Case-insensitive, whitespace-tolerant title comparison for --as."""
    def norm(s):
        return " ".join((s or "").lower().split())
    return norm(actual) == norm(echoed)


# ── Commands ─────────────────────────────────────────────────────────


def cmd_done(args):
    session = load_session()
    idx, task = advance_target(session, args.target)
    # `deferred` is accepted too: work deferred in the morning often gets
    # done anyway, and without this path agents reached for `undo` (#82).
    if task["status"] not in ("in_progress", "pending", "blocked", "deferred"):
        fail(f"{tid(idx)} is {task['status']}, can't mark done.")
    if task["status"] == "deferred":
        # Its started_at predates the deferral, so the span isn't the work time.
        task.pop("started_at", None)

    # Echo-check: --as "<title>" must match the target task's title.
    echoed = getattr(args, "as_title", None)
    if echoed is not None and not _title_matches(task.get("title"), echoed):
        emit_error(
            f"--as echoed title does not match target task. "
            f"Expected \"{task.get('title')}\" (uid {task.get('uid')}), "
            f"got \"{echoed}\".",
            expected_title=task.get("title"),
            expected_uid=task.get("uid"),
            echoed=echoed,
            tid=tid(idx),
        )

    if task.get("dispatched"):
        print(f"warning: {tid(idx)} is dispatched to another session.", file=sys.stderr)

    actual = measured_minutes(task)
    task["status"] = "done"
    task["finished_at"] = now_hhmm()
    task["actual_min"] = actual
    task.pop("dispatched", None)

    settle_current(session)

    save_session(session)
    render()

    est = task.get("estimate_min", 0)
    human = f"\u2713 {tid(idx)} done ({fmt_actual(actual)}/{est}m est). [{remaining_summary(session)}]"
    emit_mutation("done", session, affected=[(idx, task)],
                  config=load_config(), human_line=human)


def cmd_blocked(args):
    session = load_session()
    # `blocked` takes free-text reason words, so an explicit target is
    # recognized only as a leading tN or uid token.
    words = list(args.reason or [])
    target = words.pop(0) if words and _looks_like_task_target(words[0]) else None
    idx, task = advance_target(session, target)
    if task["status"] not in ("in_progress", "pending"):
        fail(f"{tid(idx)} is {task['status']}, can't mark blocked.")

    task["status"] = "blocked"
    reason = " ".join(words) if words else None
    if reason:
        existing = task.get("notes") or ""
        sep = " " if existing else ""
        task["notes"] = f"{existing}{sep}Blocked: {reason}".strip()

    settle_current(session)

    save_session(session)
    render()

    line = f"\u2298 {tid(idx)} blocked."
    if reason:
        line += f" ({reason})"
    line += f" [{remaining_summary(session)}]"
    emit_mutation("blocked", session, affected=[(idx, task)],
                  config=load_config(), human_line=line)


def _drop_task(session, idx, reason):
    """Close a task without doing it (#61). Keeps the task and its record.

    `actual_min` is whatever was measured: elapsed time if the task was
    started, None if it never was.
    """
    task = session["tasks"][idx]
    task["actual_min"] = measured_minutes(task)
    task["status"] = "dropped"
    task["drop_reason"] = reason
    task["finished_at"] = now_hhmm()
    task.pop("dispatched", None)
    settle_current(session)
    return task


def cmd_drop(args):
    session = load_session()
    idx, task = advance_target(session, args.target)
    if task["status"] not in ("in_progress", "pending", "blocked"):
        fail(f"{tid(idx)} is {task['status']}, can't drop.")
    reason = (args.reason or "").strip()
    if not reason:
        fail("A reason is required: wpl drop tN --reason \"...\"")

    echoed = getattr(args, "as_title", None)
    if echoed is not None and not _title_matches(task.get("title"), echoed):
        emit_error(
            f"--as echoed title does not match target task. "
            f"Expected \"{task.get('title')}\" (uid {task.get('uid')}), "
            f"got \"{echoed}\".",
            expected_title=task.get("title"),
            expected_uid=task.get("uid"),
            echoed=echoed,
            tid=tid(idx),
        )

    _drop_task(session, idx, reason)
    save_session(session)
    render()

    human = f"\u2717 {tid(idx)} dropped: {reason}. [{remaining_summary(session)}]"
    emit_mutation("drop", session, affected=[(idx, task)],
                  config=load_config(), human_line=human)


def cmd_defer(args):
    session = load_session()
    idx, task = advance_target(session, args.target)
    if task["status"] not in ("in_progress", "pending"):
        fail(f"{tid(idx)} is {task['status']}, can't defer.")

    reason = getattr(args, "reason", None)
    prior_reason = task.get("defer_reason")

    until = getattr(args, "until", None)
    if until:
        # Defer to backlog with target_date
        target_date = parse_relative_date(until)
        if target_date is None:
            fail(f"Can't parse date: {until}. Use YYYY-MM-DD, tomorrow, monday-sunday, or next-week.")
        # Attach reason before moving so it travels into the backlog item.
        if reason:
            task["defer_reason"] = reason
        _move_task_to_backlog(session, idx, target_date=target_date.isoformat())
        return

    # Track deferral count
    count = task.get("deferral_count", 0) + 1
    task["deferral_count"] = count

    # Attach/refresh the reason if one was provided on this invocation.
    if reason:
        task["defer_reason"] = reason

    # Check reckoning threshold
    config = load_config()
    threshold = (config.get("triage", {})
                 .get("deferrals", {})
                 .get("reckoning_threshold", 3))
    if count >= threshold:
        # Save the incremented count (and reason, if given) *before* emitting
        # so the payload is consistent with what just landed on disk. Status
        # is intentionally unchanged: the caller decides via `wpl reckon`.
        save_session(session, undo=False)

        choices = ["b", "d", "x", "t", "k"]
        prompt_short = "Break down / Delegate / Drop / Timebox / Keep"

        if OUTPUT_FORMAT == "json":
            # Structured payload for programmatic callers. Exit 2 still
            # signals "reckoning needed"; the caller now has the full task
            # record (including defer_reason and deferral_count) to surface
            # the decision. Fixes the Stream A / Stream B contract gap.
            payload = {
                "result": "reckoning-required",
                "action": "defer",
                "task": _task_record(idx, task),
                "threshold": threshold,
                "choices": choices,
                "prompt": prompt_short,
            }
            print(json.dumps(payload))
        else:
            print(f"\u26a0 {tid(idx)} \"{task['title']}\" has been deferred {count} times.")
            # Surface prior context so the reckoning decision has the "why" in hand.
            if reason:
                print(f"  Reason (this defer): {reason}")
            elif prior_reason:
                print(f"  Last reason: {prior_reason}")
            print(f"  What's actually going on?")
            print(f"  [b] Break it down into smaller tasks")
            print(f"  [d] Delegate \u2014 reassign or ask for help")
            print(f"  [x] Drop it \u2014 it's not going to happen")
            print(f"  [t] Timebox \u2014 schedule a dedicated block (sends to backlog with target date)")
            print(f"  [k] Keep deferring \u2014 I'll get to it")
        sys.exit(2)  # Signal to calling skill that reckoning is needed

    task["status"] = "deferred"
    settle_current(session)

    save_session(session)
    render()

    reason_tag = f" \u2014 {task['defer_reason']}" if task.get("defer_reason") else ""
    human = f"\u21b7 {tid(idx)} deferred ({count}x){reason_tag}. [{remaining_summary(session)}]"
    emit_mutation("defer", session, affected=[(idx, task)],
                  config=load_config(), human_line=human)


def _read_text_source(source, flag):
    """Read a text value from a file path, or stdin for "-" (issue #66).

    Long notes passed as shell arguments are fragile: quotes, backticks and
    `$` can break the command or silently change the text. A file (or a
    heredoc with a quoted delimiter) sidesteps quoting. One trailing
    newline is dropped, the rest is kept verbatim.
    """
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text()
    except OSError as e:
        fail(f"Can't read {flag} {source}: {e}")
    return text[:-1] if text.endswith("\n") else text


def _resolve_notes_files(args):
    """Fold --notes-file / --append-notes-file into --notes / --append-notes."""
    for file_attr, attr, flag in (("notes_file", "notes", "--notes-file"),
                                  ("append_notes_file", "append_notes", "--append-notes-file")):
        source = getattr(args, file_attr, None)
        if source is not None:
            setattr(args, attr, _read_text_source(source, flag))


def cmd_add(args):
    _resolve_notes_files(args)
    session = load_session()
    title = " ".join(args.title)
    if not title:
        fail("Task title is required.")

    est = args.est
    tasks = session.get("tasks", [])
    cur_idx = session.get("current_task_index")

    new_task = {
        "uid": generate_uid(),
        "title": title,
        "estimate_min": est,
        "source": args.source or "manual",
        "status": "pending",
    }

    # Optional metadata
    if args.ref:
        new_task["ref"] = args.ref
    if args.url:
        new_task["url"] = args.url
    if args.notes:
        new_task["notes"] = args.notes

    # Resolve parent task
    parent_idx = None
    if args.parent:
        parent_idx, _parent_task = parse_task_target(args.parent, session)

    # Handle --done: mark as completed immediately
    if args.done:
        finished = args.finished or now_hhmm()
        started = args.started or hhmm_subtract(finished, est)
        new_task["status"] = "done"
        new_task["started_at"] = started
        new_task["finished_at"] = finished
        new_task["actual_min"] = hhmm_diff(started, finished)

    # Determine insertion position
    if args.at is not None:
        insert_pos = parse_position(args.at, len(tasks))
        insert_pos = max(0, min(insert_pos, len(tasks)))
    elif parent_idx is not None:
        # Insert after parent's last existing child
        insert_pos = parent_idx + 1
        for i in range(parent_idx + 1, len(tasks)):
            if tasks[i].get("parent") == parent_idx:
                insert_pos = i + 1
    elif cur_idx is not None and 0 <= cur_idx < len(tasks):
        insert_pos = cur_idx + 1
    else:
        insert_pos = len(tasks)

    refs = parent_refs(tasks)
    tasks.insert(insert_pos, new_task)
    reindex_parents(tasks, refs)

    # Set parent field (using post-insertion index)
    if parent_idx is not None:
        post_parent_idx = parent_idx if parent_idx < insert_pos else parent_idx + 1
        new_task["parent"] = post_parent_idx

    # Adjust current_task_index if we inserted at or before it
    if cur_idx is not None and insert_pos <= cur_idx:
        session["current_task_index"] = cur_idx + 1

    save_session(session)
    render()

    status_tag = " (done)" if args.done else ""
    parent_tag = f" (child of {tid(new_task['parent'])})" if "parent" in new_task else ""
    human = f"+ {tid(insert_pos)} added: \"{title}\" (~{est}m){status_tag}{parent_tag}. [{remaining_summary(session)}]"
    emit_mutation("add", session, affected=[(insert_pos, new_task)],
                  config=load_config(), human_line=human)


def cmd_switch(args):
    session = load_session()
    target_str = args.target
    target, task = parse_task_target(target_str, session)

    prev_idx = session.get("current_task_index")

    # Auto-pause previous task (unless --no-pause)
    paused_tid = None
    if not args.no_pause and prev_idx is not None and prev_idx != target:
        prev_task = session["tasks"][prev_idx]
        if prev_task.get("status") == "in_progress":
            prev_task["status"] = "pending"
            paused_tid = tid(prev_idx)

    moved_breaks = ""
    if task["status"] == "pending":
        task["status"] = "in_progress"
        task["started_at"] = now_hhmm()
        moved_breaks = _breaks_on_start(session, task)

    # Reclaim: switching to a dispatched task clears the flag. --no-pause
    # only governs the previously current task (issue #47).
    task.pop("dispatched", None)

    session["current_task_index"] = target

    save_session(session)
    render()

    line = f"\u25b6 {tid(target)} \u2014 {task['title']}"
    if task.get("estimate_min"):
        line += f" (~{task['estimate_min']}m)"
    if task.get("dispatched"):
        line += " (dispatched)"
    line += moved_breaks
    if paused_tid:
        line += f". {paused_tid} paused."
    elif prev_idx is not None and prev_idx != target:
        prev_task = session["tasks"][prev_idx]
        if prev_task.get("status") == "in_progress":
            line += f". {tid(prev_idx)} still in_progress (--no-pause)."
    emit_mutation("switch", session, affected=[(target, task)],
                  config=load_config(), human_line=line)


def cmd_move(args):
    session = load_session()
    source, task = parse_task_target(args.source, session)
    tasks = session.get("tasks", [])
    cur_idx = session.get("current_task_index")

    dest = parse_position(args.to, len(tasks))
    dest = max(0, min(dest, len(tasks)))

    if source == dest:
        human = f"{tid(source)} is already at that position."
        emit_mutation("move", session, affected=[(source, tasks[source])],
                      config=load_config(), human_line=human)
        return

    # Pop from source, then insert at dest (the desired final position).
    # No dest adjustment needed — parse_position returns the target index
    # the user wants the task to land at.
    breaks.task_leaving(session.get("breaks", []), tasks, task.get("uid"))
    refs = parent_refs(tasks)
    moved = tasks.pop(source)
    dest = min(dest, len(tasks))
    tasks.insert(dest, moved)
    reindex_parents(tasks, refs)

    # Adjust current_task_index
    if cur_idx is not None:
        if cur_idx == source:
            # Moved the current task
            session["current_task_index"] = dest
        else:
            new_idx = cur_idx
            # Removal shift
            if source < cur_idx:
                new_idx -= 1
            # Insertion shift
            if dest <= new_idx:
                new_idx += 1
            session["current_task_index"] = new_idx

    save_session(session)
    render()

    human = f"\u2194 {tid(dest)} \u2014 {moved['title']} (moved from {tid(source)})"
    emit_mutation("move", session, affected=[(dest, moved)],
                  config=load_config(), human_line=human)


def cmd_remove(args):
    """Remove a task entirely from the session."""
    session = load_session()
    target, task = parse_task_target(args.target, session)
    tasks = session.get("tasks", [])
    cur_idx = session.get("current_task_index")

    # Echo-check: --as "<title>" must match the target task's title.
    echoed = getattr(args, "as_title", None)
    if echoed is not None and not _title_matches(task.get("title"), echoed):
        emit_error(
            f"--as echoed title does not match target task. "
            f"Expected \"{task.get('title')}\" (uid {task.get('uid')}), "
            f"got \"{echoed}\".",
            expected_title=task.get("title"),
            expected_uid=task.get("uid"),
            echoed=echoed,
            tid=tid(target),
        )

    title = task["title"]
    removed_snapshot = dict(task)
    breaks.task_leaving(session.get("breaks", []), tasks, task.get("uid"))
    refs = parent_refs(tasks)
    tasks.pop(target)
    reindex_parents(tasks, refs)

    # Adjust current_task_index
    if cur_idx is not None:
        if cur_idx == target:
            # Removed the current task — don't auto-advance to a pending one
            session["current_task_index"] = None
        elif cur_idx > target:
            session["current_task_index"] = cur_idx - 1
    settle_current(session)

    save_session(session)
    render()

    line = f"\u2716 {tid(target)} removed: \"{title}\". [{remaining_summary(session)}]"
    emit_mutation("remove", session, affected=[(target, removed_snapshot)],
                  config=load_config(), human_line=line)


def cmd_rename(args):
    """Rename a task. Preserves the very first title in `original_title`
    so the planning framing survives even when the as-shipped title diverges.
    Repeat renames update `title` only; `original_title` is set once.
    """
    session = load_session()
    target, task = parse_task_target(args.target, session)

    new_title = " ".join(args.title).strip()
    if not new_title:
        fail("New title is required.")

    old_title = task.get("title", "")
    if _title_matches(old_title, new_title):
        fail(f"{tid(target)} title is already \"{old_title}\".")

    echoed = getattr(args, "as_title", None)
    if echoed is not None and not _title_matches(old_title, echoed):
        emit_error(
            f"--as echoed title does not match target task. "
            f"Expected \"{old_title}\" (uid {task.get('uid')}), got \"{echoed}\".",
            expected_title=old_title,
            expected_uid=task.get("uid"),
            echoed=echoed,
            tid=tid(target),
        )

    if "original_title" not in task:
        task["original_title"] = old_title
    task["title"] = new_title

    save_session(session)
    render()

    line = (f"\u270e {tid(target)} renamed: \"{old_title}\" \u2192 \"{new_title}\". "
            f"[{remaining_summary(session)}]")
    emit_mutation("rename", session, affected=[(target, task)],
                  config=load_config(), human_line=line)


def cmd_edit(args):
    """Edit a task's notes, url, ref, estimate or times after `add` (#60, #67).

    Works on any status: adding the link where a finished task was resolved
    is the common case. Titles go through `rename`, which keeps
    `original_title`.
    """
    _resolve_notes_files(args)
    session = load_session()
    target, task = parse_task_target(args.target, session)

    echoed = getattr(args, "as_title", None)
    if echoed is not None and not _title_matches(task.get("title"), echoed):
        emit_error(
            f"--as echoed title does not match target task. "
            f"Expected \"{task.get('title')}\" (uid {task.get('uid')}), got \"{echoed}\".",
            expected_title=task.get("title"),
            expected_uid=task.get("uid"),
            echoed=echoed,
            tid=tid(target),
        )

    changed = []
    if args.notes is not None:
        task["notes"] = args.notes
        changed.append("notes")
    elif args.append_notes is not None:
        existing = task.get("notes") or ""
        task["notes"] = f"{existing} | {args.append_notes}" if existing else args.append_notes
        changed.append("notes")
    if args.url is not None:
        task["url"] = args.url
        changed.append("url")
    if args.ref is not None:
        task["ref"] = args.ref
        changed.append("ref")
    if args.est is not None:
        task["estimate_min"] = args.est
        changed.append("est")
    changed += _edit_times(task, target, args)
    if not changed:
        fail("Nothing to edit. Use --notes, --append-notes, --notes-file, --append-notes-file, "
             "--url, --ref, --est, --started, --finished or --actual.")

    save_session(session)
    render()

    line = f"\u270e {tid(target)} edited: {', '.join(changed)}. [{remaining_summary(session)}]"
    emit_mutation("edit", session, affected=[(target, task)],
                  config=load_config(), human_line=line)


def _edit_times(task, target, args):
    """Apply --started/--finished/--actual to a task (#67). Returns the changed field names.

    `actual_min` is recomputed from the start/finish pair whenever either
    changes; `--actual` overrides it (time spent can be less than the span,
    e.g. a task left open across a break). Fails before mutating anything.
    """
    started, finished, actual = args.started, args.finished, args.actual
    if started is None and finished is None and actual is None:
        return []
    status = task.get("status")
    closed = status in ("done", "dropped")
    if status == "pending":
        fail(f"{tid(target)} is pending; it has no times to edit. "
             f"Start it with `switch`, or close it first.")
    if (finished is not None or actual is not None) and not closed:
        fail(f"{tid(target)} is {status}; --finished and --actual apply to done or dropped tasks. "
             f"Only --started can be set before a task is closed.")
    if actual is not None and actual < 0:
        fail("--actual must be 0 or more minutes.")

    new_start = started or stored_hhmm(task.get("started_at"))
    new_finish = finished or stored_hhmm(task.get("finished_at"))
    if new_start and new_finish and hhmm_diff(new_start, new_finish) == 0 and new_start != new_finish:
        fail(f"Finish time {new_finish} is before start time {new_start}.")

    changed = []
    if started is not None:
        task["started_at"] = started
        changed.append("started")
    if finished is not None:
        task["finished_at"] = finished
        changed.append("finished")
    if actual is not None:
        task["actual_min"] = actual
        changed.append("actual")
    elif closed and (started is not None or finished is not None) and new_start and new_finish:
        task["actual_min"] = hhmm_diff(new_start, new_finish)
        changed.append("actual")
    return changed


def cmd_dispatch(args):
    """Mark a task as dispatched (being worked on in another session)."""
    session = load_session()
    target, task = parse_task_target(args.target, session)

    moved_breaks = ""
    if task["status"] == "pending":
        task["status"] = "in_progress"
        task["started_at"] = now_hhmm()
        moved_breaks = _breaks_on_start(session, task)
    elif task["status"] != "in_progress":
        fail(f"{tid(target)} is {task['status']}, can't dispatch.")

    task["dispatched"] = True

    save_session(session)
    render()

    human = f"\u21c4 {tid(target)} dispatched \u2014 {task['title']}{moved_breaks}"
    emit_mutation("dispatch", session, affected=[(target, task)],
                  config=load_config(), human_line=human)


def backlog_surface_date(item):
    """The date a backlog item comes back on its own, or None (issue #70).

    `target_date` if set; otherwise `not_before`, so an item filed with only
    "not before X" surfaces on X instead of never. `deadline` surfaces
    separately (2-day lead) and isn't a surfacing date here.
    """
    return item.get("target_date") or item.get("not_before") or None


def _move_task_to_backlog(session, idx, target_date=None, not_before=None, deadline=None, tags=None):
    """Move a session task to the backlog. Handles session state cleanup."""
    tasks = session.get("tasks", [])
    task = tasks[idx]
    title = task["title"]

    backlog = load_backlog()
    item = {
        "uid": task.get("uid") or generate_uid(),
        "title": title,
        "estimate_min": task.get("estimate_min", 30),
        "source": task.get("source", "manual"),
        "status": "backlog",
        "ref": task.get("ref"),
        "url": task.get("url"),
        "notes": task.get("notes"),
        "created_at": local_today(load_config()).isoformat(),
        "target_date": target_date,
        "not_before": not_before,
        "deadline": deadline,
        "tags": tags or [],
    }
    # Preserve defer_reason if it was recorded on the task (so carryover keeps context).
    if task.get("defer_reason"):
        item["defer_reason"] = task["defer_reason"]
    # Preserve deferral_count so history-scoped reckoning can reason about it later.
    if task.get("deferral_count"):
        item["deferral_count"] = task["deferral_count"]
    backlog["items"].append(item)

    # Remove from session
    cur_idx = session.get("current_task_index")
    refs = parent_refs(tasks)
    breaks.task_leaving(session.get("breaks", []), tasks, tasks[idx].get("uid"))
    tasks.pop(idx)
    reindex_parents(tasks, refs)
    if cur_idx is not None:
        if cur_idx == idx:
            session["current_task_index"] = None
        elif cur_idx > idx:
            session["current_task_index"] = cur_idx - 1
    settle_current(session)

    # Save both (session undo captures session state, backlog saves separately)
    save_session(session)
    save_backlog(backlog)
    render()

    date_tag = f" (target: {target_date})" if target_date else ""
    deadline_tag = f" (deadline: {deadline})" if deadline else ""
    human = f"\u21b3 {tid(idx)} \u2192 backlog: \"{title}\"{date_tag}{deadline_tag}. [{remaining_summary(session)}]"
    emit_mutation("backlog:from-session", session, affected=[(idx, task)],
                  config=load_config(), human_line=human)


def cmd_backlog(args):
    """Manage the backlog: add, move from session, list, promote, drop, edit."""
    # Route based on flags
    if args.list_items:
        _backlog_list(args)
        return
    if args.promote:
        _backlog_promote(args)
        return
    if args.drop:
        _backlog_drop(args)
        return
    if args.edit:
        _backlog_edit(args)
        return
    if args.from_task or args.from_current:
        _backlog_from_session(args)
        return
    # Foot-gun check: `wpl backlog list` (and common aliases) is a
    # natural reach for anyone fluent in git/kubectl/linear-cli shape.
    # The existing routing would silently add a task titled "list"
    # instead. Redirect only when the *entire* title is the conflicting
    # word — a multi-word title that starts with "list" (e.g.
    # "list of onboarding tasks") still passes through. See issue #18,
    # finding 7.
    _SUBCOMMAND_ALIASES = {"list", "ls", "show"}
    title_parts = getattr(args, "title", None) or []
    if len(title_parts) == 1 and title_parts[0] in _SUBCOMMAND_ALIASES:
        emit_error(
            f"'wpl backlog {title_parts[0]}' is not a subcommand; "
            f"did you mean 'wpl backlog --list'?",
            suggestion="wpl backlog --list",
            typed=title_parts[0],
        )
    # Default: add new item
    _backlog_add(args)


def _backlog_add(args):
    est = args.est if args.est is not None else 30  # #69: the default applies only when adding
    title = " ".join(args.title) if args.title else None
    if not title:
        fail("Title is required. Usage: backlog \"task title\" [--est N] [--target DATE]")

    target_date = None
    if args.target:
        d = parse_relative_date(args.target)
        if d is None:
            fail(f"Can't parse target date: {args.target}")
        target_date = d.isoformat()

    not_before = None
    if args.not_before:
        d = parse_relative_date(args.not_before)
        if d is None:
            fail(f"Can't parse not-before date: {args.not_before}")
        not_before = d.isoformat()

    bl_deadline = None
    if args.deadline:
        d = parse_relative_date(args.deadline)
        if d is None:
            fail(f"Can't parse deadline: {args.deadline}")
        bl_deadline = d.isoformat()

    tags = args.tag or []

    backlog = load_backlog()
    item = {
        "uid": generate_uid(),
        "title": title,
        "estimate_min": est,
        "source": "manual",
        "status": "backlog",
        "ref": args.ref,
        "url": args.url,
        "notes": args.notes,
        "created_at": local_today(load_config()).isoformat(),
        "target_date": target_date,
        "not_before": not_before,
        "deadline": bl_deadline,
        "tags": tags,
    }
    backlog["items"].append(item)
    save_backlog(backlog)

    date_info = []
    if target_date:
        date_info.append(f"target: {target_date}")
    if not_before:
        date_info.append(f"not before: {not_before}" + ("" if target_date else ", surfaces then"))
    if bl_deadline:
        date_info.append(f"deadline: {bl_deadline}")
    date_str = f" ({', '.join(date_info)})" if date_info else ""
    human = f"+ backlog: \"{title}\" (~{est}m){date_str}. [backlog: {len(backlog['items'])} items]"
    # backlog --add does not mutate session; re-load session so the full task list
    # reflects the unchanged plan (LLM feedback loop per Stream A).
    try:
        _session = load_session()
        emit_mutation("backlog:add", _session, affected=[], config=load_config(), human_line=human)
    except SystemExit:
        # No session yet — fall back to just the human line.
        if OUTPUT_FORMAT == "json":
            print(json.dumps({"result": "ok", "action": "backlog:add",
                              "backlog_count": len(backlog['items'])}))
        else:
            print(human)


def _backlog_from_session(args):
    session = load_session()
    if args.from_current:
        idx, task = current_task(session)
        if task is None:
            fail("No current task.")
    else:
        idx, task = parse_task_target(args.from_task, session)

    target_date = None
    if args.target:
        d = parse_relative_date(args.target)
        if d is None:
            fail(f"Can't parse target date: {args.target}")
        target_date = d.isoformat()

    bl_deadline = None
    if args.deadline:
        d = parse_relative_date(args.deadline)
        if d is None:
            fail(f"Can't parse deadline: {args.deadline}")
        bl_deadline = d.isoformat()

    tags = args.tag or []
    _move_task_to_backlog(session, idx, target_date=target_date, deadline=bl_deadline, tags=tags)


def _backlog_list(args):
    backlog = load_backlog()
    items = backlog.get("items", [])
    tag_filter = args.tag[0] if args.tag else None
    if tag_filter:
        items = [i for i in items if tag_filter in (i.get("tags") or [])]

    if not items:
        print("Backlog is empty." if not tag_filter else f"No backlog items with tag '{tag_filter}'.")
        return

    today = local_today(load_config())

    print(f"Backlog: {len(items)} items")
    print()
    for item in items:
        uid = item.get("uid", "?")[:8]
        title = item.get("title", "?")
        est = item.get("estimate_min")
        est_str = f"~{est}m" if est else ""

        # Date info
        parts = []
        target = item.get("target_date")
        not_before = item.get("not_before")
        deadline = item.get("deadline")
        created = item.get("created_at")
        if target:
            parts.append(f"target: {target}")
        if not_before:
            parts.append(f"not before: {not_before}" + ("" if target else ", surfaces then"))
        if deadline:
            try:
                dl = datetime.strptime(deadline, "%Y-%m-%d").date()
                days = (dl - today).days
                if days < 0:
                    parts.append(f"deadline: {deadline} (OVERDUE)")
                elif days <= 2:
                    parts.append(f"deadline: {deadline} (due soon!)")
                elif days <= 6:
                    parts.append(f"deadline: {deadline} (due soon)")
                else:
                    parts.append(f"deadline: {deadline}")
            except ValueError:
                parts.append(f"deadline: {deadline}")
        # Staleness is for undated items only: one waiting for its date is
        # waiting on purpose (#70).
        if created and not backlog_surface_date(item) and not deadline:
            try:
                cd = datetime.strptime(created, "%Y-%m-%d").date()
                age = (today - cd).days
                if age >= 30:
                    parts.append(f"stale \u2014 {age}d, consider dropping")
                elif age >= 14:
                    parts.append(f"stale \u2014 {age}d")
            except ValueError:
                pass

        tags = item.get("tags") or []
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        date_str = f"  ({'; '.join(parts)})" if parts else ""
        ref = item.get("ref")
        ref_str = f" [{ref}]" if ref else ""

        print(f"  {uid}  {title}{ref_str}  {est_str}{tag_str}{date_str}")


def _backlog_promote(args):
    backlog = load_backlog()
    items = backlog.get("items", [])
    uid = args.promote
    found = None
    for i, item in enumerate(items):
        if item.get("uid", "").startswith(uid):
            found = i
            break
    if found is None:
        fail(f"No backlog item matching uid '{uid}'.")

    item = items.pop(found)
    save_backlog(backlog)

    # Add to session
    session = load_session()
    new_task = {
        "uid": item.get("uid") or generate_uid(),
        "title": item["title"],
        "estimate_min": item.get("estimate_min", 30),
        "source": item.get("source", "backlog"),
        "status": "pending",
    }
    if item.get("ref"):
        new_task["ref"] = item["ref"]
    if item.get("url"):
        new_task["url"] = item["url"]
    if item.get("notes"):
        new_task["notes"] = item["notes"]
    # Carry defer_reason / deferral_count back into the session task so the "why"
    # travels with the task across the backlog round-trip.
    if item.get("defer_reason"):
        new_task["defer_reason"] = item["defer_reason"]
    if item.get("deferral_count"):
        new_task["deferral_count"] = item["deferral_count"]

    tasks = session.get("tasks", [])
    cur_idx = session.get("current_task_index")
    if cur_idx is not None and 0 <= cur_idx < len(tasks):
        insert_pos = cur_idx + 1
    else:
        insert_pos = len(tasks)
    refs = parent_refs(tasks)
    tasks.insert(insert_pos, new_task)
    reindex_parents(tasks, refs)

    if cur_idx is not None and insert_pos <= cur_idx:
        session["current_task_index"] = cur_idx + 1

    save_session(session)
    render()

    human = f"\u2191 {tid(insert_pos)} promoted from backlog: \"{item['title']}\". [{remaining_summary(session)}]"
    emit_mutation("backlog:promote", session, affected=[(insert_pos, new_task)],
                  config=load_config(), human_line=human)


def _backlog_drop(args):
    backlog = load_backlog()
    items = backlog.get("items", [])
    uid = args.drop
    found = None
    for i, item in enumerate(items):
        if item.get("uid", "").startswith(uid):
            found = i
            break
    if found is None:
        fail(f"No backlog item matching uid '{uid}'.")

    dropped = items.pop(found)
    save_backlog(backlog)
    human = f"\u2716 dropped from backlog: \"{dropped['title']}\". [backlog: {len(items)} items]"
    if OUTPUT_FORMAT == "json":
        try:
            _session = load_session()
            emit_mutation("backlog:drop", _session, affected=[], config=load_config(), human_line=human)
        except SystemExit:
            print(json.dumps({"result": "ok", "action": "backlog:drop",
                              "backlog_count": len(items)}))
    else:
        print(human)
        # Session unchanged, but a follow-up compact list keeps the LLM's model warm.
        try:
            _session = load_session()
            print_task_list(_session, load_config())
        except SystemExit:
            pass


def _backlog_edit(args):
    backlog = load_backlog()
    items = backlog.get("items", [])
    uid = args.edit
    found = None
    for item in items:
        if item.get("uid", "").startswith(uid):
            found = item
            break
    if found is None:
        fail(f"No backlog item matching uid '{uid}'.")

    changed = []
    if args.target:
        d = parse_relative_date(args.target)
        if d is None:
            fail(f"Can't parse target date: {args.target}")
        found["target_date"] = d.isoformat()
        changed.append(f"target: {d.isoformat()}")
    if args.not_before:
        d = parse_relative_date(args.not_before)
        if d is None:
            fail(f"Can't parse not-before date: {args.not_before}")
        found["not_before"] = d.isoformat()
        changed.append(f"not-before: {d.isoformat()}")
    if args.deadline:
        d = parse_relative_date(args.deadline)
        if d is None:
            fail(f"Can't parse deadline: {args.deadline}")
        found["deadline"] = d.isoformat()
        changed.append(f"deadline: {d.isoformat()}")
    if args.tag:
        found["tags"] = args.tag
        changed.append(f"tags: {args.tag}")
    if args.notes:
        found["notes"] = args.notes
        changed.append("notes updated")
    if args.est is not None:
        found["estimate_min"] = args.est
        changed.append(f"est: {args.est}m")

    if not changed:
        fail("Nothing to edit. Use --target, --deadline, --not-before, --tag, --notes, or --est.")

    save_backlog(backlog)
    human = f"\u270e backlog \"{found['title']}\": {', '.join(changed)}"
    if OUTPUT_FORMAT == "json":
        try:
            _session = load_session()
            emit_mutation("backlog:edit", _session, affected=[], config=load_config(), human_line=human)
        except SystemExit:
            print(json.dumps({"result": "ok", "action": "backlog:edit"}))
    else:
        print(human)
        try:
            _session = load_session()
            print_task_list(_session, load_config())
        except SystemExit:
            pass


def cmd_reckon(args):
    """Apply a reckoning decision after deferral threshold (current or named task)."""
    session = load_session()
    idx, task = advance_target(session, args.target)
    if task["status"] not in ("in_progress", "pending", "blocked"):
        fail(f"{tid(idx)} is {task['status']}, can't reckon.")

    # If the user passed a --reason, attach/update it now so it surfaces in the
    # post-reckon output line and travels with the task (whether it stays in
    # session, is dropped, or is moved to the backlog).
    new_reason = getattr(args, "reason", None)
    if new_reason:
        task["defer_reason"] = new_reason
    prior_reason = task.get("defer_reason")

    choice = args.choice.lower()
    if choice in ("k", "keep"):
        # Force defer despite threshold
        task["status"] = "deferred"
        settle_current(session)
        save_session(session)
        render()
        count = task.get("deferral_count", 0)
        reason_tag = f" \u2014 {prior_reason}" if prior_reason else ""
        human = f"\u21b7 {tid(idx)} deferred ({count}x, keeping){reason_tag}. [{remaining_summary(session)}]"
        emit_mutation("reckon:keep", session, affected=[(idx, task)],
                      config=load_config(), human_line=human)

    elif choice in ("x", "drop"):
        # Keep the task as `dropped` instead of deleting it, so the decision
        # stays visible in the session, the handoff and history (#61).
        title = task["title"]
        _drop_task(session, idx, prior_reason or "dropped at reckoning")
        save_session(session)
        render()
        human = f"\u2717 {tid(idx)} dropped: \"{title}\". [{remaining_summary(session)}]"
        emit_mutation("reckon:drop", session, affected=[(idx, task)],
                      config=load_config(), human_line=human)

    elif choice in ("t", "timebox"):
        target = args.date
        if not target:
            fail("Timebox requires a date. Usage: reckon t --date friday")
        target_date = parse_relative_date(target)
        if target_date is None:
            fail(f"Can't parse date: {target}")
        _move_task_to_backlog(session, idx, target_date=target_date.isoformat())

    elif choice in ("b", "break"):
        # Just defer — the skill will handle the decomposition interactively
        task["status"] = "deferred"
        settle_current(session)
        save_session(session)
        render()
        reason_tag = f" \u2014 {prior_reason}" if prior_reason else ""
        human = f"\u21b7 {tid(idx)} deferred for decomposition{reason_tag}. [{remaining_summary(session)}]"
        emit_mutation("reckon:break", session, affected=[(idx, task)],
                      config=load_config(), human_line=human)

    elif choice in ("d", "delegate"):
        task["status"] = "deferred"
        settle_current(session)
        existing = task.get("notes") or ""
        sep = " " if existing else ""
        task["notes"] = f"{existing}{sep}Reckoning: delegate/reassign.".strip()
        save_session(session)
        render()
        reason_tag = f" \u2014 {prior_reason}" if prior_reason else ""
        human = f"\u21b7 {tid(idx)} deferred (delegate/reassign){reason_tag}. [{remaining_summary(session)}]"
        emit_mutation("reckon:delegate", session, affected=[(idx, task)],
                      config=load_config(), human_line=human)

    else:
        fail(f"Unknown reckoning choice: {choice}. Use b/d/x/t/k.")


# ── Session lifecycle (#82) ─────────────────────────────────────────


def _handoff_written_since(date_str, since_iso=None):
    """True when the date's handoff has section content (and, with
    `since_iso`, was modified after that time). Deterministic gate for
    `session close`, replacing the agent's own say-so."""
    path = resolve_paths().HANDOFFS / f"{date_str}.md"
    if not path.exists():
        return False
    body = [l for l in path.read_text().splitlines()
            if l.strip() and not l.lstrip().startswith("#")]
    if not body:
        return False
    if since_iso:
        try:
            since = datetime.fromisoformat(since_iso).timestamp()
        except ValueError:
            return True
        return path.stat().st_mtime >= since
    return True


def cmd_session(args):
    session = load_session()
    config = load_config()
    date_str = session.get("date") or local_today(config).isoformat()
    now = now_local(config)

    if args.session_action == "close":
        if session.get("checkpoint") == "closed":
            fail(f"Session {date_str} is already closed (at {session.get('closed_at', '?')}).")
        reopens = session.get("reopened") or []
        since = reopens[-1].get("at_iso") if reopens else None
        if args.without_handoff:
            if not args.reason:
                fail("--without-handoff needs --reason \"...\" (why there's no handoff today).")
            handoff_written = _handoff_written_since(date_str)
        elif _handoff_written_since(date_str, since):
            handoff_written = True
        else:
            what = "since the session was reopened" if since else f"for {date_str}"
            fail(
                f"No handoff written {what}. Write it first "
                f"(handoff.py write --replace --from-json -), then close. "
                f"To close without one, pass --without-handoff --reason \"...\".",
                next_action="handoff.py write",
            )
        open_tasks = [tid(i) for i, t in enumerate(session.get("tasks", []))
                      if t.get("status") in ("in_progress", "pending")]
        session["checkpoint"] = "closed"
        session["eod_handoff_written"] = handoff_written
        session["closed_at"] = now.strftime("%H:%M")
        if args.reason:
            session["close_reason"] = args.reason
        save_session(session)
        render()
        human = f"\u25a0 session {date_str} closed at {session['closed_at']}" + \
            ("" if handoff_written else " (no handoff: " + args.reason + ")")
        if open_tasks:
            human += f". Still open: {', '.join(open_tasks)} (they carry over tomorrow)"
        emit_mutation("session:close", session, affected=[], config=config, human_line=human + ".")
        return

    if args.session_action == "reopen":
        if session.get("checkpoint") != "closed":
            fail(f"Session {date_str} isn't closed (checkpoint: {session.get('checkpoint')}).")
        if not args.reason:
            fail("reopen needs --reason \"...\" (what the post-close work is).")
        session.setdefault("reopened", []).append({
            "at": now.strftime("%H:%M"), "at_iso": now.isoformat(timespec="seconds"),
            "reason": args.reason,
        })
        session["checkpoint"] = "assembly_complete"
        # The handoff no longer covers the day; if nobody closes again,
        # tomorrow's stale handler must backfill rather than skip.
        session["eod_handoff_written"] = False
        save_session(session)
        render()
        human = (f"\u25b7 session {date_str} reopened at {now.strftime('%H:%M')}: {args.reason}. "
                 f"Log the work, update the handoff, then `wpl session close`.")
        emit_mutation("session:reopen", session, affected=[], config=config, human_line=human)
        return


# ── Profile addenda and authorization scope (#82) ───────────────────

SKILL_NAMES = ("start", "eod", "pickup", "dispatch", "pre-plan", "horizon")  # freeze is tmux plumbing, no profile rules
_ADDENDA_KEY_RE = re.compile(
    r"^[`/]*(?:workplanner:)?(start|eod|pickup|dispatch|pre-plan|horizon)(?![\w-])", re.I)

# One definition, shared with the SessionStart hook's context builder.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from session_context import DEFAULT_AUTHORIZATION  # noqa: E402
import breaks  # noqa: E402  (issue #94)


def _profile_file(config_key):
    """Path of a profile-relative file named in config, or None."""
    rel = (load_config() or {}).get(config_key)
    if not rel:
        return None
    return resolve_paths().PROFILE_ROOT / rel


def addenda_sections(skill):
    """Sections of the profile's runbook addenda that apply to `skill`.

    A `## ` heading that starts with a skill name (`## eod: commit the
    workspace`, `## EOD Step 3b — standup draft`) is keyed to that skill.
    Unkeyed sections keep their original meaning: inbox-runbook
    overrides for `/start`.
    """
    path = _profile_file("runbook_addenda")
    if not path or not path.exists():
        return []
    # Split on `## ` headings outside fenced code blocks. Text before the
    # first heading (or a file with no `## ` headings at all) is unkeyed,
    # so it stays a /start override as it was before sections were keyed.
    chunks, cur, fenced = [], [], False
    for line in path.read_text().splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        if not fenced and line.startswith("## ") and cur:
            chunks.append(cur)
            cur = []
        cur.append(line)
    if cur:
        chunks.append(cur)
    out = []
    for chunk in chunks:
        body = "\n".join(chunk).strip()
        if not body:
            continue
        if chunk[0].startswith("## "):
            heading = chunk[0][3:].strip()
            m = _ADDENDA_KEY_RE.match(heading)
        else:
            heading, m = "(preamble)", None
            if not re.search(r"\S", "\n".join(l for l in chunk if not l.startswith("# "))):
                continue  # only a title line
        key = m.group(1).lower() if m else "start"
        if key == skill:
            out.append({"heading": heading, "keyed": bool(m), "body": body})
    return out


def cmd_addenda(args):
    skill = args.for_skill
    if skill not in SKILL_NAMES:
        fail(f"Unknown skill '{skill}'. Use one of: {', '.join(SKILL_NAMES)}.")
    sections = addenda_sections(skill)
    path = _profile_file("runbook_addenda")
    missing = bool(path) and not path.exists()
    if OUTPUT_FORMAT == "json":
        print(json.dumps({"skill": skill, "configured": bool(path), "missing": missing,
                          "sections": sections}))
        return
    if missing:
        print(f"runbook addenda: \u2717 (not found: {path})")
        return
    if not sections:
        print(f"No profile addenda for {skill}.")
        return
    print(f"Profile addenda for {skill} ({len(sections)} section{'s' if len(sections) != 1 else ''}); "
          f"these override the skill's matching steps:\n")
    print("\n\n".join(s["body"] for s in sections))


def authorization_text():
    """(text, source) — the profile's authorization file, else the default."""
    path = _profile_file("authorization")
    if path and path.exists():
        text = path.read_text().strip()
        if text:
            return text, str(path)
    return DEFAULT_AUTHORIZATION, "default"


def cmd_authorization(args):
    text, source = authorization_text()
    if OUTPUT_FORMAT == "json":
        print(json.dumps({"source": source, "text": text}))
        return
    print(text)


_LINE_TASK_ID = re.compile(r"(?<![\w-])t(\d+)(?![\w-])")


def _opener():
    """Platform URL opener. WPL_OPENER overrides it (tests, other platforms)."""
    override = os.environ.get("WPL_OPENER")
    if override:
        return override.split()
    return ["open"] if sys.platform == "darwin" else ["xdg-open"]


def cmd_open(args):
    """Open a task's url (#87). --line takes a rendered dashboard row, as a
    tmux mouse binding passes it, and is silent when the row has no task or
    the task has no url, so a click on any other row does nothing."""
    session = load_session()
    if args.line is not None:
        m = _LINE_TASK_ID.search(args.line)
        if not m:
            return
        idx = int(m.group(1)) - 1
        tasks = session.get("tasks", [])
        if idx < 0 or idx >= len(tasks) or not tasks[idx].get("url"):
            return
        task = tasks[idx]
    else:
        if args.target is None:
            fail("Give a task (t3 or uid) or --line.")
        _, task = parse_task_target(args.target, session)
        if not task.get("url"):
            fail(f"{args.target} has no url.")
    url = task["url"]
    if args.print:
        print(url)
        return
    subprocess.Popen(_opener() + [url], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def cmd_status(args):
    session = load_session()
    config = load_config()
    if OUTPUT_FORMAT == "json":
        print(json.dumps(_status_payload(session, config)))
    else:
        print(status_line(session, config))
        print_task_list(session, config)


def cmd_undo(args):
    """Restore the previous state from the undo log (session or backlog)."""
    paths = resolve_paths()
    if not paths.UNDO_LOG.exists():
        fail("No undo history.")
    lines = paths.UNDO_LOG.read_text().splitlines()
    lines = [l for l in lines if l.strip()]
    if not lines:
        fail("No undo history.")
    last = json.loads(lines[-1])
    state = last["state"]
    entry_type = last.get("type", "session")

    if entry_type == "backlog":
        save_backlog(state, undo=False)
        target_str = "backlog"
    else:
        save_session(state, undo=False)
        render()
        target_str = "session"

    # Remove the consumed entry
    paths.UNDO_LOG.write_text("\n".join(lines[:-1]) + "\n" if lines[:-1] else "")
    human = f"\u21a9 Undone ({target_str}). Restored state from {last['ts'][:19]}."
    # Re-read current state for full-list feedback (session may or may not have
    # been the thing restored — either way we emit the current session view).
    try:
        _session = load_session()
        emit_mutation("undo", _session, affected=[], config=load_config(), human_line=human)
    except SystemExit:
        if OUTPUT_FORMAT == "json":
            print(json.dumps({"result": "ok", "action": "undo", "target": target_str}))
        else:
            print(human)


def cmd_history(args):
    """Query completed tasks across archived sessions."""
    paths = resolve_paths()
    if not paths.ARCHIVE_DIR.exists():
        fail(f"No archive directory at {paths.ARCHIVE_DIR}")
    days = args.days
    ref_filter = args.ref
    source_filter = args.source
    status_filter = args.status or "done"

    files = sorted(paths.ARCHIVE_DIR.glob("*.json"), reverse=True)
    if days:
        files = files[:days]

    found = 0
    for f in files:
        try:
            session = json.load(open(f))
        except (json.JSONDecodeError, OSError):
            continue
        date = session.get("date", f.stem)
        for task in session.get("tasks", []):
            if task.get("status") != status_filter:
                continue
            if ref_filter and ref_filter.lower() not in (task.get("ref") or "").lower():
                continue
            if source_filter and task.get("source") != source_filter:
                continue
            actual = task.get("actual_min")
            actual_str = fmt_actual(actual)
            ref = task.get("ref") or ""
            ref_str = f"  [{ref}]" if ref else ""
            print(f"  {date}  {task['title']}  ({actual_str}){ref_str}")
            found += 1
    if not found:
        print("No matching tasks found.")


def cmd_profile(args):
    """Profile management: list, create, switch, active, delete,
    associate, disassociate, whoami, validate, migrate."""
    sub = args.profile_action
    profiles_dir = WPL_ROOT / "profiles"

    if sub == "list":
        if not profiles_dir.is_dir():
            print("No profiles. Run /workplanner:start to set up.")
            return
        active_name = None
        active_link = profiles_dir / "active"
        if active_link.is_symlink() and active_link.resolve().is_dir():
            active_name = active_link.resolve().name
        # Which profile matches cwd right now? (Informational marker only.)
        cwd = _normalize_path(os.getcwd())
        matched_dir, matched_ws = _resolve_by_cwd(cwd)
        matched_name = matched_dir.name if matched_dir else None

        for d in _iter_profile_dirs():
            markers = []
            if d.name == matched_name:
                markers.append("cwd-match")
            if d.name == active_name:
                markers.append("active-symlink")
            marker_str = f" ({', '.join(markers)})" if markers else ""
            wss = _profile_workspaces(d)
            print(f"  {d.name}{marker_str}")
            if wss:
                for ws in wss:
                    arrow = " <-- cwd" if (
                        matched_name == d.name and ws == matched_ws
                    ) else ""
                    print(f"      workspace: {ws}{arrow}")
            else:
                print(f"      (no workspaces declared — run "
                      f"'wpl profile associate {d.name} <path>')")
        # Overlap warnings.
        overlaps = _detect_workspace_overlaps()
        if overlaps:
            print("")
            print("WARNING: workspace overlaps (same path claimed by multiple profiles):")
            for path, names in overlaps:
                print(f"  {path}: {', '.join(names)}")

    elif sub == "create":
        name = args.name
        if not (name.isidentifier() or name.replace("-", "").isalnum()):
            fail(f"Invalid profile name '{name}'. Use letters, numbers, and hyphens.")
        if (profiles_dir / name).exists():
            fail(f"Profile '{name}' already exists.")
        workspaces = list(getattr(args, "workspace", []) or [])
        _create_profile(name, workspaces=workspaces)
        if workspaces:
            print(f"Created profile '{name}' with workspaces: "
                  f"{', '.join(_normalize_path(w) for w in workspaces)}")
        else:
            print(f"Created profile '{name}'. No workspaces declared — "
                  f"run 'wpl profile associate {name} <path>' to enable "
                  f"path-based resolution.")

    elif sub == "associate":
        name = args.name
        path = args.path
        target = _find_profile_by_name(name)
        if target is None:
            fail(f"Profile '{name}' does not exist.")
        _add_workspace_to_profile(target, path)
        print(f"Associated '{_normalize_path(path)}' with profile '{name}'.")

    elif sub == "disassociate":
        name = args.name
        path = args.path
        target = _find_profile_by_name(name)
        if target is None:
            fail(f"Profile '{name}' does not exist.")
        before = _profile_workspaces(target)
        _remove_workspace_from_profile(target, path)
        after = _profile_workspaces(target)
        if len(before) == len(after):
            print(f"'{_normalize_path(path)}' was not associated with '{name}'.")
        else:
            print(f"Disassociated '{_normalize_path(path)}' from profile '{name}'.")

    elif sub == "whoami":
        cwd = _normalize_path(os.getcwd())
        print_root = getattr(args, "print_root", False)
        print_name = getattr(args, "print_name", False)
        # --print-root / --print-name short-circuits to a single line,
        # suitable for shell substitution. Exits non-zero (via fail())
        # when resolution fails so callers can guard with `|| exit 0`.
        if print_root or print_name:
            target = resolve_profile_root()  # fails loudly if unresolved
            if print_root:
                print(str(target))
            else:
                print(target.name)
            return
        override = PROFILE_OVERRIDE or os.environ.get("WPL_PROFILE", "").strip() or None
        if override:
            target = _find_profile_by_name(override)
            if target is None:
                fail(f"Profile '{override}' (from override) does not exist.")
            source = ("--profile flag" if PROFILE_OVERRIDE
                      else "$WPL_PROFILE env var")
            print(f"profile: {target.name}")
            print(f"resolved via: {source}")
            print(f"cwd: {cwd}")
            return
        matched, ws = _resolve_by_cwd(cwd)
        if matched is not None:
            print(f"profile: {matched.name}")
            print(f"resolved via: path match")
            print(f"matched workspace: {ws}")
            print(f"cwd: {cwd}")
            return
        # Single-profile fallback?
        all_profiles = list(_iter_profile_dirs())
        if len(all_profiles) == 1 and not _profile_workspaces(all_profiles[0]):
            print(f"profile: {all_profiles[0].name}")
            print(f"resolved via: single-profile fallback (no workspaces declared)")
            print(f"cwd: {cwd}")
            return
        print(f"profile: (unresolved)")
        print(f"cwd: {cwd}")
        if all_profiles:
            print("known profiles:")
            for d in all_profiles:
                wss = _profile_workspaces(d)
                print(f"  - {d.name}: {', '.join(wss) if wss else '(no workspaces)'}")

    elif sub == "validate":
        # Check for same-path overlaps across profiles.
        overlaps = _detect_workspace_overlaps()
        if overlaps:
            print("Workspace overlaps detected:")
            for path, names in overlaps:
                print(f"  {path}: claimed by {', '.join(names)}")
            sys.exit(1)
        # Warn about profiles without workspaces (unless it's the only one).
        all_profiles = list(_iter_profile_dirs())
        missing = [d.name for d in all_profiles if not _profile_workspaces(d)]
        if missing and len(all_profiles) > 1:
            print("Profiles without declared workspaces "
                  "(path-based resolution disabled):")
            for name in missing:
                print(f"  - {name}")
            print("Run 'wpl profile associate <name> <path>' to fix.")
            sys.exit(1)
        print("OK")

    elif sub == "migrate":
        # Walk the user through associating paths for any profile that
        # lacks workspaces. Interactive only — refuse if not a TTY.
        if not (hasattr(sys.stdin, "isatty") and sys.stdin.isatty()):
            fail("`wpl profile migrate` is interactive; run it from a TTY.")
        missing = [d for d in _iter_profile_dirs() if not _profile_workspaces(d)]
        if not missing:
            print("All profiles have workspaces declared. Nothing to migrate.")
            return
        for d in missing:
            print(f"\nProfile '{d.name}' has no workspaces declared.")
            print(f"Enter one or more absolute paths (blank line to skip this profile).")
            while True:
                try:
                    path = input(f"  workspace for {d.name}: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("")
                    return
                if not path:
                    break
                try:
                    _add_workspace_to_profile(d, path)
                    print(f"  associated {_normalize_path(path)}")
                except SystemExit:
                    # fail() already emitted the diagnostic.
                    pass
        print("\nMigration complete. Run 'wpl profile list' to review.")

    elif sub == "switch":
        name = args.name
        target = profiles_dir / name
        if not target.is_dir():
            fail(f"Profile '{name}' does not exist.")
        active_link = profiles_dir / "active"
        if active_link.is_symlink():
            active_link.unlink()
        elif active_link.exists():
            fail(f"'{active_link}' exists but is not a symlink. Remove it manually.")
        active_link.symlink_to(name)
        print(f"Switched to profile '{name}'.")
        print("")
        print("Note: `wpl profile switch` is preserved for backward compatibility.")
        print("Profile resolution now uses workspace paths declared on each profile.")
        print("Run `wpl profile whoami` to see which profile matches your current directory.")

    elif sub == "active":
        active_link = profiles_dir / "active"
        if active_link.is_symlink() and active_link.resolve().is_dir():
            print(active_link.resolve().name)
        else:
            print("No active profile.")

    elif sub == "delete":
        name = args.name
        target = profiles_dir / name
        if not target.is_dir():
            fail(f"Profile '{name}' does not exist.")
        active_link = profiles_dir / "active"
        if active_link.is_symlink() and active_link.resolve().name == name:
            fail(f"Cannot delete active profile '{name}'. Switch to another profile first.")
        all_profiles = [d for d in profiles_dir.iterdir()
                        if d.is_dir() and d.name != "active"]
        if len(all_profiles) <= 1:
            fail("Cannot delete the last remaining profile.")
        import shutil
        shutil.rmtree(target)
        user = load_user_json()
        if user.get("default_profile") == name:
            print(f"Warning: deleted profile '{name}' was your default_profile. "
                  f"Update with: wpl config set default_profile <name> --user --rationale '...'")
        print(f"Deleted profile '{name}'.")

    else:
        fail("Unknown profile action. Use: list, create, switch, active, "
             "delete, associate, disassociate, whoami, validate, migrate")


def cmd_decision(args):
    """Decision log management."""
    sub = args.decision_action
    log = load_decision_log()

    if sub == "add":
        entry = {
            "id": f"d-{generate_uid()}",
            "date": local_today().isoformat(),
            "scope": args.key.split(".")[0] if "." in args.key else "general",
            "key": args.key,
            "default": METHODOLOGY_DEFAULTS.get(args.key),
            "value": args.value,
            "rationale": args.rationale,
            "source": args.source,
            "profile": resolve_paths().PROFILE_ROOT.name if not args.user else None,
        }
        # Try to parse value for proper typing
        try:
            entry["value"] = json.loads(args.value)
        except (json.JSONDecodeError, TypeError):
            pass
        log.append(entry)
        save_decision_log(log)
        print(f"Decision {entry['id']} recorded.")

    elif sub == "list":
        if not log:
            print("No decisions recorded.")
            return
        scope_filter = getattr(args, "scope", None)
        for entry in log:
            if scope_filter and entry.get("scope") != scope_filter:
                continue
            profile = f" [{entry['profile']}]" if entry.get("profile") else ""
            default = f" (default: {entry.get('default')})" if entry.get("default") is not None else ""
            print(f"  {entry['id']}  {entry['key']} = {entry['value']}{default}{profile}")
            print(f"           {entry['rationale']}  ({entry.get('source', '?')}, {entry.get('date', '?')})")

    elif sub == "remove":
        target_id = args.id
        before = len(log)
        log = [e for e in log if e["id"] != target_id]
        if len(log) == before:
            fail(f"Decision '{target_id}' not found.")
        save_decision_log(log)
        print(f"Removed decision {target_id}.")

    elif sub == "explain":
        key = args.key
        matches = [e for e in log if e["key"] == key]
        default = METHODOLOGY_DEFAULTS.get(key)
        # Get current value from config
        config = load_config()
        current = _config_get_nested(config, key)
        print(f"Key: {key}")
        print(f"Current value: {current}")
        print(f"Methodology default: {default}")
        if matches:
            latest = matches[-1]
            print(f"Decision: {latest['id']} ({latest.get('date', '?')})")
            print(f"Rationale: {latest['rationale']}")
            print(f"Source: {latest.get('source', '?')}")
        else:
            if current != default and current is not None:
                print("No decision recorded for this deviation from default.")
            else:
                print("Using methodology default.")

    else:
        fail("Unknown decision action. Use: add, list, remove, explain")


def cmd_config(args):
    """Config management with mandatory decision logging."""
    sub = args.config_action

    if sub == "get":
        if args.user:
            data = load_user_json()
        else:
            data = load_config()
        val = _config_get_nested(data, args.key)
        if val is None:
            print(f"{args.key}: (not set)")
        else:
            print(f"{args.key}: {json.dumps(val) if not isinstance(val, str) else val}")

    elif sub == "set":
        if not args.rationale:
            fail("--rationale is required for config changes.")
        if args.user:
            data = load_user_json()
            _config_set_nested(data, args.key, args.value)
            USER_JSON.parent.mkdir(parents=True, exist_ok=True)
            tmp = str(USER_JSON) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.rename(tmp, str(USER_JSON))
        else:
            paths = resolve_paths()
            try:
                with open(paths.CONFIG) as f:
                    data = json.load(f)
            except (FileNotFoundError, json.JSONDecodeError):
                data = {}
            _config_set_nested(data, args.key, args.value)
            tmp = str(paths.CONFIG) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.rename(tmp, str(paths.CONFIG))
        # Always record decision
        log = load_decision_log()
        entry = {
            "id": f"d-{generate_uid()}",
            "date": local_today().isoformat(),
            "scope": args.key.split(".")[0] if "." in args.key else "general",
            "key": args.key,
            "default": METHODOLOGY_DEFAULTS.get(args.key),
            "value": args.value,
            "rationale": args.rationale,
            "source": getattr(args, "source", "user-requested"),
            "profile": None if args.user else resolve_paths().PROFILE_ROOT.name,
        }
        try:
            entry["value"] = json.loads(args.value)
        except (json.JSONDecodeError, TypeError):
            pass
        log.append(entry)
        save_decision_log(log)
        scope = "user.json" if args.user else f"profile '{resolve_paths().PROFILE_ROOT.name}'"
        print(f"Set {args.key} = {args.value} in {scope}. Decision {entry['id']} recorded.")

    elif sub == "diff":
        config = load_config()
        any_diff = False
        for key, default in sorted(METHODOLOGY_DEFAULTS.items()):
            current = _config_get_nested(config, key)
            if current is not None and current != default:
                any_diff = True
                # Find rationale from decision log
                log = load_decision_log()
                matches = [e for e in log if e["key"] == key]
                rationale = matches[-1]["rationale"] if matches else "(no rationale recorded)"
                print(f"  {key}: {current} (default: {default})")
                print(f"    {rationale}")
        if not any_diff:
            print("All values match methodology defaults.")

    else:
        fail("Unknown config action. Use: get, set, diff")


# ── CLI ──────────────────────────────────────────────────────────────


# ── Breaks (issue #94) ───────────────────────────────────────────────

def _now_min():
    n = now_local()
    return n.hour * 60 + n.minute


def _todays_routine(config=None):
    """The person's routine (user.json) and this profile's (config.json), for today's weekday."""
    config = config if config is not None else load_config()
    weekday = breaks.DAYS[now_local().weekday()]
    return breaks.routine(load_user_json().get("protected_blocks"), config.get("protected_blocks"), weekday)


def _session_breaks(session):
    """The session's breaks, materialising today's routine the first time a session is touched for breaks."""
    if "breaks" not in session:
        session["breaks"] = []
        breaks.materialise(session["breaks"], session.get("tasks", []), _todays_routine(), _now_min())
    return session["breaks"]


def _breaks_on_start(session, task):
    """Starting a task next to a break moves the break to the side its midpoint says (issue #94).
    Returns a sentence for the command's output when a break moved, else ""."""
    if not session.get("breaks") and not _todays_routine():
        return ""
    bs = _session_breaks(session)
    moved = breaks.reposition(bs, session.get("tasks", []), task.get("uid"), _now_min())
    index = {t.get("uid"): i for i, t in enumerate(session.get("tasks", []))}
    out = []
    for bid, _old, new in moved:
        b = next(x for x in bs if x.get("id") == bid)
        side = "after" if new != task.get("uid") else "before"
        out.append(f"{b['label']} ({bid}) moved {side} {tid(index[task.get('uid')])}")
    return (" " + "; ".join(out) + ".") if out else ""


def _duration_arg(value):
    """15m, 1h, 1h30m or a bare number of minutes."""
    import re as _re
    m = _re.fullmatch(r"\s*(?:(\d+)h)?\s*(?:(\d+)m?)?\s*", str(value))
    if not m or not (m.group(1) or m.group(2)):
        raise argparse.ArgumentTypeError(f"expected a duration like 15m or 1h30m, got {value!r}")
    mins = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    if mins <= 0:
        raise argparse.ArgumentTypeError("a break needs a duration above zero")
    return mins


def _break_position(session, args, start, end):
    """Where a break goes: --before/--after a task, --end, or by its time (the placing rule)."""
    tasks = session.get("tasks", [])
    if getattr(args, "end", False):
        return None
    if getattr(args, "before", None):
        uid = parse_task_target(args.before, session)[1].get("uid")
        if uid not in [t.get("uid") for t in breaks.top_level(tasks)]:
            fail("--before needs a top-level task (a sub-task sits under its parent).")
        return uid
    if getattr(args, "after", None):
        uid = parse_task_target(args.after, session)[1].get("uid")
        tops = [t.get("uid") for t in breaks.top_level(tasks)]
        if uid not in tops:
            fail("--after needs a top-level task (a sub-task sits under its parent).")
        i = tops.index(uid)
        return tops[i + 1] if i + 1 < len(tops) else None
    return breaks.place(tasks, start, end, _now_min(), extra=session.get("breaks", []))


def _find_break(session, bid):
    for b in _session_breaks(session):
        if b.get("id") == bid:
            return b
    fail(f"No break {bid}. `wpl break list` shows them.")


def _break_line(b, tasks):
    index = {t.get("uid"): i for i, t in enumerate(tasks)}
    where = f"before {tid(index[b['before']])}" if b.get("before") in index else "at the end"
    taken = " (taken)" if b.get("source") == "taken" else ""
    return f"{b['id']}  {b['start']}\u2013{b['end']}  {b.get('emoji', '')}{' ' if b.get('emoji') else ''}{b['label']}{taken}  [{where}, {b.get('source', 'added')}]"


def cmd_break(args):
    """Breaks in the day's list: list, routine, add, move, remove (issue #94)."""
    session = load_session()
    tasks = session.get("tasks", [])
    action = args.break_action or "list"
    if action == "list":
        bs = session.get("breaks")
        if bs is None:  # not placed yet: show where the routine would go, without writing it
            bs = []
            breaks.materialise(bs, tasks, _todays_routine(), _now_min())
        print("\n".join(_break_line(b, tasks) for b in sorted(bs, key=lambda b: b["start"])) or "No breaks today.")
        return
    if action == "routine":
        had = "breaks" in session
        bs = _session_breaks(session)
        added = [] if not had else breaks.materialise(bs, tasks, _todays_routine(), _now_min())
        if not had:
            added = [b for b in bs if b.get("source") == "routine"]
        save_session(session)
        render()
        human = (f"\u2015 Routine placed: {', '.join(b['label'] for b in added)}." if added
                 else "\u2015 Today's routine is already in the list.")
        emit_mutation("break", session, config=load_config(), human_line=human)
        return
    if action == "add":
        if args.taken and not args.at and args.minutes:
            start = breaks.fmt(_now_min() - args.minutes)  # "I just took my break": it ended now
        else:
            start = args.at or now_hhmm()
        smin = breaks.hhmm(start)
        end = breaks.fmt(smin + (args.minutes if args.minutes else breaks.hhmm(args.until) - smin))
        if breaks.hhmm(end) <= smin:
            fail("A break needs to end after it starts.")
        bs = _session_breaks(session)
        b = {"id": breaks.new_id(bs), "label": args.label, "start": start, "end": end,
             "source": "taken" if args.taken else "added",
             "before": (breaks.first_unfinished(tasks) if args.taken and not (args.before or args.after or args.end)
                        else _break_position(session, args, start, end))}
        if args.emoji:
            b["emoji"] = args.emoji
        bs.append(b)
        save_session(session)
        render()
        emit_mutation("break", session, config=load_config(), human_line="\u2015 " + _break_line(b, tasks))
        return
    if action == "move":
        b = _find_break(session, args.id)
        if args.at:
            length = breaks.hhmm(b["end"]) - breaks.hhmm(b["start"])
            b["start"], b["end"] = args.at, breaks.fmt(breaks.hhmm(args.at) + length)
        if args.before or args.after or args.end:
            b["before"] = _break_position(session, args, b["start"], b["end"])
        if args.taken:
            b["source"] = "taken"
        save_session(session)
        render()
        emit_mutation("break", session, config=load_config(), human_line="\u2015 " + _break_line(b, tasks))
        return
    if action == "remove":
        b = _find_break(session, args.id)
        session["breaks"].remove(b)
        save_session(session)
        render()
        emit_mutation("break", session, config=load_config(), human_line=f"\u2015 Removed {b['id']} {b['label']}.")
        return


def _looks_like_task_target(token):
    """True iff `token` plausibly names a task (tN or 8-char hex uid).

    Used by `blocked`, whose positional words are a free-text reason, to
    recognize a leading explicit target. Deliberately conservative: a
    reason like "on 3 tests" must pass through unchanged — bare integers
    are NOT treated as targets.
    """
    if not token or token.startswith("-"):
        return False
    if token.startswith("t") and len(token) > 1 and token[1:].isdigit():
        return True
    # 8-char hex uid — mirrors generate_uid().
    if len(token) == 8 and all(c in "0123456789abcdef" for c in token):
        return True
    return False


def build_parser():
    parser = argparse.ArgumentParser(
        prog="transition.py",
        description="workplanner task state transitions.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=["text", "json"],
        default="text",
        help="Output format. 'text' (default) is glyph-friendly, LLM- and human-readable. "
             "'json' emits a structured response suitable for programmatic parsing.",
    )
    parser.add_argument(
        "--profile",
        dest="profile_override",
        type=str,
        default=None,
        help="Override profile resolution for this invocation. Bypasses "
             "path-based resolution and the $WPL_PROFILE env var. Use "
             "for scripts running outside a declared workspace or for "
             "deliberate cross-profile inspection.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_done = sub.add_parser("done", help="Mark a task done (default: the current task).")
    p_done.add_argument("target", nargs="?", default=None,
                        help="Task to mark done (t3 or uid). Leaves the current-task pointer alone.")
    p_done.add_argument(
        "--as",
        dest="as_title",
        type=str,
        default=None,
        help="Echo the current task's title. If provided, the CLI refuses the mutation "
             "unless the echoed title matches the target task's title "
             "(case-insensitive, whitespace-tolerant).",
    )

    p_blocked = sub.add_parser("blocked", help="Mark a task blocked (default: the current task).")
    p_blocked.add_argument("reason", nargs="*",
                           help="Optional leading target (t3 or uid), then the blocking reason.")

    p_drop = sub.add_parser(
        "drop",
        help="Close a task without doing it (default: the current task). Kept as 'dropped' with a reason.",
    )
    p_drop.add_argument("target", nargs="?", default=None,
                        help="Task to drop (t3 or uid). Leaves the current-task pointer alone.")
    p_drop.add_argument("--reason", type=str, required=True,
                        help="Why no work is needed (handled elsewhere, optional, covered by someone else).")
    p_drop.add_argument(
        "--as",
        dest="as_title",
        type=str,
        default=None,
        help="Echo the target task's title. If provided, the CLI refuses the mutation "
             "unless the echoed title matches (case-insensitive, whitespace-tolerant).",
    )

    p_defer = sub.add_parser("defer", help="Defer a task (default: the current task).")
    p_defer.add_argument("target", nargs="?", default=None,
                         help="Task to defer (t3 or uid). Leaves the current-task pointer alone.")
    p_defer.add_argument("--until", type=str, default=None, help="Target date (YYYY-MM-DD, tomorrow, monday, next-week). Sends to backlog.")
    p_defer.add_argument("--reason", type=str, default=None, help="Why the task is being deferred. Persists on the task and surfaces in reckoning and handoff.")

    p_add = sub.add_parser("add", help="Add a new task.")
    p_add.add_argument("title", nargs="+", help="Task title.")
    p_add.add_argument("--est", type=int, default=30, help="Estimate in minutes (default: 30).")
    p_add.add_argument("--at", type=str, default=None, help="Position: t1, 0, top, end (default: after current).")
    p_add.add_argument("--done", action="store_true", help="Mark as already completed.")
    p_add.add_argument("--started", type=str, default=None, help="Start time HH:MM (for --done).")
    p_add.add_argument("--finished", type=str, default=None, help="Finish time HH:MM (for --done).")
    p_add.add_argument("--source", type=str, default=None, help="Source (default: manual).")
    p_add.add_argument("--ref", type=str, default=None, help="Issue reference.")
    p_add.add_argument("--url", type=str, default=None, help="Issue URL.")
    add_notes = p_add.add_mutually_exclusive_group()
    add_notes.add_argument("--notes", type=str, default=None, help="Free-text notes.")
    add_notes.add_argument("--notes-file", dest="notes_file", type=str, default=None, metavar="PATH|-",
                           help="Read the notes from a file, or stdin for '-' (no shell quoting).")
    p_add.add_argument("--parent", type=str, default=None, help="Parent task (t3, index, or uid). Creates a sub-task.")

    p_remove = sub.add_parser("remove", help="Remove a task entirely.")
    p_remove.add_argument("target", help="Task ID (t3) or 0-based index (2).")
    p_remove.add_argument(
        "--as",
        dest="as_title",
        type=str,
        default=None,
        help="Echo the target task's title. If provided, the CLI refuses the mutation "
             "unless the echoed title matches the target task's title "
             "(case-insensitive, whitespace-tolerant).",
    )

    p_rename = sub.add_parser(
        "rename",
        help="Rename a task. Preserves the original title on first rename.",
    )
    p_rename.add_argument("target", help="Task ID (t3) or 0-based index (2).")
    p_rename.add_argument("title", nargs="+", help="New task title.")
    p_rename.add_argument(
        "--as",
        dest="as_title",
        type=str,
        default=None,
        help="Echo the target task's CURRENT title. If provided, the CLI refuses "
             "the mutation unless the echoed title matches "
             "(case-insensitive, whitespace-tolerant).",
    )

    p_edit = sub.add_parser(
        "edit",
        help="Edit a task's notes, url, ref, estimate or times (any status). Titles: use rename.",
    )
    p_edit.add_argument("target", help="Task ID (t3) or uid.")
    notes_group = p_edit.add_mutually_exclusive_group()
    notes_group.add_argument("--notes", type=str, default=None, help="Replace the notes.")
    notes_group.add_argument("--append-notes", dest="append_notes", type=str, default=None,
                             help="Append to the notes, separated by ' | '.")
    notes_group.add_argument("--notes-file", dest="notes_file", type=str, default=None, metavar="PATH|-",
                             help="Replace the notes with a file's contents, or stdin for '-'.")
    notes_group.add_argument("--append-notes-file", dest="append_notes_file", type=str, default=None,
                             metavar="PATH|-",
                             help="Append a file's contents (or stdin for '-') to the notes.")
    p_edit.add_argument("--url", type=str, default=None, help="Set the URL.")
    p_edit.add_argument("--ref", type=str, default=None, help="Set the issue reference.")
    p_edit.add_argument("--est", type=int, default=None, help="Set the estimate in minutes.")
    p_edit.add_argument("--started", type=hhmm_arg, default=None,
                        help="Set the start time HH:MM (any started or closed task). "
                             "On a closed task, actual time is recomputed from start to finish.")
    p_edit.add_argument("--finished", type=hhmm_arg, default=None,
                        help="Set the finish time HH:MM (done or dropped tasks). "
                             "Actual time is recomputed from start to finish.")
    p_edit.add_argument("--actual", type=int, default=None,
                        help="Set the actual minutes spent (done or dropped tasks). "
                             "Overrides the start-to-finish span.")
    p_edit.add_argument(
        "--as",
        dest="as_title",
        type=str,
        default=None,
        help="Echo the target task's title. If provided, the CLI refuses the mutation "
             "unless the echoed title matches (case-insensitive, whitespace-tolerant).",
    )

    p_move = sub.add_parser("move", help="Reorder a task.")
    p_move.add_argument("source", help="Task to move (t3 or 0-based index).")
    p_move.add_argument("--to", type=str, required=True, help="Destination: t2, top, end, or index.")

    p_switch = sub.add_parser("switch", help="Switch to a different task.")
    p_switch.add_argument("target", help="Task ID (t3) or 0-based index (2).")
    p_switch.add_argument("--no-pause", action="store_true", help="Keep previous task in_progress (for parallel work).")

    p_dispatch = sub.add_parser("dispatch", help="Mark a task as dispatched to another session.")
    p_dispatch.add_argument("target", help="Task ID (t3) or 0-based index (2).")

    p_break = sub.add_parser("break", help="Breaks in the day's list: list, routine, add, move, remove (#94).")
    break_sub = p_break.add_subparsers(dest="break_action")
    break_sub.add_parser("list", help="Today's breaks, in time order.")
    break_sub.add_parser("routine", help="Place today's routine (user.json and profile protected_blocks).")

    def _where(p):
        g = p.add_mutually_exclusive_group()
        g.add_argument("--before", help="Put it before this task (t3).")
        g.add_argument("--after", help="Put it after this task (t3).")
        g.add_argument("--end", action="store_true", help="Put it at the end of the list.")
        p.add_argument("--taken", action="store_true", help="Record it as taken.")

    p_badd = break_sub.add_parser("add", help="Add a break for today (default: placed by its time).")
    p_badd.add_argument("label")
    p_badd.add_argument("--at", type=hhmm_arg, help="Start time, HH:MM (default: now).")
    dur = p_badd.add_mutually_exclusive_group(required=True)
    dur.add_argument("--for", dest="minutes", type=_duration_arg, help="Duration: 15m, 1h, 1h30m.")
    dur.add_argument("--until", type=hhmm_arg, help="End time, HH:MM.")
    p_badd.add_argument("--emoji")
    _where(p_badd)
    p_bmove = break_sub.add_parser("move", help="Move a break in the list and/or in time.")
    p_bmove.add_argument("id", help="Break id (b1).")
    p_bmove.add_argument("--at", type=hhmm_arg, help="New start time; the duration stays.")
    _where(p_bmove)
    p_brm = break_sub.add_parser("remove", help="Remove a break from today's list.")
    p_brm.add_argument("id", help="Break id (b1).")

    p_backlog = sub.add_parser("backlog", help="Manage the backlog (future/long-term tasks).")
    p_backlog.add_argument("title", nargs="*", help="Task title (for adding new items).")
    p_backlog.add_argument("--est", type=int, default=None, help="Estimate in minutes (default when adding: 30; unchanged when editing).")
    p_backlog.add_argument("--target", type=str, default=None, help="Target date to surface (YYYY-MM-DD or relative).")
    p_backlog.add_argument("--not-before", type=str, default=None, help="Don't surface until this date.")
    p_backlog.add_argument("--deadline", type=str, default=None, help="Hard deadline.")
    p_backlog.add_argument("--ref", type=str, default=None, help="Issue reference.")
    p_backlog.add_argument("--url", type=str, default=None, help="URL.")
    p_backlog.add_argument("--notes", type=str, default=None, help="Notes.")
    p_backlog.add_argument("--tag", type=str, action="append", default=None, help="Tag (repeatable).")
    p_backlog.add_argument("--from", dest="from_task", type=str, default=None, help="Move session task to backlog (t3, index, or uid).")
    p_backlog.add_argument("--from-current", action="store_true", help="Move current task to backlog.")
    p_backlog.add_argument("--list", dest="list_items", action="store_true",
                           help="List backlog items (use this flag rather than "
                                "a `list` subcommand — `wpl backlog list` has no "
                                "subcommand form).")
    p_backlog.add_argument("--promote", type=str, default=None, help="Promote backlog item to today's session (uid).")
    p_backlog.add_argument("--drop", type=str, default=None, help="Remove backlog item (uid).")
    p_backlog.add_argument("--edit", type=str, default=None, help="Edit backlog item fields (uid).")

    p_reckon = sub.add_parser("reckon", help="Apply a reckoning decision after deferral threshold.")
    p_reckon.add_argument("choice", help="Decision: b(reak), d(elegate), x/drop, t(imebox), k(eep).")
    p_reckon.add_argument("target", nargs="?", default=None,
                          help="Task to reckon (t3 or uid). Default: the current task.")
    p_reckon.add_argument("--date", type=str, default=None, help="Target date for timebox (required for 't').")
    p_reckon.add_argument("--reason", type=str, default=None, help="Update the defer_reason alongside the reckoning decision.")

    sub.add_parser("status", help="Print one-line status.")

    p_open = sub.add_parser("open", help="Open a task's url in the browser (#87).")
    p_open.add_argument("target", nargs="?", default=None, help="Task (t3 or uid).")
    p_open.add_argument("--line", default=None,
                        help="A dashboard row; opens the url of the task on it, silently "
                             "doing nothing if there is none. For tmux mouse bindings.")
    p_open.add_argument("--print", action="store_true", help="Print the url instead of opening it.")

    sub.add_parser("undo", help="Undo the last state change.")

    p_session = sub.add_parser("session", help="Close or reopen today's session (#82).")
    session_sub = p_session.add_subparsers(dest="session_action", required=True)
    p_close = session_sub.add_parser(
        "close", help="Close today's session. Refuses unless the day's handoff is written.")
    p_close.add_argument("--without-handoff", action="store_true",
                         help="Close with no handoff (needs --reason).")
    p_close.add_argument("--reason", type=str, default=None, help="Why (required with --without-handoff).")
    p_reopen = session_sub.add_parser(
        "reopen", help="Reopen a closed session to log post-close work.")
    p_reopen.add_argument("--reason", type=str, default=None, help="What the post-close work is (required).")

    p_addenda = sub.add_parser("addenda", help="Print the profile addenda sections for a skill (#82).")
    p_addenda.add_argument("--for", dest="for_skill", required=True,
                           help="Skill: start, eod, pickup, dispatch, pre-plan or horizon.")

    sub.add_parser("authorization",
                   help="Print the profile's authorization scope (what needs its own yes), or the default (#82).")

    p_history = sub.add_parser("history", help="Query tasks from past sessions.")
    p_history.add_argument("--days", type=int, default=7, help="Number of past days (default: 7).")
    p_history.add_argument("--ref", type=str, default=None, help="Filter by ref (case-insensitive substring).")
    p_history.add_argument("--source", type=str, default=None, help="Filter by source (linear, slack, etc.).")
    p_history.add_argument("--status", type=str, default=None, help="Filter by status (default: done).")

    profile_parser = sub.add_parser("profile", help="Profile management")
    profile_sub = profile_parser.add_subparsers(dest="profile_action")
    profile_sub.required = True
    profile_sub.add_parser("list", help="List profiles with workspaces and cwd match")
    p_create = profile_sub.add_parser(
        "create", help="Create a profile, optionally with workspaces")
    p_create.add_argument("name", help="Profile name")
    p_create.add_argument(
        "--workspace", action="append", default=None,
        help="Filesystem path to pre-associate with the new profile "
             "(repeatable). Normalized via realpath.")
    p_assoc = profile_sub.add_parser(
        "associate", help="Add a workspace path to an existing profile")
    p_assoc.add_argument("name", help="Profile name")
    p_assoc.add_argument("path", help="Absolute path to associate")
    p_disassoc = profile_sub.add_parser(
        "disassociate", help="Remove a workspace path from a profile")
    p_disassoc.add_argument("name", help="Profile name")
    p_disassoc.add_argument("path", help="Absolute path to remove")
    p_whoami = profile_sub.add_parser(
        "whoami",
        help="Show which profile the current cwd resolves to, and how.")
    p_whoami.add_argument(
        "--print-root", action="store_true",
        help="Print only the resolved profile root path (absolute). "
             "Useful from shell scripts that need the concrete directory "
             "without parsing the full whoami output.")
    p_whoami.add_argument(
        "--print-name", action="store_true",
        help="Print only the resolved profile name (no directory).")
    profile_sub.add_parser(
        "validate",
        help="Check for workspace overlaps and missing-workspace warnings.")
    profile_sub.add_parser(
        "migrate",
        help="Interactively associate workspace paths with existing profiles.")
    p_switch = profile_sub.add_parser(
        "switch", help="[deprecated] Update the `active` symlink")
    p_switch.add_argument("name", help="Profile name to switch to")
    profile_sub.add_parser("active", help="Show active-symlink profile name")
    p_delete = profile_sub.add_parser("delete", help="Delete a profile")
    p_delete.add_argument("name", help="Profile name to delete")
    profile_parser.set_defaults(func=cmd_profile)

    # Decision log
    decision_parser = sub.add_parser("decision", help="Decision log management")
    decision_sub = decision_parser.add_subparsers(dest="decision_action")
    decision_sub.required = True
    d_add = decision_sub.add_parser("add", help="Record a decision")
    d_add.add_argument("--key", required=True, help="Config key affected")
    d_add.add_argument("--value", required=True, help="Chosen value")
    d_add.add_argument("--rationale", required=True, help="Why this value was chosen")
    d_add.add_argument("--source", default="user-requested",
                        choices=["user-requested", "system-suggested"])
    d_add.add_argument("--user", action="store_true", help="User-level (not profile)")
    d_list = decision_sub.add_parser("list", help="List decisions")
    d_list.add_argument("--scope", help="Filter by scope")
    d_remove = decision_sub.add_parser("remove", help="Remove a decision")
    d_remove.add_argument("id", help="Decision ID to remove")
    d_explain = decision_sub.add_parser("explain", help="Explain why a key has its value")
    d_explain.add_argument("key", help="Config key to explain")
    decision_parser.set_defaults(func=cmd_decision)

    # Config
    config_parser = sub.add_parser("config", help="Config management")
    config_sub = config_parser.add_subparsers(dest="config_action")
    config_sub.required = True
    c_get = config_sub.add_parser("get", help="Get a config value")
    c_get.add_argument("key", help="Config key (dotted path)")
    c_get.add_argument("--user", action="store_true", help="Read from user.json")
    c_set = config_sub.add_parser("set", help="Set a config value (records decision)")
    c_set.add_argument("key", help="Config key (dotted path)")
    c_set.add_argument("value", help="Value to set")
    c_set.add_argument("--rationale", required=True, help="Why this change")
    c_set.add_argument("--source", default="user-requested",
                        choices=["user-requested", "system-suggested"])
    c_set.add_argument("--user", action="store_true", help="Write to user.json")
    config_sub.add_parser("diff", help="Show deviations from methodology defaults")
    config_parser.set_defaults(func=cmd_config)

    return parser


DISPATCH = {
    "done": cmd_done,
    "blocked": cmd_blocked,
    "drop": cmd_drop,
    "edit": cmd_edit,
    "defer": cmd_defer,
    "add": cmd_add,
    "remove": cmd_remove,
    "rename": cmd_rename,
    "move": cmd_move,
    "switch": cmd_switch,
    "dispatch": cmd_dispatch,
    "break": cmd_break,
    "backlog": cmd_backlog,
    "reckon": cmd_reckon,
    "status": cmd_status,
    "open": cmd_open,
    "undo": cmd_undo,
    "session": cmd_session,
    "addenda": cmd_addenda,
    "authorization": cmd_authorization,
    "history": cmd_history,
    "profile": cmd_profile,
    "decision": cmd_decision,
    "config": cmd_config,
}


WRAPPER = WPL_ROOT / "bin" / "wpl"
RENDER_WRAPPER = WPL_ROOT / "bin" / "wpl-render"
LEGACY_WRAPPER = Path("/tmp/wp")
LEGACY_RENDER_WRAPPER = Path("/tmp/wp-render")


def ensure_wrapper():
    """Create ~/.workplanner/bin/wpl (and wpl-render) if missing or stale.

    The wrapper is a one-line shell script that forwards to this script's
    resolved path. It self-heals on every invocation so the path stays
    current even after plugin version updates.

    Also creates /tmp/wp as a symlink for backward compatibility.
    """
    me = str(Path(__file__).resolve())
    render_script = str((Path(__file__).resolve().parent / "render_dashboard.py"))

    # Primary wrapper: ~/.workplanner/bin/wpl
    _write_wrapper(WRAPPER, f"#!/bin/bash\nexec python3 {me} \"$@\"\n")
    _write_wrapper(RENDER_WRAPPER, f"#!/bin/bash\nexec python3 {render_script} \"$@\"\n")

    # Legacy symlinks: /tmp/wp → ~/.workplanner/bin/wpl
    if not WPL_ROOT_OVERRIDDEN:
        _ensure_symlink(LEGACY_WRAPPER, WRAPPER)
        _ensure_symlink(LEGACY_RENDER_WRAPPER, RENDER_WRAPPER)


def _write_wrapper(path, content):
    """Write a wrapper script if missing or stale."""
    try:
        if path.exists() and content.splitlines()[1] in path.read_text():
            return
    except OSError:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(0o755)
    except OSError:
        pass


def _ensure_symlink(link, target):
    """Create or update a symlink, removing stale files."""
    try:
        if link.is_symlink():
            if link.resolve() == target.resolve():
                return
            link.unlink()
        elif link.exists():
            link.unlink()  # replace old wrapper file with symlink
        link.symlink_to(target)
    except OSError:
        pass


def main():
    # ── Backward compatibility migration ──────────────────────────────
    old_root = Path.home() / "work-planning"
    if not WPL_ROOT_OVERRIDDEN and old_root.is_dir() and not WPL_ROOT.is_dir():
        print(f"Found legacy data at {old_root}/")
        print(f"Migrating to {WPL_ROOT}/ ...")
        WPL_ROOT.mkdir(parents=True)
        (WPL_ROOT / "profiles").mkdir()
        profile_dir = WPL_ROOT / "profiles" / "work"
        import shutil
        shutil.copytree(old_root, profile_dir, dirs_exist_ok=True)
        session_dir = profile_dir / "session"
        session_dir.mkdir(exist_ok=True)
        for fname in ["current-session.json", "dashboard-view.txt", "events.json"]:
            src = profile_dir / fname
            if src.exists():
                src.rename(session_dir / fname)
        agendas = profile_dir / "agendas"
        if agendas.exists():
            agendas.rename(session_dir / "agendas")
        (WPL_ROOT / "profiles" / "active").symlink_to("work")
        (WPL_ROOT / "bin").mkdir(exist_ok=True)
        print(f"Migration complete. Old data preserved at {old_root}/")
        print("You can remove it after verifying everything works.")

    ensure_wrapper()

    parser = build_parser()
    args = parser.parse_args()
    # Set module-level output format for this invocation so commands can
    # branch on it (text vs json) without threading it through every call.
    global OUTPUT_FORMAT, PROFILE_OVERRIDE
    OUTPUT_FORMAT = getattr(args, "output_format", "text") or "text"
    # Set module-level profile override (CLI --profile flag). This wins
    # over $WPL_PROFILE env var, which in turn wins over path-based
    # resolution. See resolve_profile_root().
    PROFILE_OVERRIDE = getattr(args, "profile_override", None) or None

    # Profile breadcrumb: when an override is active (CLI flag or env
    # var), prepend a one-line note to stdout so the LLM sees, in its
    # own output, that this invocation landed on a non-cwd profile. JSON
    # mode does the same via `profile_name` / `resolved_via` fields on
    # every response; no extra stdout line there (would break JSON
    # parsing). See issue #18, finding 8.
    if OUTPUT_FORMAT == "text":
        source = resolved_via_source()
        if source in ("cli-flag", "env-var"):
            try:
                profile_name = resolve_paths().PROFILE_NAME
            except SystemExit:
                profile_name = None
            if profile_name:
                print(f"(profile: {profile_name} — {resolved_via_human(source)})")

    if args.command not in ("profile", "decision"):
        apply_profile_timezone()

    handler = DISPATCH.get(args.command)
    if handler:
        handler(args)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
