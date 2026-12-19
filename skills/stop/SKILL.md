---
name: stop
description: Stop mirroring this Claude Code session to Signal.
disable-model-invocation: true
---

Stop mirroring this session to Signal (`SIG` is `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/sig.py`):

1. Send a short goodbye: `SIG send <<'EOF'` … `EOF`.
2. Stop your background `SIG wait` task (TaskStop with its task ID).
3. `SIG stop`. The group gets ✅ in its name; the bot stays in it, so resuming this session and
   running `/signal:start` takes it up again.
4. Confirm in the terminal. From here on use only the terminal.

`SIG shutdown` stops the shared signal-cli daemon for every session: only when the user asks
for exactly that.
