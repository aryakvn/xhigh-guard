"""Run with: python3 test_install.py"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parent

with tempfile.TemporaryDirectory() as tmp:
    root, home = Path(tmp), Path(tmp) / "xhigh-guard"
    env = {**os.environ, "CLAUDE_CONFIG_DIR": tmp}
    original = {"statusLine": {"type": "command", "command": "echo hi"}}
    (root / "settings.json").write_text(json.dumps(original))

    def run(mode, event=None):
        data = json.dumps(dict(hook_event_name=event, session_id="s", cwd=tmp)) if event else ""
        return subprocess.run([sys.executable, str(REPO / "xhigh_guard.py"), mode], input=data,
                              env=env, check=True, capture_output=True, text=True).stdout

    def settings():
        return json.loads((root / "settings.json").read_text())

    def turns():
        return run("export").count("\n") - 1

    run("install")
    assert "Stop" in settings()["hooks"]
    assert (home / "dashboard.py").read_bytes() == (REPO / "dashboard.py").read_bytes()
    run("hook", "UserPromptSubmit")
    assert turns() == 0, "plugin hook must stay quiet while manual hooks are registered"

    run("statusline")
    assert "hooks" not in settings() and "xhigh_guard.py" in settings()["statusLine"]["command"]
    run("hook", "UserPromptSubmit")
    assert turns() == 1

    env["CLAUDE_CODE_SESSION_ID"] = "s"
    db = sqlite3.connect(home / "usage.sqlite3")
    main, start = db.execute("SELECT id,start FROM turns").fetchone()
    agent = db.execute("INSERT INTO turns(sid,agent,start,seen,effort,outcome) VALUES('s','a',?,?,'high','running')",
                       (start + 1, start + 1)).lastrowid
    db.execute("INSERT INTO requests VALUES('m',?,?,'opus',10,20,300,40)", (main, start + 1))
    db.execute("INSERT INTO requests VALUES('n',?,?,'haiku',1,2,3,4)", (agent, start + 2))
    db.commit()
    db.close()
    data = json.loads(run("session"))
    assert len(data["turns"]) == 1 and data["turns"][0]["output"] == 22, "subagent tokens join their prompt"
    assert data["context"] == [350] and [m["model"] for m in data["models"]] == ["opus", "haiku"]

    (home / "dashboard.py").write_text("stale")
    run("hook", "SessionStart")
    assert (home / "dashboard.py").read_bytes() == (REPO / "dashboard.py").read_bytes()

    run("uninstall")
    assert settings() == original
print("ok")
