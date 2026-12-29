---
description: Set up the XHigh Guard status line and dashboard
disable-model-invocation: true
allowed-tools: Bash(python3:*)
---

Setup output:

!`python3 "${CLAUDE_PLUGIN_ROOT}/xhigh_guard.py" statusline 2>&1`

Report the result briefly. If it succeeded, tell the user to restart Claude Code, and to run `python3` with the printed Dashboard path in a separate terminal to open the dashboard (it needs `pip install textual rich`). If it failed, show the error and do not edit settings yourself.
