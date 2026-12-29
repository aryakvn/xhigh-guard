#!/usr/bin/env python3
"""Local Claude Code effort guard. Python 3.9+. Run with --help for commands."""
import argparse
import csv
import json
import math
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone

ROOT = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser().absolute()
HOME = ROOT / "xhigh-guard"
SCRIPT = HOME / "xhigh_guard.py"
CONFIG = HOME / "config.json"
DB = HOME / "usage.sqlite3"
SETTINGS = ROOT / "settings.json"
PREVIOUS = HOME / "status-before.json"
DEFAULT = dict(max_turn_minutes=10, minutes_per_5h=30, tokens_per_5h=None,
               stop_at_account_percent=None, count_max=True, kill_switch=False,
               daily_quota=False, daily_quota_percent=None)
EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolBatch",
          "Stop", "StopFailure", "SubagentStart", "SubagentStop", "SessionEnd")
GATES = ("UserPromptSubmit", "PreToolUse", "PostToolBatch")
PERIOD = 18000
# Limit speculative time charged to a session that may have crashed.
LEASE = 120
TOKENS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
LEVELS = ("low", "medium", "high", "xhigh", "max")
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
 sid TEXT PRIMARY KEY, project TEXT, effort TEXT, observed REAL);
CREATE TABLE IF NOT EXISTS turns(
 id INTEGER PRIMARY KEY, sid TEXT, agent TEXT, prompt TEXT, project TEXT,
 effort TEXT, start REAL, seen REAL, finish REAL, outcome TEXT, reason TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON turns(sid,agent) WHERE finish IS NULL;
CREATE INDEX IF NOT EXISTS recent ON turns(finish);
CREATE INDEX IF NOT EXISTS by_session ON turns(sid,agent,start);
CREATE TABLE IF NOT EXISTS confirmed(
 turn_id INTEGER PRIMARY KEY, level TEXT);
CREATE TABLE IF NOT EXISTS requests(
 key TEXT PRIMARY KEY, turn_id INTEGER, ts REAL, model TEXT,
 input_tokens INTEGER, output_tokens INTEGER, cache_read_input_tokens INTEGER,
 cache_creation_input_tokens INTEGER);
CREATE INDEX IF NOT EXISTS by_turn ON requests(turn_id);
CREATE INDEX IF NOT EXISTS by_time ON requests(ts);
CREATE TABLE IF NOT EXISTS positions(
 path TEXT PRIMARY KEY, inode TEXT, offset INTEGER);
CREATE TABLE IF NOT EXISTS quota(
 ts REAL, sid TEXT, project TEXT, used_percent REAL, reset REAL);
CREATE INDEX IF NOT EXISTS by_reset ON quota(reset,ts);
CREATE INDEX IF NOT EXISTS by_observation ON quota(ts);
CREATE TABLE IF NOT EXISTS quota7d(
 ts REAL, sid TEXT, project TEXT, used_percent REAL, reset REAL);
CREATE INDEX IF NOT EXISTS by_reset7d ON quota7d(reset,ts);
CREATE VIEW IF NOT EXISTS usage AS
 SELECT t.id, t.project, t.sid AS session_id, t.agent AS agent_id, t.prompt AS prompt_id,
 t.effort, datetime(t.start,'unixepoch') AS start_utc, datetime(t.finish,'unixepoch') AS end_utc,
 round(max(0,coalesce(t.finish,t.seen)-t.start),2) AS seconds,
 t.outcome,t.reason, group_concat(DISTINCT r.model) AS models,
 count(r.key) AS requests, coalesce(sum(r.input_tokens),0) AS input_tokens,
 coalesce(sum(r.output_tokens),0) AS output_tokens,
 coalesce(sum(r.cache_read_input_tokens),0) AS cache_read_input_tokens,
 coalesce(sum(r.cache_creation_input_tokens),0) AS cache_creation_input_tokens,
 (SELECT used_percent FROM quota WHERE ts<=t.start AND reset>t.start ORDER BY ts DESC LIMIT 1) AS account_pct_at_start,
 (SELECT used_percent FROM quota WHERE ts<=coalesce(t.finish,t.seen) AND reset>coalesce(t.finish,t.seen)
  ORDER BY ts DESC LIMIT 1) AS account_pct_at_end
 FROM turns t LEFT JOIN requests r ON r.turn_id=t.id GROUP BY t.id;
"""

def read_json(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))

def atomic(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(content)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)

def save_json(path, obj):
    atomic(path, (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode())

def config():
    raw = read_json(CONFIG, {})
    if not isinstance(raw, dict) or set(raw) - DEFAULT.keys():
        raise ValueError(f"Unknown settings in {CONFIG}. Valid keys are {', '.join(DEFAULT)}")
    c = {**DEFAULT, **raw}
    for k, v in c.items():
        if k in ("count_max", "kill_switch", "daily_quota"):
            if type(v) is not bool:
                raise ValueError(f"{k} must be true or false")
        elif v is not None and (type(v) not in (int, float) or not math.isfinite(v)
                                or v < 0 or (k in ("stop_at_account_percent", "daily_quota_percent") and v > 100)):
            raise ValueError(f"Invalid value for {k} in {CONFIG}")
    return c

def connect():
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(DB, timeout=4)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.execute("BEGIN IMMEDIATE")
    return db

def copy_files():
    here = Path(__file__).resolve().parent
    if here == HOME.resolve():
        return
    for name in ("xhigh_guard.py", "dashboard.py"):
        content, target = (here / name).read_bytes(), HOME / name
        if not target.exists() or target.read_bytes() != content:
            atomic(target, content)

def duplicate_hook():
    """True when this is the plugin's hook but `install` also registered hooks in settings."""
    if Path(__file__).resolve() == SCRIPT.resolve():
        return False
    hooks = (read_json(SETTINGS, {}) or {}).get("hooks") or {}
    return any(h.get("args") == [str(SCRIPT), "hook"]
               for groups in hooks.values() for g in groups for h in g.get("hooks", []))

def setup(remove=False, plugin=False):
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    if SETTINGS.is_symlink():
        raise ValueError(f"Please merge settings manually. {SETTINGS} is a symlink.")
    settings = read_json(SETTINGS, {})
    hooks = settings.setdefault("hooks", {})
    for event in EVENTS:
        groups = hooks.get(event, [])
        for group in list(groups):
            group["hooks"] = [h for h in group.get("hooks", []) if h.get("args") != [str(SCRIPT), "hook"]]
            if not group["hooks"]:
                groups.remove(group)
        if not remove and not plugin:  # The plugin registers its own hooks.
            groups.append({"hooks": [dict(type="command", command=sys.executable,
                                          args=[str(SCRIPT), "hook"], timeout=10)]})
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks", None)
    # Forward the original input to an existing status command using its own shell.
    # The original command stays in settings. No commands are read from project files.
    line = settings.get("statusLine")
    prior = read_json(PREVIOUS, {})
    owned = bool(prior and line == prior.get("installed"))
    if remove:
        if owned:
            if prior["original"] is None:
                settings.pop("statusLine", None)
            else:
                settings["statusLine"] = prior["original"]
    else:
        config()
        if not owned:
            if line and (not isinstance(line, dict) or not line.get("command")
                         or line.get("args") or "xhigh_guard.py" in line["command"]):
                raise ValueError("Cannot safely merge statusLine. Check your Claude settings.")
            base = (f'python "{SCRIPT.as_posix()}"' if os.name == "nt"
                    else shlex.join([sys.executable, str(SCRIPT)]))
            command = base + " status"
            if line:
                original = line["command"]
                if os.name != "nt":
                    original = "(\n" + original + "\n)"
                command = base + " forward | " + original
            installed = {"type": "command", **(line or {}), "command": command}
            installed.setdefault("refreshInterval", 15)
            save_json(PREVIOUS, dict(original=line, installed=installed))
            settings["statusLine"] = installed
        if not CONFIG.exists():
            save_json(CONFIG, DEFAULT)
        copy_files()
        connect().close()
    if SETTINGS.exists():
        backup = HOME / f"settings-{time.time_ns()}.bak"
        atomic(backup, SETTINGS.read_bytes())
        print("Settings backup", backup)
    save_json(SETTINGS, settings)
    print("Removed hooks and status line." if remove else "Installed status line." if plugin
          else "Installed hooks and status line.", "Restart Claude Code.")
    print("Config", CONFIG, "\nLog", DB)
    if not remove:
        print("Dashboard", HOME / "dashboard.py")

def active(db, sid, agent):
    return db.execute("SELECT * FROM turns WHERE sid=? AND agent=? AND finish IS NULL",
                      (sid, agent)).fetchone()

def end(db, turn, now, outcome, reason=None):
    db.execute("UPDATE turns SET finish=?,seen=?,outcome=?,reason=? WHERE id=?",
               (now, now, outcome, reason, turn["id"]))

def parse_ts(value, default):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError, OverflowError, TypeError):
        return default

def record(db, row, sid, agent, now):
    if not isinstance(row, dict) or row.get("type") != "assistant":
        return
    msg = row.get("message") or {}
    if not isinstance(msg, dict):
        return
    usage = msg.get("usage")
    key = msg.get("id") or row.get("requestId") or row.get("uuid")
    if not isinstance(key, str) or not isinstance(usage, dict):
        return
    ts = min(now, parse_ts(row.get("timestamp"), now))
    # Late transcript lines belong to the turn that generated them.
    turn = db.execute("""SELECT id FROM turns WHERE sid=? AND agent=? AND start<=?
                       AND outcome!='blocked' ORDER BY start DESC,id DESC LIMIT 1""",
                      (sid, agent, ts + .001)).fetchone()
    if turn is None:
        return
    nums = [max(0, v) if type(v) is int else 0 for v in (usage.get(k) for k in TOKENS)]
    # Multiple streaming records can share a message ID. Keep the final high-water counts.
    db.execute("""INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(key) DO UPDATE SET
          input_tokens=max(input_tokens,excluded.input_tokens),
          output_tokens=max(output_tokens,excluded.output_tokens),
          cache_read_input_tokens=max(cache_read_input_tokens,excluded.cache_read_input_tokens),
          cache_creation_input_tokens=max(cache_creation_input_tokens,excluded.cache_creation_input_tokens)
        """, (str(key), turn["id"], ts, msg.get("model"), *nums))

def scan(db, path, sid, agent, now, baseline=False):
    if not path:
        return
    path = str(Path(path).expanduser())
    if baseline:
        baseline = not db.execute("SELECT 1 FROM turns WHERE sid=? LIMIT 1", (sid,)).fetchone()
    try:
        f = open(path, "rb")
    except (FileNotFoundError, PermissionError, IsADirectoryError):
        return
    with f:
        st = os.fstat(f.fileno())
        inode = str(st.st_ino)
        pos = db.execute("SELECT * FROM positions WHERE path=?", (path,)).fetchone()
        if pos and pos["inode"] == inode and pos["offset"] <= st.st_size:
            f.seek(pos["offset"])
        elif pos is None and baseline:
            f.seek(0, 2)
        while True:
            start = f.tell()
            line = f.readline()
            if not line.endswith(b"\n"):
                f.seek(start)
                break
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            record(db, row, sid, agent, now)
        if not pos or (pos["offset"], pos["inode"]) != (f.tell(), inode):
            db.execute("INSERT OR REPLACE INTO positions VALUES(?,?,?)", (path, inode, f.tell()))

def observe(db, data, sid, project, now):
    for key, table, period in (("five_hour", "quota", PERIOD), ("seven_day", "quota7d", 7 * 86400)):
        window = (data.get("rate_limits") or {}).get(key) or {}
        pct, reset = window.get("used_percentage"), window.get("resets_at")
        if (type(pct) in (int, float) and 0 <= pct <= 100 and
                type(reset) in (int, float) and now < reset <= now + period + 60):
            last = db.execute(f"SELECT max(used_percent) FROM {table} WHERE reset=?", (reset,)).fetchone()[0]
            if last is None or pct > last:
                db.execute(f"INSERT INTO {table} VALUES(?,?,?,?,?)", (now, sid, project, pct, reset))

def budget(db, c, now):
    sample = db.execute("SELECT * FROM quota WHERE reset>? ORDER BY ts DESC LIMIT 1", (now,)).fetchone()
    # Once a known window expires, never roll pre-reset usage into the next window.
    previous = db.execute("SELECT max(reset) FROM quota WHERE reset<=?", (now,)).fetchone()[0]
    since = max((sample["reset"] if sample else now) - PERIOD, previous or 0)
    levels = ("xhigh", "max" if c["count_max"] else "xhigh")
    # Main-agent turns only: subagents run inside them, so adding theirs double-counts wall clock.
    secs = db.execute("""SELECT coalesce(sum(max(0,coalesce(finish,min(?,seen+?))-max(start,?))),0)
                        FROM turns WHERE (finish>? OR finish IS NULL) AND agent='' AND effort IN (?,?)""",
                      (now, LEASE, since, since, *levels)).fetchone()[0]
    tokens = db.execute("""SELECT coalesce(sum(input_tokens+output_tokens+cache_read_input_tokens+
                          cache_creation_input_tokens),0) FROM requests r JOIN turns t ON r.turn_id=t.id
                          WHERE r.ts>=? AND t.effort IN (?,?)""", (since, *levels)).fetchone()[0]
    return dict(seconds=secs, tokens=tokens, percent=sample["used_percent"] if sample else None,
                reset=sample["reset"] if sample else None, since=since, daily=daily(db, c, now))

def daily(db, c, now):
    """7d %-points used since local midnight and today's quota, or None when off or unobserved."""
    if not c["daily_quota"] and c["daily_quota_percent"] is None:
        return None
    cur = db.execute("SELECT used_percent,reset FROM quota7d WHERE reset>? ORDER BY ts DESC LIMIT 1", (now,)).fetchone()
    if not cur:
        return None
    pct, reset = cur[0], cur[1]
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    # Usage at midnight: last reading before it, 0 if the window began today, else the first reading today.
    base = db.execute("SELECT used_percent FROM quota7d WHERE reset=? AND ts<? ORDER BY ts DESC LIMIT 1",
                      (reset, midnight)).fetchone()
    if base:
        base = base[0]
    elif reset - 7 * 86400 >= midnight:
        base = 0
    else:
        base = db.execute("SELECT min(used_percent) FROM quota7d WHERE reset=?", (reset,)).fetchone()[0]
    quota = c["daily_quota_percent"]
    if quota is None:
        # Spread what was left at midnight evenly per 24h until the reset.
        quota = (100 - base) * min(1, 86400 / (reset - midnight))
    return dict(used=pct - base, quota=quota)

def limit_reason(c, b, level, elapsed):
    if level != "xhigh" and not (level == "max" and c["count_max"]):
        return None
    tests = [(elapsed/60, "max_turn_minutes", "single turn", "min"),
             (b["seconds"]/60, "minutes_per_5h", "5h allowance", "min"),
             (b["tokens"], "tokens_per_5h", "5h allowance", "tokens"),
             (b["percent"], "stop_at_account_percent", "account usage", "%")]
    for amount, k, label, unit in tests:
        cap = c[k]
        if amount is not None and cap is not None and amount >= cap:
            return f"{level} stopped at the {label} limit ({cap:g} {unit}). Use /effort high and retry."
    d = b["daily"]
    if d and d["used"] >= d["quota"]:
        return f"{level} stopped at today's quota ({d['quota']:.3g}% of 7d). Use /effort high and retry."
    return None

def model_of(data):
    model = data.get("model")
    model = model.get("id") if isinstance(model, dict) else model
    return model.split("[")[0] if isinstance(model, str) else None

def settings_effort(model):
    s = read_json(SETTINGS, {}) or {}
    per_model = (s.get("modelSettings") or {}).get(model)
    level = (per_model.get("effortLevel") if isinstance(per_model, dict) else None) or s.get("effortLevel")
    return level if level in LEVELS else None

def level_of(data):
    effort = data.get("effort") or {}
    level = effort.get("level") if isinstance(effort, dict) else effort
    return level if level in LEVELS else None

def halt(event, reason):
    reply = {"continue": False, "stopReason": reason}
    if event == "PreToolUse":
        reply["hookSpecificOutput"] = dict(hookEventName=event, permissionDecision="deny",
                                           permissionDecisionReason=reason)
    return reply

def process(db, data, c, now):
    event = data.get("hook_event_name", "status")
    sid = data["session_id"]
    agent = data.get("agent_id") or ""
    prompt = data.get("prompt_id") or ""
    state = db.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
    project = ((data.get("workspace") or {}).get("project_dir") or os.getenv("CLAUDE_PROJECT_DIR")
               or (state and state["project"]) or data.get("cwd") or "?")
    direct = level_of(data)
    if event != "status" and os.getenv("CLAUDE_EFFORT") in LEVELS:
        direct = direct or os.getenv("CLAUDE_EFFORT")
    current = state["effort"] if state else None
    if event == "SessionStart" and data.get("source") == "compact":
        # Auto-compaction can happen half-way through a live turn.
        return {}
    if event == "status":
        current = direct
        observe(db, data, sid, project, now)
    elif event == "SessionStart":
        current = (direct or (current if state and now-state["observed"] < 10 else None)
                   or settings_effort(model_of(data)))
    if not state or event in ("status", "SessionStart"):
        db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)", (sid, project, current, now))
    turn = active(db, sid, agent)
    main = active(db, sid, "")
    scan(db, data.get("transcript_path"), sid, "", now, baseline=main is None and event in
         ("SessionStart", "UserPromptSubmit", "status"))
    if agent and data.get("agent_transcript_path"):
        scan(db, data["agent_transcript_path"], sid, agent, now)
    if event == "status":
        if main and (not prompt or not main["prompt"] or prompt == main["prompt"]):
            # Don't refresh seen: an Esc-interrupted turn gets no Stop and would bill idle time.
            db.execute("UPDATE turns SET effort=? WHERE id=? AND effort='unknown'",
                       (current or "unknown", main["id"]))
        return {}
    if event in ("SessionEnd", "SessionStart"):
        for t in db.execute("SELECT * FROM turns WHERE sid=? AND finish IS NULL", (sid,)).fetchall():
            end(db, t, min(now, t["seen"]+LEASE), event)
        return {}
    starting = event in ("UserPromptSubmit", "SubagentStart")
    # Main agent only: background subagents outlive their prompt and must still close and gate.
    if turn and not agent and not starting and prompt and turn["prompt"] and prompt != turn["prompt"]:
        return {}  # Late interrupt for a previous prompt
    if starting and turn:
        end(db, turn, min(now, turn["seen"]+LEASE), "superseded")
        turn = None
    configured = os.getenv("CLAUDE_CODE_EFFORT_LEVEL")
    fallback = configured if configured in LEVELS else current
    if not fallback and starting:
        fallback = settings_effort(model_of(data))
    level = direct or (turn and turn["effort"]) or (agent and main and main["effort"]) or fallback
    if level not in LEVELS:
        level = "unknown"
    if event == "UserPromptSubmit":
        # Conservative preview of the one-turn keyword. The tool hook sees actual effort.
        text = data.get("prompt", "")
        if (os.getenv("CLAUDE_CODE_DISABLE_ULTRATHINK") != "1" and
            configured not in ("low","medium","high") and not text.lstrip().startswith("/")
            and re.search(r"(?i)(?:^|\s)ultrathink(?=\s|[.,!?]|$)", text) and level != "max"):
            level = "xhigh"
    if not turn and event in ("PreToolUse", "PostToolBatch"):
        # A parallel tool or the final batch can arrive after a deny.
        last = db.execute("SELECT * FROM turns WHERE sid=? AND agent=? ORDER BY id DESC LIMIT 1",
                          (sid,agent)).fetchone()
        if (last and last["outcome"] == "stopped" and
            (not prompt or not last["prompt"] or last["prompt"] == prompt)):
            return halt(event, last["reason"])
    if not turn and (starting or event in ("PreToolUse", "PostToolBatch")):
        db.execute("""INSERT INTO turns(sid,agent,prompt,project,effort,start,seen,outcome)
                      VALUES(?,?,?,?,?,?,?,'running')""", (sid,agent,prompt,project,level,now,now))
        turn = active(db, sid, agent)
    if not turn:
        return {}
    if level == "unknown":
        level = fallback or "unknown"
    # Preserve a confirmed high-effort step when a later hook reports a lower
    # session setting. A whole turn is the unit of accounting.
    if not starting:
        if direct == "xhigh" or (direct == "max" and c["count_max"]):
            db.execute("INSERT OR REPLACE INTO confirmed VALUES(?,?)",(turn["id"],direct))
        else:
            confirmed = db.execute("SELECT level FROM confirmed WHERE turn_id=?", (turn["id"],)).fetchone()
            if confirmed:
                level = confirmed["level"]
    db.execute("UPDATE turns SET seen=?,effort=? WHERE id=?", (now,level,turn["id"]))
    if event in ("Stop", "StopFailure", "SubagentStop"):
        end(db, turn, now, event)
        return {}
    if event in GATES:
        reason = ("Kill switch is on: new requests are disabled." if c["kill_switch"] and event == "UserPromptSubmit"
                  else limit_reason(c, budget(db, c, now), level, now-turn["start"]))
        if reason:
            outcome = "blocked" if starting else "stopped"
            end(db, turn, now, outcome, reason)
            if starting:
                return {"decision":"block", "reason":reason}
            return halt(event, reason)
        if starting and level == "unknown":
            return {"systemMessage":"xhigh guard: effort unknown. Checking again at the next tool step."}
    return {}

def describe(c, b):
    def pair(amount, key):
        return amount if c[key] is None else f"{amount}/{c[key]:g}"
    used = pair(format(b["seconds"]/60, ".1f"), "minutes_per_5h")
    text = f"xhigh {used} min"
    if c["tokens_per_5h"] is not None:
        text += " | " + pair(str(b["tokens"]), "tokens_per_5h") + " tok"
    if b["reset"]:
        reset = datetime.fromtimestamp(b["reset"]).astimezone().strftime("%H:%M %Z")
        text += f" | account {b['percent']:g}% | resets {reset}"
    else:
        text += " | 5h local"
    if b["daily"]:
        text += f" | today {b['daily']['used']:.3g}/{b['daily']['quota']:.3g}%"
    return text

def report(db, c, now):
    b = budget(db, c, now)
    print(describe(c, b))
    print("Window starts", datetime.fromtimestamp(b["since"], timezone.utc).isoformat())
    print("     min    xhigh        input       output    cache read   cache write   project")
    rows = db.execute("""WITH durations AS (
      SELECT project,effort,max(0,coalesce(finish,min(:now,seen+:lease))-max(start,:since)) seconds
      FROM turns WHERE (finish>:since OR finish IS NULL) AND agent=''
    ), totals AS (
      SELECT project,sum(seconds)/60.0 minutes,
      sum(CASE WHEN effort IN ('xhigh',:extra) THEN seconds ELSE 0 END)/60.0 guarded
      FROM durations GROUP BY project
    ), counts AS (
      SELECT t.project,sum(input_tokens) i,sum(output_tokens) o,sum(cache_read_input_tokens) r,
      sum(cache_creation_input_tokens) w FROM requests q JOIN turns t ON t.id=q.turn_id
      WHERE q.ts>=:since GROUP BY t.project
    )
    SELECT * FROM totals LEFT JOIN counts USING(project) ORDER BY minutes DESC""",
    dict(since=b["since"],now=now,lease=LEASE,extra="max" if c["count_max"] else "xhigh"))
    for row in rows:
        project, mins, high, *numbers = row
        print(f"{mins:8.2f} {high:8.2f}" + "".join(f"{n or 0:13,d}" for n in numbers), " ", project)

def session(db, c, now, sid):
    """Data for the Claude Code session panel (hooks/register.tsx)."""
    sums = ("count(*) requests,coalesce(sum(input_tokens),0) input,coalesce(sum(output_tokens),0) output,"
            "coalesce(sum(cache_read_input_tokens),0) cache_read,"
            "coalesce(sum(cache_creation_input_tokens),0) cache_write")
    rows = lambda sql: [dict(r) for r in db.execute(sql, dict(sid=sid, now=now, lease=LEASE))]
    # Subagent requests count toward the prompt that was running when they were made.
    turns = rows(f"""WITH main AS (
      SELECT id,effort,start,finish IS NULL active,max(0,coalesce(finish,min(:now,seen+:lease))-start) seconds
      FROM turns WHERE sid=:sid AND agent='' AND outcome!='blocked'
    ), spent AS (
      SELECT (SELECT id FROM main WHERE start<=r.ts+.001 ORDER BY start DESC,id DESC LIMIT 1) main_id,{sums}
      FROM requests r JOIN turns t ON t.id=r.turn_id WHERE t.sid=:sid GROUP BY 1
    )
    SELECT effort,active,seconds,coalesce(input,0) input,coalesce(output,0) output,
    coalesce(cache_read,0) cache_read,coalesce(cache_write,0) cache_write
    FROM main LEFT JOIN spent ON main_id=id ORDER BY start,id""")
    models = rows(f"SELECT coalesce(model,'?') model,{sums} FROM requests r JOIN turns t ON t.id=r.turn_id "
                  "WHERE t.sid=:sid GROUP BY 1 ORDER BY sum(output_tokens) DESC")
    context = rows("""SELECT input_tokens+cache_read_input_tokens+cache_creation_input_tokens n
      FROM requests r JOIN turns t ON t.id=r.turn_id WHERE t.sid=:sid AND t.agent='' ORDER BY r.ts""")
    b = budget(db, c, now)
    return dict(turns=turns, models=models, context=[r["n"] for r in context],
                guard=dict(minutes=b["seconds"]/60, max_minutes=c["minutes_per_5h"], tokens=b["tokens"],
                           max_tokens=c["tokens_per_5h"], daily=b["daily"], kill_switch=c["kill_switch"]))

def export(db, table):
    query = ("SELECT * FROM usage ORDER BY id" if table == "export" else
             "SELECT datetime(ts,'unixepoch') as observed_utc,sid,project,used_percent,"
             "datetime(reset,'unixepoch') as reset_utc FROM quota ORDER BY ts")
    rows = db.execute(query)
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow(d[0] for d in rows.description)
    for row in rows:
        out.writerow(row)

def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=["install","uninstall","statusline","report","export","quota","session","hook","status","forward"],
        help="Install or uninstall user hooks, set up only the status line (plugin installs), report current usage, or export turn or quota CSV to stdout. "
             "session, hook, status and forward are Claude Code entry points.")
    mode = parser.parse_args().command
    if mode in ("install","uninstall","statusline"):
        setup(mode == "uninstall", mode == "statusline")
        return
    raw = sys.stdin.buffer.read() if mode in ("hook","status","forward") else None
    data = {}
    try:
        if raw is not None:
            data = json.loads(raw)
        if mode == "hook":
            if duplicate_hook():
                return
            if data.get("hook_event_name") == "SessionStart" and SCRIPT.exists():
                copy_files()  # Plugin updates must also reach the status line's copy.
        c = config()
        with connect() as db:
            now = time.time()
            if mode == "report":
                report(db,c,now)
            elif mode == "session":
                print(json.dumps(session(db,c,now,os.environ["CLAUDE_CODE_SESSION_ID"])))
            elif mode in ("export","quota"):
                export(db,mode)
            else:
                result = process(db,data,c,now)
                if mode == "status":
                    print((level_of(data) or "?") + " | " + describe(c,budget(db,c,now)))
                elif mode == "hook" and result:
                    print(json.dumps(result))
    except Exception as exc:
        if raw is None:
            raise
        # Never put raw tool arguments or prompts in errors. Surface failures visibly.
        msg = f"xhigh guard unavailable ({type(exc).__name__}). Check config and run the report."
        if mode == "hook":
            print(json.dumps({"systemMessage":msg}))
        else:
            print(msg, file=sys.stderr if mode == "forward" else sys.stdout)
    finally:
        if mode == "forward":
            sys.stdout.buffer.write(raw)

if __name__ == "__main__":
    if os.name != "nt":
        os.umask(0o077)
    try:
        main()
    except (ValueError, OSError, sqlite3.Error) as e:
        sys.exit(f"xhigh guard: {e}")
