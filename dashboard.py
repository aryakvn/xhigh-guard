#!/usr/bin/env python3
"""Token analytics TUI over usage.sqlite3. Keys: r refresh, q quit."""
from bisect import bisect_right
from collections import Counter
from functools import lru_cache
import math
import os
import subprocess
import time
from datetime import date, timedelta
import sqlite3

from rich.text import Text
from textual.app import App
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.widgets import Footer, Header, Input, Select, Static

from xhigh_guard import CONFIG, DB, DEFAULT, PERIOD, daily, read_json, save_json

CACHED, UNCACHED, OUT = "#2ec4b6", "#ff9f1c", "#9d4edd"
MAIN, SUB, FORECAST = "#338ced", "#e24d8b", "#6e7681"
EFFORTS = {"low": "#06d6a0", "medium": "#4cc9f0", "high": "#ffd166", "xhigh": "#ff9f1c", "max": "#f72585"}
PALETTE = ["#4cc9f0", "#f72585", "#ffd166", "#06d6a0", "#b5179e", "#ef476f", "#8ecae6", "#adb5bd"]
TOTAL = "input_tokens+output_tokens+cache_read_input_tokens+cache_creation_input_tokens"
UNC = "input_tokens+cache_creation_input_tokens"
# $ per MTok (input, cache read) by model prefix, first match wins; output is 5x input on every model.
# https://platform.claude.com/docs/en/about-claude/pricing as of 2026-12-29. Unknown models count as current Opus.
PRICES = {"claude-fable-5-2": (8, .2), "claude-fable-5-1": (10, .25), "claude-fable": (10, 1),
          "claude-opus-5-6": (4, .2), "claude-opus-5-5": (4, .2), "claude-opus": (5, .5),
          "claude-sonnet-5-6": (2, .1), "claude-sonnet-5-5": (2, .1), "claude-sonnet-5": (2, .2), "claude-sonnet": (3, .3),
          "claude-haiku-5-5": (.1, .01), "claude-haiku": (1, .1), "": (4, .2)}
COST_KINDS = ("Cache read", "Cache write", "Output", "Uncached input")
USAGE = "r.model,t.agent,r.input_tokens,r.output_tokens,r.cache_read_input_tokens,r.cache_creation_input_tokens"
HEAT = ["#2d333b", "#0e4429", "#006d32", "#26a641", "#39d353"]  # GitHub contribution greens
DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


PERIODS = [("1h", 3600), ("6h", 6 * 3600), ("24h", 86400), ("7d", 7 * 86400), ("30d", 30 * 86400), ("all", None)]
since = 0.0  # set by the app; the temp view `req` hides requests older than this
on_turn, on_req = "1", "1"  # filter bar as SQL conditions on turns t and requests r, set by the app


@lru_cache
def prices(model):
    return next(v for k, v in PRICES.items() if (model or "").startswith(k))


def cost(model, agent, inp, out, read, write):
    """USAGE columns of one request → API price in dollars for each of COST_KINDS."""
    p_in, p_read = prices(model)
    if (model or "").startswith("claude-haiku-5-5") and inp + read + write > 100_000:  # its long-prompt rate card
        p_in, p_read = p_in * 5, p_read * 5
    # shortcut: cache TTL is not recorded, so main-agent writes count as 1h (2x) and subagent writes as 5m (1.25x),
    # which is what Claude Code mostly sends; store the TTL split in xhigh_guard.record if that changes
    return p_read * read / 1e6, p_in * write * (1.25 if agent else 2) / 1e6, p_in * 5 * out / 1e6, p_in * inp / 1e6


def lit(s):
    """Views cannot take bound parameters, so filter text is embedded as an SQL string literal."""
    return "'" + s.replace("'", "''") + "'"


def filters(path="", keyword="", project="", model="", effort=""):
    """Filter bar values → (on_turn, on_req). path matches that folder and everything below it."""
    turn, req = [], []
    if path := path.strip():
        root = os.path.expanduser(path).replace("\\", "/").rstrip("/") + "/"
        turn.append(f"substr(replace(t.project,'\\','/')||'/',1,{len(root)})={lit(root)}")
    if keyword := keyword.strip():
        turn.append(f"instr(lower(t.project),lower({lit(keyword)}))")
    if project:
        turn.append(f"t.project={lit(project)}")
    if effort:
        turn.append(f"t.effort={lit(effort)}")
    if model:
        req.append(f"r.model={lit(model)}")
    return " AND ".join(turn) or "1", " AND ".join(req) or "1"


def q(sql, *a):
    """Runs sql with two filtered views: `req` (period and filter bar) and `trn` (turns, filter bar only)."""
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as c:
        c.execute("CREATE TEMP VIEW req AS SELECT r.* FROM requests r LEFT JOIN turns t ON t.id=r.turn_id "
                  f"WHERE r.ts>={since!r} AND {on_turn} AND {on_req}")
        c.execute(f"CREATE TEMP VIEW trn AS SELECT * FROM turns t WHERE {on_turn}"
                  + (f" AND id IN (SELECT turn_id FROM requests r WHERE {on_req})" if on_req != "1" else ""))
        return c.execute(sql, a).fetchall()


def fmt(n):
    for s, u in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= s:
            return f"{n / s:.2f}{u}"
    return str(int(n))


def usd(v):
    return f"${v:,.0f}" if v >= 100 else f"${v:.2f}"


def percent(v):
    return "—" if v is None else f"{v:.3g}%"


def short(p):
    return "/".join((p or "?").rstrip("/").split("/")[-2:])


def fmt_dur(s):
    return f"{s / 86400:.1f}d" if s >= 86400 else f"{s / 3600:.1f}h" if s >= 3600 else f"{s / 60:.0f}m"


def donut(parts, r=6):
    """parts: [(label, value, color)]. Cells are ~2:1, so each unit is 2 chars wide."""
    tot = sum(v for _, v, _ in parts) or 1
    bounds, acc = [], 0
    for _, v, c in parts:
        acc += v / tot
        bounds.append((acc, c))
    rows = []
    for y in range(-r, r + 1):
        t = Text()
        for x in range(-r, r + 1):
            d = math.hypot(x, y)
            if r * 0.5 <= d <= r + 0.3:
                a = (math.atan2(x, -y) / (2 * math.pi)) % 1
                t.append("██", next((c for b, c in bounds if a <= b), bounds[-1][1] if bounds else "#444444"))
            else:
                t.append("  ")
        rows.append(t)
    legend = [Text.assemble(("● ", c), f"{l[:26]:<26} {fmt(v):>8} {v / tot:6.1%}") for l, v, c in parts]
    off = (len(rows) - len(legend)) // 2
    out = Text()
    for i, row in enumerate(rows):
        out.append_text(row)
        out.append("   ")
        if 0 <= i - off < len(legend):
            out.append_text(legend[i - off])
        out.append("\n")
    return out


def bars(rows, width=34, f=fmt):
    """rows: [(label, [(value, color), ...])] stacked horizontal bars, scaled to the largest."""
    mx = max((sum(v for v, _ in s) for _, s in rows), default=0) or 1
    out = Text()
    for label, segs in rows:
        out.append(f"{label[:24]:<24} ")
        used = 0
        for v, c in segs:
            n = round(v / mx * width)
            out.append("█" * n, c)
            used += n
        out.append(" " * (width - used) + f" {f(sum(v for v, _ in segs)):>8}\n")
    return out


def histogram(buckets, height=9, color=CACHED, w=6, f=fmt, mx=None):
    """buckets: [(label, value)] → vertical bars with eighth-block tops. color: one, or one per bucket; mx: fixed scale."""
    mx = mx or max((v or 0 for _, v in buckets), default=0) or 1
    colors = [color] * len(buckets) if isinstance(color, str) else color
    ticks = " ▁▂▃▄▅▆▇█"
    out = Text().append(f"max {f(mx)}\n", "dim")
    for lvl in range(height, 0, -1):
        for (_, v), c in zip(buckets, colors):
            e = (v or 0) / mx * height * 8 - (lvl - 1) * 8
            out.append(ticks[max(0, min(8, int(e)))] * (w - 1) + " ", c)
        out.append("\n")
    for l, _ in buckets:
        out.append(f"{l[:w - 1]:<{w}}", "dim")
    out.append("\n")
    for _, v in buckets:
        out.append(f"{f(v)[:w - 1]:<{w}}", "bold")
    return out


def binned(rows, edges):
    """rows: [(x, weight)] → summed weight per bin; bin i holds x < edges[i], the last one everything above."""
    out = [0] * (len(edges) + 1)
    for x, v in rows:
        out[bisect_right(edges, x)] += v
    return out


def heatmap(grid, header):
    """grid: 7 weekday rows (Sun..Sat) of values, None = no cell → GitHub-style squares, 4 levels vs the max."""
    mx = max((v for r in grid for v in r if v), default=0) or 1
    out = Text(f"     {header}\n", "dim")
    for lbl, row in zip(DAYS, grid):
        out.append(f"{lbl:<5}", "dim")
        for v in row:
            out.append("  " if v is None else "■ ", HEAT[math.ceil(v / mx * 4)] if v else HEAT[0])
        out.append(f" {fmt(sum(v or 0 for v in row)):>8}\n")
    out.append("     less ", "dim")
    for c in HEAT:
        out.append("■ ", c)
    out.append(f"more   (max {fmt(mx)} tokens/cell)", "dim")
    return out


def limit_bars(rows, width, scale=None):
    """rows: [(label, {"5h": %, "7d": %})] → a 5h and a 7d bar per row, each column scaled to 100 or its own max."""
    lw = max(len(l) for l, _ in rows)
    out = Text()
    for label, v in rows:
        out.append(f"{label:<{lw}}  ", "dim")
        for name, c in (("5h", UNCACHED), ("7d", PALETTE[0])):
            pct = v.get(name)
            mx = scale or max((r.get(name) or 0 for _, r in rows), default=0) or 1
            n = round((pct or 0) / mx * width)
            out.append(f"{name} ").append("█" * n, c).append("░" * (width - n), "#2d333b")
            out.append(f" {'—' if pct is None else f'{pct:.3g}%':>5}  ")
        out.append("\n")
    return out


class Dashboard(App):
    TITLE = "Claude token analytics"
    AUTO_FOCUS = "VerticalScroll"  # not the filter bar, whose text fields would swallow the single-key shortcuts
    BINDINGS = [("r", "refresh", "Refresh"), ("q", "quit", "Quit"),
                ("f", "focus_filters", "Filter"), ("c", "clear_filters", "Clear filters"), ("escape", "leave_filters", "Back"),
                ("k", "kill", "Kill switch"), ("x", "end_sessions", "End all sessions"),
                ("d", "daily_even", "Even daily quota"), ("right_square_bracket", "daily_override(1)", "Quota +"),
                ("left_square_bracket", "daily_override(-1)", "Quota -"), ("D", "daily_override(0)", "Clear override"),
                ("p", "period(1)", "Period +"), ("P", "period(-1)", "Period -"),
                ("plus,equals_sign", "buckets(1)", "Buckets +"), ("minus", "buckets(-1)", "Buckets -")]
    period, nbuckets = 5, 16  # index into PERIODS (default: all), histogram bucket count
    CSS = """
    Grid { grid-size: 2; grid-gutter: 1; height: auto; padding: 0 1; }
    .kpis { height: 5; padding: 0 1; }
    .kpi, .card { border: round $primary; padding: 0 1; height: auto; }
    .kpi { width: 1fr; height: 5; content-align: center middle; }
    .card { height: auto; min-height: 8; }
    .full { height: auto; margin: 1 1 0 1; }
    .half { grid-size: 1; margin: 1 0 0 0; }
    .wide .half { grid-size: 2; }
    #filters { height: 3; padding: 0 1; }
    #filters > * { width: 1fr; height: 3; border: round $primary; padding: 0 1; background: transparent; }
    #filters > *:focus, #filters > *:focus-within { border: round $accent; }
    #filters SelectCurrent { border: none; padding: 0; background: transparent; }
    """

    def compose(self):
        yield Header()
        # shortcut: the dropdowns list what was recorded at startup; reload them in action_refresh if that gets in the way
        projects = sorted((short(p), p) for p, in q("SELECT DISTINCT project FROM turns WHERE project!=''"))
        models = [(m, m) for m, in q("SELECT DISTINCT model FROM requests WHERE model NOT LIKE '<%' ORDER BY 1")]
        efforts = [(e, e) for e, in q("SELECT DISTINCT effort FROM turns WHERE effort!=''")]
        efforts.sort(key=lambda e: list(EFFORTS).index(e[0]) if e[0] in EFFORTS else 99)
        with Horizontal(id="filters"):
            for name, title, hint in (("path", "Path", "/folder and below"), ("keyword", "Path contains", "keyword")):
                field = Input(id=name, placeholder=hint)
                field.border_title = title
                yield field
            for name, options in (("project", projects), ("model", models), ("effort", efforts)):
                field = Select([("All", "")] + [(Text(label), v) for label, v in options], id=name, value="", allow_blank=False)
                field.border_title = name.capitalize()
                yield field
        with VerticalScroll():
            for row in (range(4), range(4, 8)):
                with Horizontal(classes="kpis"):
                    for i in row:
                        yield Static(id=f"k{i}", classes="kpi")
            cards = []
            for i, t in enumerate(("Token mix", "Top models", "Top projects by total tokens",
                                   "Per project: uncached + output (cache reads excluded)",
                                   "Tokens over time", "Request size histogram (tokens/request)",
                                   "Model × effort: uncached + output (cache reads excluded)",
                                   "Top projects by total tokens, split by effort",
                                   "Tokens per day", "Tokens by weekday × hour",
                                   "Peak 5h / 7d limit usage per day",
                                   "Limit usage by project (%-points, each increase split by token cost in that interval)",
                                   "5h limit: current window", "7d limit: current window",
                                   "Cost by token type (share of API-equivalent cost)", "Cost by context size",
                                   "Cost by project: main agent vs subagents", "Costliest sessions (project, first request)",
                                   "Uncached share of input", "Turn duration")):
                c = Static(id=f"c{i}", classes="card")
                c.border_title = t
                cards.append(c)
            # Full-width cards sit outside the grids: Textual over-measures auto rows that contain column-span cells.
            yield Grid(*cards[:6])
            yield Vertical(*cards[6:8], classes="full")
            yield Grid(*cards[8:10], classes="half")
            yield Vertical(*cards[10:12], classes="full")
            yield Grid(*cards[12:], classes="half")
        yield Footer()

    def on_mount(self):
        self.action_refresh()
        self.call_after_refresh(self.action_refresh)  # cards have no width until first layout

    def apply_filters(self):
        global on_turn, on_req
        new = filters(**{w.id: w.value for w in self.query("#filters > *")})
        if new != (on_turn, on_req):
            on_turn, on_req = new
            self.action_refresh()

    # Text fields apply on Enter or when left, not per key: a refresh can take a second.
    def on_input_submitted(self):
        self.apply_filters()

    def on_input_blurred(self):
        self.apply_filters()

    def on_select_changed(self):
        self.apply_filters()

    def action_focus_filters(self):
        self.query_one("#path").focus()

    def action_leave_filters(self):
        self.query_one(VerticalScroll).focus()

    def action_clear_filters(self):
        for w in self.query("#filters > *"):
            w.value = ""
        self.apply_filters()

    def action_period(self, d):
        self.period = (self.period + d) % len(PERIODS)
        self.action_refresh()

    def action_kill(self):
        c = read_json(CONFIG, {})
        c["kill_switch"] = not c.get("kill_switch", False)
        save_json(CONFIG, c)
        self.action_refresh()

    def action_daily_even(self):
        c = read_json(CONFIG, {})
        c["daily_quota"] = not c.get("daily_quota", False)
        save_json(CONFIG, c)
        self.action_refresh()

    def action_daily_override(self, d):
        # Steps from the quota currently in force, so the first press nudges the even split.
        c = read_json(CONFIG, {})
        cur = self.today["quota"] if self.today else 0
        c["daily_quota_percent"] = None if d == 0 else max(0, min(100, round(cur) + d))
        save_json(CONFIG, c)
        self.action_refresh()

    armed = False
    today = None

    def action_end_sessions(self):
        # -x matches the process name exactly; -f would also match this dashboard's own path under .claude/.
        if not self.armed:
            self.armed = True
            self.notify("Press x again to kill ALL claude sessions", severity="warning")
            return
        self.armed = False
        r = subprocess.run(["pkill", "-x", "claude"])
        self.notify("Sent SIGTERM to claude sessions" if r.returncode == 0 else "No claude sessions found")

    def action_buckets(self, d):
        self.nbuckets = max(3, min(40, self.nbuckets + d))
        self.action_refresh()

    def on_resize(self):
        # weekday×hour heatmap needs ~66 cols, so half-width cards sit side by side only when both fit
        self.screen.set_class(self.size.width >= 140, "wide")
        self.call_after_refresh(self.action_refresh)  # redraw once cards have their new widths

    def action_refresh(self):
        global since
        label, secs = PERIODS[self.period]
        since = time.time() - secs if secs else 0.0
        cfg = {**DEFAULT, **(read_json(CONFIG, {}) or {})}
        kill = "ON" if cfg["kill_switch"] else "off"
        # quota7d only exists once the updated guard has run
        limits = [(n, t) for n, t in (("5h", "quota"), ("7d", "quota7d")) if q("SELECT 1 FROM sqlite_master WHERE name=?", t)]
        now_lim, live = [], {}
        for n, t in limits:
            r = q(f"SELECT used_percent,reset FROM {t} WHERE reset>? ORDER BY ts DESC LIMIT 1", time.time())
            if r:
                live[n] = (t, *r[0])
            now_lim.append(f"{n}: {r[0][0]:g}% (resets {time.strftime('%a %H:%M', time.localtime(r[0][1]))})" if r else f"{n}: —")
        self.today = None
        if ("7d", "quota7d") in limits:
            with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as conn:
                self.today = daily(conn, cfg, time.time())
        if self.today:
            mode = "even" if cfg["daily_quota_percent"] is None else "manual"
            now_lim.append(f"today: {self.today['used']:.3g}/{self.today['quota']:.3g}% ({mode}) [d/[/]/D]")
        else:
            now_lim.append("daily quota: off [d]")
        self.sub_title = f"{' · '.join(now_lim)} · KILL SWITCH: {kill} [k] · period: {label} · buckets: {self.nbuckets}   [p/P] period  [+/-] buckets"

        self.forecast(live)

        per_day = {}
        for n, t in limits:
            for d, pct in q(f"SELECT date(ts,'unixepoch','localtime'),max(used_percent) FROM {t} WHERE ts>=? GROUP BY 1", since):
                per_day.setdefault(d, {})[n] = pct
        lw = max(10, (self.query_one("#c10").size.width - 46) // 2)
        if per_day:
            d0 = max(date.fromisoformat(min(per_day)), date.fromtimestamp(since))
            days = [d0 + timedelta(i) for i in range((date.today() - d0).days + 1)]
            self.query_one("#c10").update(limit_bars([(f"{d:%a %Y-%m-%d}", per_day.get(d.isoformat(), {})) for d in days], lw, 100))
        else:
            self.query_one("#c10").update("no limit observations in this period")

        # The limit is account-wide, so each observed % increase is split across projects by their requests since the previous observation.
        by_proj = {}
        for n, t in limits:
            period = PERIOD if n == "5h" else 7 * 86400
            rises = q(f"SELECT * FROM (SELECT ts,used_percent-coalesce(lag(used_percent) OVER w,0),coalesce(lag(ts) OVER w,reset-{period}) "
                      f"FROM {t} WINDOW w AS (PARTITION BY reset ORDER BY ts)) WHERE ts>=?", since)
            reqs = q(f"SELECT r.ts,t.project,{on_turn} AND {on_req},{USAGE} FROM requests r JOIN turns t ON t.id=r.turn_id WHERE r.ts>? ORDER BY r.ts",
                     min((t0 for _, _, t0 in rises), default=0)) if rises else []
            spent = [(proj, shown, sum(cost(*u))) for _, proj, shown, *u in reqs]  # not an SQL function: per-row callbacks stall on the GIL
            times, share = [r[0] for r in reqs], Counter()
            for ts, dp, t0 in rises:
                part = spent[bisect_right(times, t0):bisect_right(times, ts)]
                tot = sum(c for _, _, c in part)
                for proj, shown, c in part:
                    if shown:
                        share[proj] += dp * c / tot if tot else 0
            rows = list(share.items())
            other = sum(dp for _, dp, _ in rises) - sum(share.values())
            if other > 0.05 and (on_turn, on_req) == ("1", "1"):  # increases with no requests logged here: other machines, claude.ai, or sessions without hooks
                rows.append(("(no local requests)", other))
            for proj, v in rows:
                by_proj.setdefault(short(proj), {})[n] = v
        top = sorted(by_proj.items(), key=lambda kv: -sum(x or 0 for x in kv[1].values()))[:12]
        self.query_one("#c11").update(limit_bars(top, lw) if top else "no limit observations in this period")
        tot, cr, unc, out, n = q(f"SELECT sum({TOTAL}),sum(cache_read_input_tokens),sum({UNC}),"
                                 "sum(output_tokens),count(*) FROM req")[0]
        tot, cr, unc, out = (x or 0 for x in (tot, cr, unc, out))
        for i, (lbl, v, c) in enumerate((("TOTAL", tot, "bold"), ("CACHED (read)", cr, CACHED),
                                         ("UNCACHED (in+write)", unc, UNCACHED), ("OUTPUT", out, OUT))):
            self.query_one(f"#k{i}").update(Text.assemble((f"{fmt(v)}\n", f"bold {c}"), (f"{lbl}  ", "dim"),
                                                          (f"{v / tot:.1%}" if tot and i else f"{n} requests", "dim")))
        mix = [("Cached read", cr, CACHED), ("Uncached input", sum(r[0] or 0 for r in q("SELECT sum(input_tokens) FROM req")), UNCACHED),
               ("Cache write", unc - sum(r[0] or 0 for r in q("SELECT sum(input_tokens) FROM req")), "#ffd166"),
               ("Output", out, OUT)]
        self.query_one("#c0").update(donut(mix))

        models = q(f"SELECT model,sum({TOTAL}) s FROM req GROUP BY 1 HAVING s>0 ORDER BY s DESC")
        top = models[:7]
        if len(models) > 7:
            top.append(("other", sum(m[1] for m in models[7:])))
        self.query_one("#c1").update(donut([(m, v, PALETTE[i]) for i, (m, v) in enumerate(top)]))

        projs = q(f"SELECT t.project,sum(r.cache_read_input_tokens),sum(r.{UNC.replace('+', '+r.')}),sum(r.output_tokens),"
                  f"sum(r.{TOTAL.replace('+', '+r.')}) s FROM req r JOIN turns t ON t.id=r.turn_id "
                  "GROUP BY 1 ORDER BY s DESC LIMIT 10")
        unc_projs = sorted(projs, key=lambda p: -(p[2] + p[3]))
        self.query_one("#c2").update(bars([(short(p), [(s, PALETTE[0])]) for p, _, _, _, s in projs]))
        self.query_one("#c3").update(bars([(short(p), [(u, UNCACHED), (o, OUT)]) for p, _, u, o, _ in unc_projs])
                                     + Text.assemble(("\n█", UNCACHED), " uncached (input+cache write)  ", ("█", OUT), " output"))

        pe = q(f"SELECT t.project,coalesce(t.effort,'unknown'),sum(r.{TOTAL.replace('+', '+r.')}) FROM req r "
               "JOIN turns t ON t.id=r.turn_id WHERE t.project IN (SELECT project FROM turns tt JOIN req rr "
               f"ON tt.id=rr.turn_id GROUP BY 1 ORDER BY sum(rr.{TOTAL.replace('+', '+rr.')}) DESC LIMIT 10) GROUP BY 1,2")
        efforts = sorted({e for _, e, _ in pe}, key=lambda e: (list(EFFORTS).index(e) if e in EFFORTS else 99, e))
        col = {e: EFFORTS.get(e, "#adb5bd") for e in efforts}
        per = {}
        for p, e, v in pe:
            per.setdefault(p, {})[e] = v
        rows = sorted(per.items(), key=lambda kv: -sum(kv[1].values()))
        self.query_one("#c7").update(bars([(short(p), [(d.get(e, 0), col[e]) for e in efforts]) for p, d in rows], width=60)
                                     + Text.assemble("\n", *(x for e in efforts for x in (("█", col[e]), f" {e}  "))))

        me = q(f"SELECT r.model,coalesce(t.effort,'?'),sum(r.{UNC.replace('+', '+r.')}) u,sum(r.output_tokens) o "
               "FROM req r JOIN turns t ON t.id=r.turn_id WHERE r.model NOT LIKE '<%' GROUP BY 1,2 "
               "ORDER BY u+o DESC LIMIT 15")
        self.query_one("#c6").update(bars([(f"{m.replace('claude-', '')} {e}", [(u, UNCACHED), (o, OUT)]) for m, e, u, o in me], width=60)
                                     + Text.assemble(("\n█", UNCACHED), " uncached (input+cache write)  ", ("█", OUT), " output"))

        today = date.today()
        weeks = max(4, min(53, (self.query_one("#c8").size.width - 18) // 2))
        start = today - timedelta(days=(today.weekday() + 1) % 7 + 7 * (weeks - 1))  # a Sunday
        days = dict(q(f"SELECT date(ts,'unixepoch','localtime'),sum({TOTAL}) FROM req GROUP BY 1"))
        cal = [[None if (d := start + timedelta(7 * w + r)) > today else days.get(d.isoformat(), 0)
                for w in range(weeks)] for r in range(7)]
        months = ""
        for w in range(weeks):
            d = start + timedelta(7 * w)
            if d.day <= 7 and len(months) <= 2 * w:
                months = months.ljust(2 * w) + d.strftime("%b")
        self.query_one("#c8").update(heatmap(cal, months))

        hw = [[0] * 24 for _ in range(7)]
        for d, h, v in q(f"SELECT cast(strftime('%w',ts,'unixepoch','localtime') AS int),"
                         f"cast(strftime('%H',ts,'unixepoch','localtime') AS int),sum({TOTAL}) FROM req GROUP BY 1,2"):
            hw[d][h] = v
        self.query_one("#c9").update(heatmap(hw, "".join(f"{h:02}    " for h in range(0, 24, 3))))
        if any(map(any, hw)):
            pd = max(range(7), key=lambda d: sum(hw[d]))
            ph = max(range(24), key=lambda h: sum(r[h] for r in hw))
            self.query_one("#c9").border_title = f"Tokens by weekday × hour · busiest day: {DAYS[pd]} · busiest hour: {ph:02}:00"
        else:
            self.query_one("#c9").border_title = "Tokens by weekday × hour"

        self.costs()
        n_b = self.nbuckets
        w = max(3, (self.query_one("#c4").size.width - 4) // n_b)
        lo, hi = q("SELECT min(ts),max(ts) FROM req")[0]
        if lo is None:
            for c in ("#c4", "#c5", "#c18"):
                self.query_one(c).update("no data in this period")
            return
        span = max(hi - lo, 1)
        got = dict(q(f"SELECT min({n_b - 1},cast((ts-{lo})*{n_b}/{span} AS int)),sum({TOTAL}) FROM req GROUP BY 1"))
        f = "%H:%M" if span <= 86400 else ("%d %Hh" if span / n_b < 86400 else "%m-%d")
        lab = lambda i: time.strftime(f, time.localtime(lo + span * i / n_b))
        self.query_one("#c4").update(histogram([(lab(i), got.get(i, 0)) for i in range(n_b)], color=CACHED, w=w))
        self.query_one("#c4").border_title = f"Tokens per bucket ({fmt_dur(span / n_b)} each)"
        got = dict(q(f"SELECT min({n_b - 1},cast((ts-{lo})*{n_b}/{span} AS int)),100.0*sum({UNC})/sum({UNC}+cache_read_input_tokens) "
                     "FROM req GROUP BY 1"))
        self.query_one("#c18").update(histogram([(lab(i), got.get(i)) for i in range(n_b)], color=UNCACHED, w=w, f=percent))
        self.query_one("#c18").border_title = f"Uncached share of input ({fmt_dur(span / n_b)} buckets, lower is cheaper)"

        sizes = [r[0] for r in q(f"SELECT {TOTAL} FROM req WHERE {TOTAL}>0")]
        if sizes:  # log-spaced bins from smallest to largest request
            l0, l1 = math.log10(min(sizes)), math.log10(max(sizes)) + 1e-9
            counts = [0] * n_b
            for x in sizes:
                counts[min(n_b - 1, int((math.log10(x) - l0) / (l1 - l0) * n_b))] += 1
            edge = lambda i: 10 ** (l0 + (l1 - l0) * (i + 1) / n_b)
            self.query_one("#c5").update(histogram([("<" + fmt(edge(i)).replace(".00", ""), c) for i, c in enumerate(counts)], color=OUT, w=w))
        else:
            self.query_one("#c5").update("no data in this period")

    def forecast(self, live):
        """Current 5h and 7d windows: observed usage, then the average pace so far carried on to the reset."""
        now = time.time()
        ends, full = [], []
        for card, n, period, parts, f in (("#c12", "5h", PERIOD, 10, "%H:%M"), ("#c13", "7d", 7 * 86400, 7, "%a")):
            c = self.query_one(card)
            if n not in live:
                c.border_title = f"{n} limit: current window"
                c.update("no limit reading for the current window")
                continue
            t, used, reset = live[n]
            start, step = reset - period, period / parts
            pace = used / max(now - start, period / 20)  # the floor damps the noise right after a reset
            end = used + pace * (reset - now)
            seen = q(f"SELECT ts,used_percent FROM {t} WHERE reset=? ORDER BY ts", reset)
            cols, colors = [], []
            for i in range(1, parts + 1):
                at = start + i * step
                ahead = at - step > now
                cols.append((time.strftime(f, time.localtime(at)) if ahead or at <= now else "now",
                             min(100, used + pace * (at - now)) if ahead else max((p for ts, p in seen if ts <= at), default=None)))
                colors.append(FORECAST if ahead else UNCACHED if n == "5h" else PALETTE[0])
            c.update(histogram(cols, color=colors, w=max(3, (c.size.width - 4) // parts), f=percent, mx=100)
                     + Text.assemble(("\n█", colors[0]), " used by then  ", ("█", FORECAST), " forecast at the window's average pace"))
            ends.append(f"{n} {end:.0f}%")
            if end >= 100:
                full.append(f"⚠ {n} full ~{time.strftime('%a %H:%M', time.localtime(now + (100 - used) / pace))}")
            c.border_title = f"{n} limit: {used:g}% used · {full[-1] if end >= 100 else f'forecast {end:.0f}% at reset'}"
        self.query_one("#k7").update(Text.assemble((" · ".join(ends) or "—", "bold"), "\n", ("FORECAST AT RESET  ", "dim"),
                                                   (" ".join(full), "bold #fbb315") if full else ("current pace", "dim")))

    def costs(self):
        """API-equivalent dollars, cache efficiency and turn durations for the selected period."""
        kinds, spend, projects, sessions = [0] * 4, [], {}, {}
        for sid, project, ts, *u in q(f"SELECT t.sid,t.project,r.ts,{USAGE} FROM req r JOIN turns t ON t.id=r.turn_id ORDER BY r.ts"):
            parts = cost(*u)
            kinds = [a + b for a, b in zip(kinds, parts)]
            spend.append((u[2] + u[4] + u[5], sum(parts)))
            agent = bool(u[1])
            projects.setdefault(project, [0, 0])[agent] += sum(parts)
            sessions.setdefault(sid, (project, ts, [0, 0]))[2][agent] += sum(parts)
        total, sub = sum(kinds), sum(s for _, s in projects.values())
        hit = q(f"SELECT 100.0*sum(cache_read_input_tokens)/sum({UNC}+cache_read_input_tokens) FROM req")[0][0]
        prompts, failed = q("SELECT count(*),coalesce(sum(outcome='StopFailure'),0) FROM trn "
                            "WHERE agent='' AND outcome!='blocked' AND start>=?", since)[0]
        for i, (v, lbl, note) in enumerate(((usd(total), "API-EQUIVALENT COST", f"{usd(total / prompts)}/prompt" if prompts else ""),
                                            (percent(hit), "CACHE HIT RATE", "of input"),
                                            (percent(100 * sub / total if total else None), "SUBAGENTS", "of cost")), 4):
            self.query_one(f"#k{i}").update(Text.assemble((f"{v}\n", "bold"), (f"{lbl}  {note}", "dim")))

        secs = sorted(r[0] for r in q("SELECT finish-start FROM trn WHERE agent='' AND outcome='Stop' AND start>=?", since))
        c = self.query_one("#c19")
        if secs:
            names = ("<30s", "<1m", "<2m", "<5m", "<10m", "<30m", "<1h", "1h+")
            c.update(histogram(list(zip(names, binned([(s, 1) for s in secs], (30, 60, 120, 300, 600, 1800, 3600)))),
                               color=PALETTE[0], w=max(3, (c.size.width - 4) // 8)))
            c.border_title = (f"Turn duration · median {fmt_dur(secs[len(secs) // 2])} · p90 {fmt_dur(secs[len(secs) * 9 // 10])}"
                              f" · {failed / prompts:.1%} API errors")
        else:
            c.border_title = "Turn duration"
            c.update("no completed turns in this period")

        if not total:
            self.query_one("#c15").border_title = "Cost by context size"
            for i in (14, 15, 16, 17):
                self.query_one(f"#c{i}").update("no data in this period")
            return
        width = max(10, self.query_one("#c14").size.width - 38)
        hues = {"Cache read": CACHED, "Cache write": "#ffd166", "Output": OUT, "Uncached input": UNCACHED}
        self.query_one("#c14").update(bars([(k, [(v, hues[k])]) for k, v in sorted(zip(COST_KINDS, kinds), key=lambda kv: -kv[1])],
                                           width, lambda v: f"{v / total:.1%}"))

        c = self.query_one("#c15")
        edges = (50_000, 100_000, 150_000, 200_000, 300_000, 500_000)
        spend = binned(spend, edges)
        c.update(histogram(list(zip([f"<{e // 1000}K" for e in edges] + ["500K+"], spend)), color=PALETTE[0],
                           w=max(3, (c.size.width - 4) // 7), f=usd))
        c.border_title = f"Cost by context size · {sum(spend[4:]) / total:.0%} from requests above 200K"

        key = Text.assemble(("\n█", MAIN), " main agent  ", ("█", SUB), " subagents")
        rows = sorted(projects.items(), key=lambda kv: -sum(kv[1]))[:10]
        self.query_one("#c16").update(bars([(short(p), [(m, MAIN), (s, SUB)]) for p, (m, s) in rows], width, usd) + key)
        rows = sorted(sessions.values(), key=lambda v: -sum(v[2]))[:10]
        self.query_one("#c17").update(bars([(f"{short(p).split('/')[-1][:12]:<12} {time.strftime('%m-%d %H:%M', time.localtime(ts))}",
                                             [(m, MAIN), (s, SUB)]) for p, ts, (m, s) in rows], width, usd) + key)


if __name__ == "__main__":
    Dashboard().run()
