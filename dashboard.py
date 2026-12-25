#!/usr/bin/env python3
"""Token analytics TUI over usage.sqlite3. Keys: r refresh, q quit."""
import math
import subprocess
import time
from datetime import date, timedelta
import sqlite3
from pathlib import Path

from rich.text import Text
from textual.app import App
from textual.containers import Grid, Horizontal, VerticalScroll
from textual.widgets import Footer, Header, Static

from xhigh_guard import DEFAULT, PERIOD, daily, read_json, save_json

DB = Path(__file__).with_name("usage.sqlite3")
CONFIG = Path(__file__).with_name("config.json")
CACHED, UNCACHED, OUT = "#2ec4b6", "#ff9f1c", "#9d4edd"
EFFORTS = {"low": "#06d6a0", "medium": "#4cc9f0", "high": "#ffd166", "xhigh": "#ff9f1c", "max": "#f72585"}
PALETTE = ["#4cc9f0", "#f72585", "#ffd166", "#06d6a0", "#b5179e", "#ef476f", "#8ecae6", "#adb5bd"]
TOTAL = "input_tokens+output_tokens+cache_read_input_tokens+cache_creation_input_tokens"
UNC = "input_tokens+cache_creation_input_tokens"
# shortcut: API price ratios, ignores model differences (Haiku vs Opus); weight by model if attribution looks off
COST = "r.input_tokens+1.25*r.cache_creation_input_tokens+0.1*r.cache_read_input_tokens+5*r.output_tokens"
HEAT = ["#2d333b", "#0e4429", "#006d32", "#26a641", "#39d353"]  # GitHub contribution greens
DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


PERIODS = [("1h", 3600), ("6h", 6 * 3600), ("24h", 86400), ("7d", 7 * 86400), ("30d", 30 * 86400), ("all", None)]
since = 0.0  # set by the app; the temp view `req` hides requests older than this


def q(sql, *a):
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as c:
        c.execute(f"CREATE TEMP VIEW req AS SELECT * FROM requests WHERE ts>={since!r}")
        return c.execute(sql, a).fetchall()


def fmt(n):
    for s, u in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= s:
            return f"{n / s:.2f}{u}"
    return str(int(n))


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
                t.append("██", next((c for b, c in bounds if a <= b), bounds[-1][1]))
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


def bars(rows, width=34):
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
        out.append(" " * (width - used) + f" {fmt(sum(v for v, _ in segs)):>8}\n")
    return out


def histogram(buckets, height=9, color=CACHED, w=6):
    """buckets: [(label, value)] → vertical bars with eighth-block tops."""
    mx = max((v for _, v in buckets), default=0) or 1
    ticks = " ▁▂▃▄▅▆▇█"
    out = Text()
    for lvl in range(height, 0, -1):
        for _, v in buckets:
            e = v / mx * height * 8 - (lvl - 1) * 8
            out.append(ticks[max(0, min(8, int(e)))] * (w - 1) + " ", color)
        out.append(f"{'  ' + fmt(mx) if lvl == height else ''}\n")
    for l, _ in buckets:
        out.append(f"{l[:w - 1]:<{w}}", "dim")
    out.append("\n")
    for _, v in buckets:
        out.append(f"{fmt(v)[:w - 1]:<{w}}", "bold")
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
    BINDINGS = [("r", "refresh", "Refresh"), ("q", "quit", "Quit"), ("k", "kill", "Kill switch"), ("x", "end_sessions", "End all sessions"),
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
    #c6, #c7, #c8, #c9, #c10, #c11 { column-span: 2; }
    .wide #c8, .wide #c9 { column-span: 1; }
    """

    def compose(self):
        yield Header()
        with VerticalScroll():
            with Horizontal(classes="kpis"):
                for i in range(4):
                    yield Static(id=f"k{i}", classes="kpi")
            with Grid():
                for i, t in enumerate(("Token mix", "Top models", "Top projects by total tokens",
                                       "Per project: uncached + output (cache reads excluded)",
                                       "Tokens over time", "Request size histogram (tokens/request)",
                                       "Model × effort: uncached + output (cache reads excluded)",
                                       "Top projects by total tokens, split by effort",
                                       "Tokens per day", "Tokens by weekday × hour",
                                       "Peak 5h / 7d limit usage per day",
                                       "Limit usage by project (%-points, each increase split by token cost in that interval)")):
                    c = Static(id=f"c{i}", classes="card")
                    c.border_title = t
                    yield c
        yield Footer()

    def on_mount(self):
        self.action_refresh()
        self.call_after_refresh(self.action_refresh)  # cards have no width until first layout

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
        # weekday×hour heatmap needs ~66 cols, so the last two cards sit side by side only when both fit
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
        now_lim = []
        for n, t in limits:
            r = q(f"SELECT used_percent,reset FROM {t} WHERE reset>? ORDER BY ts DESC LIMIT 1", time.time())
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
            inc = (f"WITH d AS (SELECT ts,used_percent-coalesce(lag(used_percent) OVER w,0) dp,"
                   f"coalesce(lag(ts) OVER w,reset-{period}) t0 FROM {t} WINDOW w AS (PARTITION BY reset ORDER BY ts)) ")
            rows = q(inc + f"SELECT project,sum(x) FROM (SELECT t.project,d.dp*sum({COST})/sum(sum({COST})) OVER (PARTITION BY d.ts) x "
                     "FROM d JOIN requests r ON r.ts>d.t0 AND r.ts<=d.ts JOIN turns t ON t.id=r.turn_id "
                     "WHERE d.ts>=? GROUP BY d.ts,t.project) GROUP BY 1", since)
            other = (q(inc + "SELECT sum(dp) FROM d WHERE ts>=?", since)[0][0] or 0) - sum(v or 0 for _, v in rows)
            if other > 0.05:  # increases with no requests logged here: other machines, claude.ai, or sessions without hooks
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

        me = q(f"SELECT r.model,coalesce(t.effort,'?'),sum(r.{UNC.replace('+', '+r.')}),sum(r.output_tokens) "
               "FROM req r JOIN turns t ON t.id=r.turn_id WHERE r.model NOT LIKE '<%' GROUP BY 1,2 "
               "ORDER BY 3+4 DESC LIMIT 15")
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

        n_b = self.nbuckets
        w = max(3, (self.query_one("#c4").size.width - 4) // n_b)
        lo, hi = q("SELECT min(ts),max(ts) FROM req")[0]
        if lo is None:
            self.query_one("#c4").update("no data in this period")
            self.query_one("#c5").update("no data in this period")
            return
        span = max(hi - lo, 1)
        got = dict(q(f"SELECT min({n_b - 1},cast((ts-{lo})*{n_b}/{span} AS int)),sum({TOTAL}) FROM req GROUP BY 1"))
        f = "%H:%M" if span <= 86400 else ("%d %Hh" if span / n_b < 86400 else "%m-%d")
        lab = lambda i: time.strftime(f, time.localtime(lo + span * i / n_b))
        self.query_one("#c4").update(histogram([(lab(i), got.get(i, 0)) for i in range(n_b)], color=CACHED, w=w))
        self.query_one("#c4").border_title = f"Tokens per bucket ({fmt_dur(span / n_b)} each)"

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


if __name__ == "__main__":
    Dashboard().run()
