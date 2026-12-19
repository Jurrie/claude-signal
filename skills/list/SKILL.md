---
name: list
description: List this machine's Claude Code sessions that have a Signal group, live or finished.
disable-model-invocation: true
---

Run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/sig.py list` and show the result: one line per
session group with when it was created, whether it is live or finished, its name and folder.
