# Signal for Claude Code

Talk to a Claude Code session from your phone. `/signal:start` mirrors the conversation to a
Signal group of its own: you can answer from the terminal or from Signal, whichever is closer,
and both keep the full history.

- **One group per session**, with a robot crab icon. The first message is a summary of the session so
  far. When the session ends, the group gets ✅ in its name.
- **Everything you'd expect from a chat:** send images, swipe-reply to a message, react with
  👍 to answer a question, vote in polls Claude sends, pin what matters.
- **Phone-friendly output:** real bold and monospace, tables that line up, long logs as a text
  file, diffs as coloured images (only when you ask), link previews.
- **Quiet by default:** a status message that updates in place during long work, and @mentions
  only when Claude needs you, so you can mute the groups.
- **Hooks** mirror what you type in the terminal (💻) and tell your phone when the terminal waits
  for an approval (🔐).

It uses [signal-cli](https://github.com/AsamK/signal-cli), linked to a separate Signal account
for the bot. This is an unofficial project, not affiliated with Signal.

## Requirements

- Linux (macOS should mostly work, but `render-diff` expects Linux font paths)
- Python 3.9 or later, standard library only. Most Linux distributions ship it already.
- Optional, for diffs as coloured images: [Pillow](https://pypi.org/project/pillow/) and the
  DejaVu Sans Mono and Noto Color Emoji fonts (Debian/Ubuntu:
  `sudo apt install python3-pil fonts-dejavu-core fonts-noto-color-emoji`). Without them,
  Claude sends diffs as a text file.
- [signal-cli](https://github.com/AsamK/signal-cli/releases) 0.14 or later
- A separate Signal account for the bot, **not** your own account: Claude talks to you from it

## Setup

### 1. Create the bot account and link signal-cli to it

1. Create a new Signal account for the bot in the Signal app on your phone, and give it a
   profile name such as *Claude*.
2. Link signal-cli to it as a linked device, the way Signal Desktop is linked:

   ```bash
   signal-cli link -n "Claude Code"
   ```

   It prints a `sgnl://linkdevice?…` link. Turn it into a QR code (for example with
   `qrencode -t ansiutf8 '<link>'`) and scan it in the bot account's Signal app under
   *Settings → Linked devices*.

#### Optional: make signal-cli the primary device

As a linked device, signal-cli stops working when the phone with the bot account stays offline
for 30 days: Signal then unlinks it. To drop that dependency, move the bot account to signal-cli
with the account's ACI and its Signal Recovery Key:

```bash
signal-cli -a <ACI> register --recovery-key <RECOVERY_KEY>
signal-cli -a <ACI> updateProfile --given-name Claude --avatar .claude-plugin/icon.png
```

The phone app then loses the bot account. The second command is needed: the account comes back
without a profile, and without one signal-cli can't create groups (its log says *Cannot create a
V2 group as self does not have a versioned profile*). Run it from this repository's folder, so the
icon path resolves.

Keep the ACI and the recovery key somewhere safe, such as a password manager: with them you can
recover the account if this machine's signal-cli data is lost.

The plugin runs `signal-cli daemon` for this one account; keep it the only account in signal-cli.

### 2. Find your own Signal UUID

From your own Signal account, send any message to the bot account. Then:

```bash
signal-cli receive
```

The output shows `Envelope from: … <your UUID> …`. Only messages from this UUID reach Claude.

### 3. Write the config

`~/.config/claude-signal/config.json`:

```json
{
  "signal_cli": "/path/to/signal-cli",
  "user_uuid": "your-uuid-from-step-2",
  "user_name": "Your first name"
}
```

### 4. Install the plugin

In Claude Code:

```
/plugin marketplace add Jurrie/claude-signal
/plugin install signal@claude-signal
```

Then `/reload-plugins` or start a new session.

## Use

| Command | What it does |
|---------|--------------|
| `/signal:start [group name]` | Mirror this session to a new Signal group (or its old group, when resumed) |
| `/signal:stop` | Stop mirroring; the group gets ✅ |
| `/signal:list` | List all session groups, live or finished |

Tip: mute the Claude groups on your phone and keep *Mentions* on *Always notify*. Claude
mentions you only when it needs you.

From the phone, the group itself works as a switch:

- If you leave the group, Claude stops mirroring. `/signal:start` adds you back to the same group.
- If you kick the bot out of the group, Claude stops mirroring too, and `/signal:start` starts a
  new group. Unless you add the bot back first, in which case `/signal:start` continues in the
  old group.
- If you take admin rights from the bot and limit editing the group to admins, mirroring goes
  on; Claude just can't rename the group or mark it ✅ when you stop.

You can add other people to a session's group. Admins of the group count as you: Claude takes
their instructions like yours, so make someone admin only if you'd trust them at your terminal.
Keep in mind that in Signal any admin can make others admin too. Other members can talk with
Claude, but it only reads and answers them, and takes no instructions from them. If any admin
kicks the bot, mirroring stops; others leaving changes nothing.

Groups clean up after themselves. When Claude Code deletes an old session (after
`cleanupPeriodDays`, 30 days by default), that session can't be resumed, so the next
`/signal:start` makes the bot leave its group and drops it from `/signal:list`. The group and its
history stay on your phone, with only you in it; delete it there when you like.

## How it works

`scripts/sig.py` talks to one shared `signal-cli daemon` over a Unix socket. Each session's
group is recorded in `~/.local/state/claude-signal/sessions.json`. Incoming messages are routed to
the right session through a small spool in `$XDG_RUNTIME_DIR`, so several sessions can listen at
once. Four hooks (`hooks/hooks.json`) handle what Claude itself can't see or might forget: your
terminal input, approval prompts, the end of a session, and a check at the end of every turn that
a listener for your phone messages is running. In sessions without `/signal:start` they do
nothing.

## Privacy

Messages go through Signal's servers, end-to-end encrypted, between your phone and the bot
account on your machine. Whatever Claude sends to the group (code, logs, file contents) is on
your phone afterwards. Link previews are fetched from your machine.

## License

GPL-3.0-or-later: see [LICENSE](LICENSE).
