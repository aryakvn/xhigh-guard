"""Run with: python3 test_dashboard.py"""
import asyncio
import os
import sqlite3
import tempfile
import time

with tempfile.TemporaryDirectory() as tmp:
    os.environ["CLAUDE_CONFIG_DIR"] = tmp  # before the import: the guard resolves its paths once
    import dashboard as d
    import xhigh_guard as g

    M = 1_000_000
    near = lambda got, want: all(abs(a - b) < 1e-9 for a, b in zip(got, want))
    # cache read, cache write, output, uncached input
    assert near(d.cost("claude-opus-5-6", "", M, M, M, M), (.2, 8, 20, 4)), "main agent writes the 1h cache"
    assert near(d.cost("claude-opus-5-6", "a1", M, M, M, M), (.2, 5, 20, 4)), "subagents write the 5m cache"
    assert near(d.cost("claude-opus-4-8", "", M, M, M, M), (.5, 10, 25, 5)), "older Opus falls through to its family"
    assert near(d.cost("claude-haiku-5-5", "", 0, M, 100_000, 0), (.001, 0, .5, 0))
    assert near(d.cost("claude-haiku-5-5", "", 0, M, 100_001, 0), (.05 * .100001, 0, 2.5, 0)), "long prompts cost more"
    assert near(d.cost(None, "", M, 0, 0, 0), (0, 0, 0, 4))
    assert d.binned([(1, 1), (9, 2), (10, 4), (99, 8)], (10, 50)) == [3, 4, 8]

    async def show():
        app = d.Dashboard()
        text = {}
        async with app.run_test(size=(180, 60)) as pilot:
            await pilot.pause()
            for app.period in range(len(d.PERIODS)):
                app.action_refresh()
            for c in app.query("Static"):
                text[c.id] = f"{c.border_title or ''}\n{c.render()}"
        return text

    g.connect().close()
    empty = asyncio.run(show())
    assert "no limit reading" in empty["c12"] and "no data" in empty["c16"] and "no completed turns" in empty["c19"]

    now = time.time()
    with sqlite3.connect(g.DB) as db:
        turn = "INSERT INTO turns(id,sid,agent,prompt,project,effort,start,seen,finish,outcome) VALUES(?,?,?,?,?,'high',?,?,?,?)"
        db.executemany(turn, [(1, "s1", "", "p1", "/x/small", now - 900, now - 860, now - 860, "Stop"),
                              (2, "s2", "", "p2", "/x/large", now - 800, now - 100, now - 100, "StopFailure"),
                              (3, "s2", "a1", "p2", "/x/large", now - 700, now - 600, now - 600, "SubagentStop")])
        db.executemany("INSERT INTO requests VALUES(?,?,?,'claude-opus-5-6',?,?,?,?)",
                       [("a", 1, now - 890, 0, 0, 0, 250_000), ("b", 2, now - 790, 0, 100_000, 0, 0),
                        ("c", 3, now - 650, 0, 200_000, 0, 0)])  # $2, $2, $4
        db.executemany("INSERT INTO quota VALUES(?,'s','p',?,?)", [(now - 60, 30, now + g.PERIOD / 2)])
        db.executemany("INSERT INTO quota7d VALUES(?,'s','p',?,?)", [(now - 60, 80, now + 3.5 * 86400)])
    db.close()
    seen = asyncio.run(show())
    assert "$8.00" in seen["k4"] and "$4.00/prompt" in seen["k4"]
    assert "50%" in seen["k6"], "subagent share of cost"
    assert "5h 60% · 7d 160%" in seen["k7"] and "⚠ 7d full" in seen["k7"] and "5h full" not in seen["k7"]
    assert "forecast 60% at reset" in seen["c12"] and "—" in seen["c12"], "time before the first reading stays unknown"
    assert seen["c16"].index("x/large") < seen["c16"].index("x/small"), "most expensive first"
    assert "25% from requests above 200K" in seen["c15"]
    assert "median 1m" in seen["c19"] and "50.0% API errors" in seen["c19"]

    def ids(**fields):
        d.on_turn, d.on_req = d.filters(**fields)
        got = [i for i, in d.q("SELECT id FROM trn ORDER BY id")], [k for k, in d.q("SELECT key FROM req ORDER BY key")]
        d.on_turn, d.on_req = "1", "1"
        return got
    every, small = ([1, 2, 3], ["a", "b", "c"]), ([1], ["a"])
    assert ids() == ids(path="/x/") == ids(path="/") == ids(model="claude-opus-5-6") == ids(effort="high") == every
    assert ids(path="/x/small") == ids(keyword="SMA") == ids(project="/x/small") == small
    assert ids(path="/x/sm") == ids(keyword="%") == ids(keyword="it's") == ids(model="other") == ids(path="/x/small", keyword="large") == ([], [])

    async def type_filter():
        app = d.Dashboard()
        card = lambda i: f"{app.query_one(i).border_title or ''}\n{app.query_one(i).render()}"
        async with app.run_test(size=(180, 60)) as pilot:
            await pilot.press("f", *"/x/small", "enter")
            await pilot.pause()
            assert "$2.00" in card("#k4") and "x/large" not in card("#c16")
            assert "x/small" in card("#c11") and "x/large" not in card("#c11") and "no local requests" not in card("#c11")
            assert "5h 60% · 7d 160%" in card("#k7"), "limits are account-wide, whatever the filter"
            await pilot.press(*"kq")
            assert app.query_one("#path").value == "/x/smallkq", "shortcut keys are plain text in a field"
            await pilot.press("escape")
            await pilot.pause()
            assert "$0.00" in card("#k4") and "no data" in card("#c16"), "leaving a field applies it"
            await pilot.press("c")
            await pilot.pause()
            assert "$8.00" in card("#k4")
            app.query_one("#project").value = "/x/large"
            await pilot.pause()
            assert "$6.00" in card("#k4") and "no completed turns" in card("#c19")
            await pilot.press("c")
            await pilot.pause()
            assert "$8.00" in card("#k4")
    asyncio.run(type_filter())
print("ok")
