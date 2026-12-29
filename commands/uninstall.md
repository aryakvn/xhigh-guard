---
description: Restore the previous status line before removing the XHigh Guard plugin
disable-model-invocation: true
allowed-tools: Bash(python3:*)
---

Uninstall output:

!`python3 "${CLAUDE_PLUGIN_ROOT}/xhigh_guard.py" uninstall 2>&1`

Report the result briefly. If it succeeded, tell the user to run `/plugin uninstall xhigh-guard@xhigh-guard` and restart Claude Code. If it failed, show the error and do not edit settings yourself.
