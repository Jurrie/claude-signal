#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Signal bridge for Claude Code. One signal-cli daemon owns the bot account; every Claude Code
session gets its own Signal group (keyed on $CLAUDE_CODE_SESSION_ID) and talks only in it.
Personal settings live in ~/.config/claude-signal/config.json (see the README).

  sig.py start [NAME]          start the daemon; create this session's group if it has none
  sig.py stop                  mark this session's group finished (✅ in its name); daemon keeps running
  sig.py poll [--multi]        send a poll: question on the first stdin line, one option per
                               further line; single choice unless --multi. Votes on a --multi
                               poll are held until the voter sends a text or a 👍/✅-like
                               reaction on the poll, then come with it
  sig.py poll-close [TS] [--answer TEXT]
                               close this session's open polls (or the one sent at TS): no more
                               votes; held votes on them are dropped. --answer first replies to
                               the poll (the latest open one without TS) with an answer given
                               outside it, e.g. in the terminal
  sig.py rename NAME           rename this session's group (max 30 chars)
  sig.py list                  list all session groups: live or finished
  sig.py table [WIDTH]         turn a markdown or tab-separated table (stdin) into text for
                               `send`: an ASCII table in a code block if it fits WIDTH
                               (default 36) columns, else one block per row
  sig.py render-diff [FILE]    render a unified diff (FILE or stdin) as coloured PNG pages for
                               the phone; prints their paths, send them with `send -a`
  sig.py shutdown              stop the daemon (all sessions)
  sig.py send [--plain] [-a FILE ...]
                               send a message (text read from stdin) to this session's group;
                               **bold** *italic* ~~strike~~ `mono` ||spoiler|| become Signal
                               styles unless --plain
  sig.py send --status ...     same, and make it this session's status message
  sig.py send --mention ...    same, with an @mention of the user in front (notifies even when
                               the group is muted)
  sig.py send --preview ...    same, with a link preview card for the first URL in the text
                               (fetched here; sent without one if the page gives nothing)
  sig.py send --pin ...        same, and pin it (replacing this session's previous pin)
  sig.py send --reply SNIPPET ...
                               same, as a reply quoting the latest message (anyone's, also the
                               bot's own) whose text contains SNIPPET
  sig.py edit [--plain] [SNIPPET]
                               replace the text of one of the bot's own messages (the latest
                               one containing SNIPPET, else the last one sent) with stdin;
                               Signal shows it as edited
  sig.py unpin                 unpin this session's pinned message
  sig.py status [--plain]      edit the status message to the text on stdin (a new one after
                               10 edits or 23 hours, Signal's limit)
  sig.py typing                show the typing indicator in this session's group (lasts ~15s)
  sig.py wait [SECONDS]        block until the user writes in this session's group; print it,
                               then switch typing on
"""
import contextlib, datetime, fcntl, glob, hashlib, json, os, re, socket, subprocess, sys, time, urllib.parse

CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
                      "claude-signal", "config.json")
SETUP_HELP = f"""claude-signal is not set up yet. Create {CONFIG} with:
  {{
    "signal_cli": "/path/to/signal-cli",
    "user_uuid": "<your own Signal account's UUID>",
    "user_name": "<how to address you, e.g. your first name>"
  }}
See the README for how to link the bot account and find your UUID."""


def load_config():
    try:
        with open(CONFIG) as fh:
            cfg = json.load(fh)
        return cfg["signal_cli"], cfg["user_uuid"], cfg.get("user_name") or "you"
    except (FileNotFoundError, KeyError, json.JSONDecodeError):
        return None, None, None


SIGNAL_CLI, RECIPIENT, USER_NAME = load_config()   # RECIPIENT: the user; others are labelled
RUNTIME = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
SOCK = os.path.join(RUNTIME, "claude-signal.sock")
LOG = os.path.join(RUNTIME, "claude-signal.log")
SPOOL = os.path.join(RUNTIME, "claude-signal-spool")          # one subdir per group, one file per message
AVATAR = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
                      ".claude-plugin", "icon.png")   # group icon: the plugin icon, a robot crab
ATTACHMENTS = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")),
                           "signal-cli", "attachments")  # where signal-cli saves incoming files
STATE = os.path.expanduser("~/.local/state/claude-signal/sessions.json")  # session id -> group
PROJECTS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"),
                        "projects")   # Claude Code's session transcripts: <project>/<session id>.jsonl


# ---------- daemon ----------

def connect():
    s = socket.socket(socket.AF_UNIX)
    s.connect(SOCK)
    return s, s.makefile("r", encoding="utf-8")


def running():
    try:
        connect()[0].close(); return True
    except OSError:
        return False


def start_daemon():
    if running():
        return
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    subprocess.Popen([SIGNAL_CLI, "daemon", "--socket", SOCK, "--receive-mode", "manual"],
                     cwd=os.path.dirname(SIGNAL_CLI), stdin=subprocess.DEVNULL,
                     stdout=open(LOG, "a"), stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(60):
        if running():
            return
        time.sleep(0.5)
    sys.exit(f"signal-cli daemon did not come up, see {LOG}")


def call(method, params, f=None, s=None):
    own = s is None
    if own:
        start_daemon(); s, f = connect()
    rid = str(time.time_ns())
    s.sendall((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode())
    for line in f:
        msg = json.loads(line)
        if msg.get("id") == rid:
            if own: s.close()
            if "error" in msg:
                sys.exit(f"{method} failed: {msg['error']}")
            return msg.get("result")


# ---------- sessions ----------

def session_id():
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not sid:
        sys.exit("CLAUDE_CODE_SESSION_ID is not set; cannot tell which session's group to use")
    return sid


def load_state():
    try:
        with open(STATE) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + f".{os.getpid()}"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, STATE)


@contextlib.contextmanager
def locked(path):
    """An exclusive lock shared by every sig.py process (sessions, hooks, listeners)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def state_txn():
    """Read-modify-write of the session state under the lock; saved when the block ends."""
    with locked(STATE):
        state = load_state()
        yield state
        save_state(state)


def my_group():
    entry = load_state().get(session_id())
    if not entry or not entry.get("active"):
        sys.exit("this session has no active Signal group; run `sig.py start` first")
    return entry["group"]


def spool_dir(group):
    return os.path.join(SPOOL, hashlib.sha256(group.encode()).hexdigest()[:16])


def change_group(params, what):
    """A change to the group itself (name, members, admins), best effort: if the user demoted the
    bot or limited the group settings to admins, say what was refused and go on."""
    try:
        call("updateGroup", params)
        return True
    except SystemExit as e:
        try:
            gone = not bot_in_group(params["groupId"])
        except (SystemExit, KeyError):
            gone = False
        why = ("the bot is no longer in the group" if gone else
               "the bot may no longer be admin, or the group settings only let admins do this")
        print(f"could not {what}: {why}", file=sys.stderr)
        return False


def group_info(group):
    found = call("listGroups", {"groupId": group}) or []
    return found[0] if isinstance(found, list) and found else found if isinstance(found, dict) else {}


def bot_in_group(group):
    """Whether the bot itself is still a member (the user can remove it)."""
    return bool(group_info(group).get("isMember"))


def catch_up(seconds=4):
    """Receive what the server holds for a few seconds, so group changes made while no listener
    ran (the user adding the bot back) are known here. User messages are spooled as usual."""
    s, f = connect()
    s.settimeout(seconds)
    call("subscribeReceive", {}, f, s)
    end = time.time() + seconds
    try:
        for line in f:
            msg = json.loads(line)
            if msg.get("method") == "receive":
                p = msg.get("params", {})
                env = p.get("envelope") or p.get("result", {}).get("envelope") or {}
                spool(env, {e["group"] for e in load_state().values() if e.get("active")})
            if time.time() > end:
                break
    except (socket.timeout, TimeoutError):
        pass
    s.close()


def membership(group):
    """The user's place in a group: "member", "pending" (invited, not yet accepted) or None."""
    info = group_info(group)
    for key, state in (("members", "member"), ("pendingMembers", "pending")):
        if any(m.get("uuid") == RECIPIENT for m in info.get(key) or []):
            return state
    return None


def session_exists(sid):
    return bool(glob.glob(os.path.join(PROJECTS, "*", f"{sid}.jsonl")))


def cleanup():
    """Groups of finished sessions that Claude Code has deleted (cleanupPeriodDays) can never be
    resumed: the bot leaves them and their records go. The user keeps the group and its history."""
    if not os.path.isdir(PROJECTS):
        return                       # can't tell which sessions exist: touch nothing
    with state_txn() as state:
        gone = [k for k, e in state.items() if not e.get("active") and not session_exists(k.split(" ")[0])]
        names = []
        for key in gone:
            entry = state[key]
            if not entry.get("removed"):             # the bot is still in it: leave
                try:
                    call("quitGroup", {"groupId": entry["group"], "delete": True})
                except SystemExit:
                    try:                             # the bot is the only admin: hand it to the user
                        call("quitGroup", {"groupId": entry["group"], "delete": True, "admin": [RECIPIENT]})
                    except SystemExit as e:
                        print(f"could not leave the group {entry['name']!r}: {e}", file=sys.stderr)
                        continue
            del state[key]
            names.append(entry["name"])
    if names:
        print(f"cleaned up {len(names)} group(s) whose Claude Code session no longer exists: "
              + ", ".join(names))


def start(name):
    start_daemon()
    cleanup()
    sid = session_id()
    entry = load_state().get(sid)
    removed = None
    if entry:
        catch_up()          # group changes made while nobody listened: removed, or added back
        if not bot_in_group(entry["group"]):
            removed = entry["name"]
    with state_txn() as state:
        entry = state.get(sid)
        if entry and removed:                       # the bot can't get back in: start a new group
            print(f"the user removed the bot from the old group \"{removed}\": starting a new one")
            name = name or removed.removeprefix(DONE)
            entry.update(active=False, removed=True)
            state[f"{sid} (removed {datetime.datetime.now():%Y%m%d-%H%M%S})"] = entry
            entry = None
        if entry:
            if not entry.get("active"):
                change_group({"groupId": entry["group"], "name": entry["name"]}, "remove the ✅ from the name")
            entry["active"] = True
            entry.pop("ended", None)
            entry.pop("removed", None)          # removed, then added back
            print(f"existing group: {entry['name']}\nuser: {USER_NAME}")
            if membership(entry["group"]) is None:      # they left the group: add them again
                if change_group({"groupId": entry["group"], "member": [RECIPIENT]}, "add the user again"):
                    change_group({"groupId": entry["group"], "admin": [RECIPIENT]}, "make the user admin again")
                print({"member": "added the user to the group again",
                       "pending": "invited the user to the group again: they must accept it on the phone",
                       None: "could not add the user to the group again"}[membership(entry["group"])])
            return
        name = (name or f"Claude · {os.path.basename(os.getcwd())} · {datetime.datetime.now():%d %b %H:%M}")[:30]
        res = call("updateGroup", {"name": name, "member": [RECIPIENT], "admin": [RECIPIENT], "avatar": AVATAR,
                                   "description": f"Claude Code session {sid}\n{os.getcwd()}"})
        state[sid] = {"group": res["groupId"], "name": name, "cwd": os.getcwd(),
                      "created": datetime.datetime.now().isoformat(timespec="seconds"), "active": True}
    print(f"new group: {name}\nuser: {USER_NAME}")


DONE = "✅ "   # name prefix of a finished session's group (live names are at most 30 chars, so it fits in 32)


def finish(sid, note=None):
    """Mark a session's group finished: ✅ in its name, inactive here. The bot stays a member,
    so resuming the session can take the group up again."""
    with state_txn() as state:
        entry = state.get(sid)
        if not entry or not entry.get("active"):
            return False
        try:                # best effort: if the user removed the bot, it can't send or rename
            if note and running():
                record_sent(entry["group"], call("send", {"groupId": entry["group"], "message": note}), note)
            change_group({"groupId": entry["group"], "name": DONE + entry["name"]}, "put ✅ in the name")
        except SystemExit as e:
            print(f"group not marked finished on the phone: {e}", file=sys.stderr)
        entry["active"] = False
        entry["ended"] = datetime.datetime.now().isoformat(timespec="seconds")
    return True


def mark_removed(sid):
    """The bot was kicked: this session's group is finished here (no ✅, the bot can't rename it).
    The record stays, so /signal:start can continue in it if the bot is added back."""
    with state_txn() as state:
        entry = state.get(sid)
        if entry and entry.get("active"):
            entry.update(active=False, removed=True, ended=datetime.datetime.now().isoformat(timespec="seconds"))


def stop():
    finish(session_id())


def rename(name):
    """Give this session's group a new name (the base name: ✅ is added on finish)."""
    name = name.strip()[:30]
    if not name:
        sys.exit("usage: sig.py rename NEW NAME")
    with state_txn() as state:
        entry = state.get(session_id())
        if not entry or not entry.get("active"):
            sys.exit("this session has no active Signal group")
        if not change_group({"groupId": entry["group"], "name": name}, f"rename the group to {name!r}"):
            return
        entry["name"] = name
    print(f"renamed to: {name}")


def list_groups():
    state = load_state()
    if not state:
        print("no session groups")
        return
    for sid, e in sorted(state.items(), key=lambda kv: kv[1].get("created", "")):
        status = "live" if e.get("active") else "bot removed" if e.get("removed") else f"finished {e.get('ended', '')}".strip()
        here = "  ← this session" if sid == os.environ.get("CLAUDE_CODE_SESSION_ID") else ""
        print(f"{e.get('created', '?'):19}  {status:28}  {e['name']}  ({e.get('cwd', '?')}){here}")


def hook_stop():
    """Stop hook: Claude may not end a turn while this session mirrors to Signal and no listener
    runs, or phone messages would go unheard. Blocks once: when the turn already continues because
    of this hook (stop_hook_active), it lets go, so a listener that can't start never loops."""
    try:
        data = json.load(sys.stdin)
        sid = data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        entry = load_state().get(sid)
        if data.get("stop_hook_active") or not entry or not entry.get("active") or listener_pid(sid):
            return
        cmd = f"python3 {os.path.realpath(__file__)} wait"
        print(json.dumps({"decision": "block", "reason":
            f"No Signal listener is running for this session, so phone messages go unheard. Start "
            f"`{cmd}` with run_in_background before ending your turn. If it can't start, say so "
            f"in the terminal and on the phone."}))
    except BaseException:
        pass


def hook_permission():
    """PermissionRequest hook: tell the phone that the terminal is waiting for an approval.
    Notify only: prints nothing and returns no decision, so the normal terminal prompt follows."""
    try:
        data = json.load(sys.stdin)
        sid = data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        entry = load_state().get(sid)
        if not entry or not entry.get("active") or not running():
            return
        tool, inp = data.get("tool_name") or "a tool", data.get("tool_input") or {}
        detail = (inp.get("command") or inp.get("file_path") or inp.get("url") or inp.get("pattern")
                  or inp.get("description") or "") if isinstance(inp, dict) else ""
        detail = short(str(detail), 300)
        text = f"🔐 Waiting for your approval in the terminal: {tool}" + (f"\n`{detail}`" if detail else "")
        plain, styles, mentions = with_mention(*from_markdown(text))
        s, f = connect()
        s.settimeout(10)
        params = {"groupId": entry["group"], "message": plain, "mention": mentions}
        if styles:
            params["textStyle"] = styles
        record_sent(entry["group"], call("send", params, f, s), plain)
        s.close()
    except BaseException:
        pass


def hook_end():
    """SessionEnd hook: the terminal session is over, so mark its group finished. Claude Code
    gives SessionEnd hooks about 1.5 seconds, so the Signal calls run in a detached process."""
    try:
        data = json.load(sys.stdin)
        sid = data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        entry = load_state().get(sid)
        if entry and entry.get("active") and running():
            subprocess.Popen([sys.executable, os.path.realpath(__file__), "finish-session", sid],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except BaseException:
        pass


# ---------- text styles (Signal's bold/italic/… ↔ a markdown subset) ----------

MARKUP = [  # (pattern, Signal style), tried left to right; the content is group 1
    (r"```\n?(.+?)\n?```", "MONOSPACE"),
    (r"`([^`\n]+)`", "MONOSPACE"),
    (r"\*\*(\S(?:.*?\S)?)\*\*", "BOLD"),
    (r"~~(\S(?:.*?\S)?)~~", "STRIKETHROUGH"),
    (r"\|\|(\S(?:.*?\S)?)\|\|", "SPOILER"),
    (r"(?<![\w*])\*(\S(?:[^*\n]*?\S)?)\*(?![\w*])", "ITALIC"),
]
MARK = {"BOLD": "**", "ITALIC": "*", "STRIKETHROUGH": "~~", "SPOILER": "||", "MONOSPACE": "`"}


def u16(s):
    return len(s.encode("utf-16-le")) // 2


def from_markdown(text):
    """Strip the markdown subset from text; return (plain text, signal-cli textStyle list).
    Styles don't nest: whatever is inside a marked span is kept as is."""
    combined = re.compile("|".join(f"(?:{p})" for p, _ in MARKUP), re.S)
    out, styles, pos = [], [], 0
    for m in combined.finditer(text):
        i = next(k for k in range(len(MARKUP)) if m.group(k + 1) is not None)
        out.append(text[pos:m.start()])
        start = u16("".join(out))
        inner = m.group(i + 1)
        out.append(inner)
        styles.append(f"{start}:{u16(inner)}:{MARKUP[i][1]}")
        pos = m.end()
    out.append(text[pos:])
    return "".join(out), styles


def to_markdown(text, styles):
    """Show the styles of an incoming message as markdown (offsets are UTF-16 code units)."""
    if not styles:
        return text
    idx, n = {0: 0}, 0          # UTF-16 offset -> Python index
    for k, ch in enumerate(text):
        n += 2 if ord(ch) > 0xFFFF else 1
        idx[n] = k + 1
    inserts = []
    for s in styles:
        a, b = idx.get(s.get("start", 0)), idx.get(s.get("start", 0) + s.get("length", 0))
        mark = MARK.get(s.get("style"))
        if a is None or b is None or not mark:
            continue
        inserts += [(b, 0, mark), (a, 1, mark)]
    for pos, _, mark in sorted(inserts, reverse=True):
        text = text[:pos] + mark + text[pos:]
    return text


# ---------- receiving ----------

def sent_log(group):
    return os.path.join(spool_dir(group), "sent.jsonl")


def record_sent(group, result, text, quote=None):
    """Remember what was sent at which timestamp, so reactions and quotes can name the message
    (and an edit can keep the quote it was sent with)."""
    ts = (result or {}).get("timestamp")
    if not ts:
        return
    os.makedirs(spool_dir(group), exist_ok=True)
    with open(sent_log(group), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": ts, "text": text, **({"quote": quote} if quote else {})}) + "\n")


def sent_text(group, ts):
    found = None
    try:
        with open(sent_log(group), encoding="utf-8") as fh:
            for line in fh:
                e = json.loads(line)
                if e["ts"] == ts:
                    found = e["text"]
    except FileNotFoundError:
        pass
    return found


def short(text, n=80):
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 1] + "…"


def poll_line(gid, key, data):
    """Describe a poll event; votes are matched to the options of the poll we sent."""
    if isinstance(data, dict):
        ts = data.get("targetSentTimestamp") or data.get("pollTimestamp") or data.get("timestamp")
        poll = sent_poll(gid, ts)
        idx = data.get("optionIndexes") or data.get("options") or data.get("votes")
        if poll and isinstance(idx, list) and all(isinstance(i, int) for i in idx):
            chosen = [poll["options"][i] for i in idx if 0 <= i < len(poll["options"])]
            return f'[poll vote on "{short(poll["question"])}": ' + (", ".join(chosen) or "no option (vote withdrawn)") + "]"
    return f"[{key}: {json.dumps(data, ensure_ascii=False)}]"


def received_from(group, ts):
    return (received_entry(group, ts) or {}).get("from")


def received_text(group, ts):
    return (received_entry(group, ts) or {}).get("text")


def received_entry(group, ts):
    try:
        with open(os.path.join(spool_dir(group), "received.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                e = json.loads(line)
                if e["ts"] == ts:
                    return e
    except FileNotFoundError:
        pass
    return None


def message_ref(gid, author, ts, source, text=None):
    """Name a message that someone quotes, reacts to or pins, as seen by the bot: 'your message "…"'
    (the bot's), 'their own message "…"' (the sender's), "<user>'s message", 'another member's message'."""
    if author == source:
        who, text = "their own message", text or received_text(gid, ts)
    elif author == RECIPIENT:
        who, text = f"{USER_NAME}'s message", text or received_text(gid, ts)
    else:
        mine = sent_text(gid, ts)
        if mine is not None or not author or author == own_aci():
            who, text = "your message", text or mine
        else:
            who, text = "another member's message", text or received_text(gid, ts)
    return f'{who} "{short(text)}"' if text else f"{who} (text unknown)"


def pin_line(gid, key, data, source):
    """Describe pinning or unpinning a message (exact format learned from a real event)."""
    if isinstance(data, dict):
        ts = data.get("targetSentTimestamp") or data.get("targetTimestamp") or data.get("timestamp")
        author = data.get("targetAuthorUuid") or data.get("targetAuthor")
        verb = "unpinned" if "unpin" in key.lower() else "pinned"
        if ts:
            return f"[{verb} {message_ref(gid, author, ts, source)}]"
    return f"[{key}: {json.dumps(data, ensure_ascii=False)}]"


def sender_label(env, gid):
    """'Bob (admin)' or 'Bob (member)' for someone other than the user, by the group's admin list
    in Signal right now. The profile name is the sender's own choice: strip what could fake a label."""
    name = re.sub(r"[\[\]()\n\r]", "", env.get("sourceName") or env.get("sourceNumber") or "")
    name = short(name, 40) or "someone"
    admins = {a.get("uuid") for a in group_info(gid).get("admins") or []}
    return f"{name} ({'admin' if env.get('sourceUuid') in admins else 'member'})"


def sent_poll(group, ts):
    try:
        with open(sent_log(group), encoding="utf-8") as fh:
            for line in fh:
                e = json.loads(line)
                if e["ts"] == ts and "poll" in e:
                    return e["poll"]
    except FileNotFoundError:
        pass
    return None


def poll(lines, multi):
    """Send a poll: first line is the question, every further line an option."""
    lines = [l.strip() for l in lines if l.strip()]
    if len(lines) < 3:
        sys.exit("give a question and at least two options, one per line")
    group, q, opts = my_group(), lines[0], lines[1:]
    res = call("sendPollCreate", {"groupId": group, "question": q, "option": opts, "noMulti": not multi})
    ts = (res or {}).get("timestamp")
    if ts:
        os.makedirs(spool_dir(group), exist_ok=True)
        with open(sent_log(group), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": ts, "text": "📊 " + q,
                                 "poll": {"question": q, "options": opts, "multi": multi}}) + "\n")
        with state_txn() as state:
            state[session_id()].setdefault("polls", []).append(ts)
    print(f"poll sent (timestamp {ts})")
    if multi:       # ticks are held until a text or a 👍 on the poll: ask for one
        send("Tick everything that applies, then send me a message or 👍 the poll when you're done.")


def held_dir(group):
    return os.path.join(spool_dir(group), "held")


def hold_vote(group, poll_ts, voter, line):
    """Keep the latest vote of one voter on a multiple-choice poll, without waking the listener."""
    os.makedirs(held_dir(group), exist_ok=True)
    path = os.path.join(held_dir(group), f"{poll_ts}-{voter}.txt")
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(line)
    os.replace(path + ".tmp", path)


DONE_REACTIONS = {"👍", "👌", "✅", "✔", "☑", "🆗"}    # on a poll: "I'm done voting"


def is_done_reaction(emoji):
    """A positive 'done' emoji, with any skin tone or variation selector."""
    return re.sub("[\U0001F3FB-\U0001F3FF\uFE0F]", "", emoji or "") in DONE_REACTIONS


def release_votes(group, voter, poll_ts="*"):
    """The voter sent a text (or a 'done' reaction on the poll): their held votes come out now,
    oldest poll first."""
    out = []
    for p in sorted(glob.glob(os.path.join(held_dir(group), f"{poll_ts}-{voter}.txt"))):
        with contextlib.suppress(OSError):
            with open(p, encoding="utf-8") as fh:
                out.append(fh.read())
            os.unlink(p)
    return out


def poll_close(ts=None, answer=None):
    """Close this session's open polls (or one): Signal shows them ended, nobody can vote. With an
    answer (given outside the poll), first reply to the poll with it, so the phone shows it there;
    without TS that is the latest open poll."""
    group = my_group()
    with state_txn() as state:
        entry = state[session_id()]
        open_polls = entry.get("polls", [])
        targets = [ts] if ts else open_polls[-1:] if answer else list(open_polls)
        for t in targets:
            if answer:
                q = (sent_poll(group, t) or {}).get("question") or ""
                text = f"🗳️ Answered outside the poll: {answer}"
                try:
                    quote = {"quoteTimestamp": t, "quoteAuthor": own_aci(), "quoteMessage": q}
                    res = call("send", {"groupId": group, "message": text, **quote})
                    record_sent(group, res, text, quote)
                except SystemExit as e:
                    print(f"could not send the answer: {e}", file=sys.stderr)
            try:
                call("sendPollTerminate", {"groupId": group, "pollTimestamp": t})
            except SystemExit as e:
                print(f"could not close the poll sent at {t}: {e}", file=sys.stderr)
                continue
            for p in glob.glob(os.path.join(held_dir(group), f"{t}-*.txt")):
                with contextlib.suppress(OSError):
                    os.unlink(p)
            if t in open_polls:
                open_polls.remove(t)
            print(f'closed: "{short((sent_poll(group, t) or {}).get("question") or str(t))}"')
        if not targets:
            print("no open polls")


def spool(env, groups):
    """Store a message (text and attachment paths) for whichever active session's group it was
    written in; return that group. Messages from others than the user come labelled and indented."""
    dm = env.get("dataMessage") or {}
    gid = (dm.get("groupInfo") or {}).get("groupId")
    source = env.get("sourceUuid")
    if not source or gid not in groups:
        return None
    lines = []
    q = dm.get("quote")
    if q:
        lines.append(f"[replying to {message_ref(gid, q.get('authorUuid'), q.get('id'), source, q.get('text'))}]")
    if dm.get("message"):
        lines.append(to_markdown(dm["message"], dm.get("textStyles")))
    for a in dm.get("attachments") or []:
        path = os.path.join(ATTACHMENTS, a["id"]) if a.get("id") else None
        desc = ", ".join(x for x in (a.get("contentType"), a.get("filename")) if x)
        if path and os.path.exists(path):
            lines.append(f"[attachment: {path} ({desc})]")
        else:
            lines.append(f"[attachment not downloaded ({desc})]")
    for k in sorted(dm):
        if "poll" in k.lower() and dm[k]:
            line, d = poll_line(gid, k, dm[k]), dm[k]
            pts = (d.get("targetSentTimestamp") or d.get("pollTimestamp") or d.get("timestamp")) if isinstance(d, dict) else None
            if pts and (sent_poll(gid, pts) or {}).get("multi"):
                hold_vote(gid, pts, source, line)       # comes out with this voter's next text
            else:
                lines.append(line)
        elif re.fullmatch(r"(un)?pin\w*", k, re.I) and dm[k]:   # not groupInfo (grou-pIn-fo)
            lines.append(pin_line(gid, k, dm[k], source))
    r = dm.get("reaction")
    if r:
        verb = "removed reaction" if r.get("isRemove") else "reaction"
        what = message_ref(gid, r.get("targetAuthorUuid"), r.get("targetSentTimestamp"), source)
        if not r.get("isRemove") and is_done_reaction(r.get("emoji")) and r.get("targetSentTimestamp"):
            lines += release_votes(gid, source, r["targetSentTimestamp"])    # done voting on this poll
        lines.append(f"[{verb} {r.get('emoji')} to {what}]")
    if dm.get("message"):
        lines = release_votes(gid, source) + lines
    info = dm.get("groupInfo") or {}
    if not lines and info.get("type") == "UPDATE":
        # only an admin can remove the bot, so any removal stops; leaving only counts from the user
        if not bot_in_group(gid):
            who = "you" if source == RECIPIENT else sender_label(env, gid).rsplit(" (", 1)[0]
            return store(env, gid, dm, f"[{who} removed me from the group]")
        if source == RECIPIENT and membership(gid) is None:
            lines.append("[you left the group]")
    text = "\n".join(lines)
    if not text:
        return None
    if source != RECIPIENT:
        text = f"[{sender_label(env, gid)}]\n" + "\n".join("│ " + l for l in text.split("\n"))
    return store(env, gid, dm, text)


def store(env, gid, dm, text):
    os.makedirs(spool_dir(gid), exist_ok=True)
    if dm.get("message") and env.get("timestamp"):
        with open(os.path.join(spool_dir(gid), "received.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": env["timestamp"], "text": dm["message"],
                                 "from": env.get("sourceUuid")}) + "\n")
    d = spool_dir(gid)
    base = os.path.join(d, f"{env.get('timestamp') or time.time_ns():020d}")  # duplicates share a name
    with locked(base[:-20] + "spool"):
        if os.path.exists(base + ".done"):     # another listener got it first and it was handled
            return None
        tmp = f"{base}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, base + ".txt")
    return gid


def take(group):
    """Pop this group's spooled messages, oldest first; also return their timestamps. A taken
    message stays behind as <ts>.done, so a slower listener can't spool it a second time."""
    d = spool_dir(group)
    texts, stamps = [], []
    os.makedirs(d, exist_ok=True)
    with locked(os.path.join(d, "spool")):
        for p in sorted(glob.glob(os.path.join(d, "*.txt"))):
            try:
                with open(p, encoding="utf-8") as fh:
                    texts.append(fh.read())
                os.replace(p, p[:-4] + ".done")
                stamps.append(int(os.path.basename(p)[:-4]))
            except (FileNotFoundError, ValueError):
                pass
        for p in glob.glob(os.path.join(d, "*.done")):     # older than two days: no echo comes now
            with contextlib.suppress(OSError):
                if time.time() - os.path.getmtime(p) > 2 * 86400:
                    os.unlink(p)
    return texts, stamps


LISTENERS = os.path.join(RUNTIME, "claude-signal-listeners")   # <session id>.pid while `wait` runs


def listener_pid(sid):
    """The pid of this session's running `sig.py wait`, or None (also for a stale pid file)."""
    try:
        with open(os.path.join(LISTENERS, f"{sid}.pid")) as fh:
            pid = int(fh.read().strip())
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            argv = fh.read().split(b"\0")
    except (OSError, ValueError):
        return None
    if any(a.endswith(b"sig.py") for a in argv) and b"wait" in argv:
        return pid
    return None


def wait(timeout):
    group = my_group()
    sid = session_id()
    other = listener_pid(sid)
    if other and other != os.getpid():
        print(f"a listener is already running for this session (pid {other}): not starting another")
        return
    os.makedirs(LISTENERS, exist_ok=True)
    pidfile = os.path.join(LISTENERS, f"{sid}.pid")
    with open(pidfile, "w") as fh:
        fh.write(str(os.getpid()))
    try:
        listen(group, timeout)
    finally:
        try:
            with open(pidfile) as fh:
                if fh.read().strip() == str(os.getpid()):
                    os.remove(pidfile)
        except OSError:
            pass


def listen(group, timeout):
    texts, stamps = take(group)
    if not texts:
        start_daemon(); s, f = connect()
        s.settimeout(timeout)
        call("subscribeReceive", {}, f, s)
        try:
            for line in f:
                msg = json.loads(line)
                if msg.get("method") != "receive":
                    continue
                p = msg.get("params", {})
                env = p.get("envelope") or p.get("result", {}).get("envelope") or {}
                groups = {e["group"] for e in load_state().values() if e.get("active")}
                if spool(env, groups) == group:
                    break
        except (socket.timeout, TimeoutError):
            pass
        s.close()
        texts, stamps = take(group)
    if not texts:
        print("(no message, timed out)")
        return
    # The messages are out of the spool now: print them before anything that could fail.
    print("\n\n".join(texts), flush=True)
    if any(re.search(r"(?m)^\[[^\n]* removed me from the group\]$", x) for x in texts):
        mark_removed(session_id())
        return                                  # no receipts or typing: the bot is out
    # "read" ticks and the typing indicator are best effort
    senders = {}
    for ts in stamps:
        senders.setdefault(received_from(group, ts) or RECIPIENT, []).append(ts)
    calls = [("sendReceipt", {"recipient": who, "targetTimestamp": ts, "type": "read"}) for who, ts in senders.items()]
    for method, params in calls + [("sendTyping", {"groupId": group})]:
        try:
            call(method, params)
        except SystemExit:
            pass


def hook_prompt():
    """UserPromptSubmit hook: mirror what the user typed in the terminal to this session's group.
    Silent and never failing: hook stdout would land in Claude's context, a non-zero exit could
    block the prompt."""
    try:
        data = json.load(sys.stdin)
        entry = load_state().get(data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
        prompt = (data.get("prompt") or "").strip()
        # Claude Code also delivers its own events as prompts: a background task finishing, a
        # subagent's report, reminders. They come wrapped in a tag (<task-notification>,
        # <agent-message from=…>, <system-reminder>, …: hyphenated, each tag on its own line)
        # and are not something the user typed.
        prompt = re.sub(r"(?ms)^<([a-z]+-[a-z-]+)\b[^>\n]*>$.*?^</\1>$", "", prompt).strip()
        if not entry or not entry.get("active") or not prompt or not running():
            return
        s, f = connect()
        s.settimeout(10)
        text = f"💻 {prompt}"
        record_sent(entry["group"], call("send", {"groupId": entry["group"], "message": text}, f, s), text)
        s.close()
    except BaseException:
        pass


def link_preview(text):
    """Fetch a preview (og:title / og:description / og:image) for the first URL in text.
    Returns send() params, or {} if there's no URL or the page gives nothing usable."""
    import html, urllib.request
    m = re.search(r"https?://[^\s<>()\[\]]+[^\s<>()\[\].,;:!?'\"]", text)
    if not m:
        return {}
    url = m.group(0)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (link preview)"})
        with urllib.request.urlopen(req, timeout=6) as r:
            if "html" not in r.headers.get("Content-Type", ""):
                return {}
            page = r.read(512 * 1024).decode(r.headers.get_content_charset() or "utf-8", "replace")
    except Exception:
        return {}

    def meta(*names):
        for n in names:
            for pat in (rf'<meta[^>]+(?:property|name)=["\']{n}["\'][^>]*content=["\']([^"\']*)',
                        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']{n}["\']'):
                found = re.search(pat, page, re.I)
                if found and found.group(1).strip():
                    return html.unescape(found.group(1).strip())
        return None

    title = meta("og:title", "twitter:title")
    if not title:
        found = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
        title = html.unescape(" ".join(found.group(1).split())) if found else None
    if not title:
        return {}
    params = {"previewUrl": url, "previewTitle": title[:200]}
    desc = meta("og:description", "twitter:description", "description")
    if desc:
        params["previewDescription"] = desc[:300]
    img = meta("og:image", "twitter:image")
    if img:
        try:
            img = urllib.parse.urljoin(url, img)
            req = urllib.request.Request(img, headers={"User-Agent": "Mozilla/5.0 (link preview)"})
            with urllib.request.urlopen(req, timeout=6) as r:
                if r.headers.get("Content-Type", "").startswith("image/"):
                    ext = r.headers["Content-Type"].split("/")[1].split(";")[0]
                    path = os.path.join(RUNTIME, f"claude-signal-preview-{os.getpid()}.{ext}")
                    with open(path, "wb") as fh:
                        fh.write(r.read(5 * 1024 * 1024))
                    params["previewImage"] = path
        except Exception:
            pass
    return params


MAX_EDITS = 10   # Signal allows a message to be edited at most 10 times, within 24 hours


MENTION_MARK = "\ufffc"   # placeholder Signal replaces with the mentioned person's name


def with_mention(text, styles):
    """Put an @mention of the user in front: it notifies them even in a muted group."""
    shift = 2   # the placeholder plus a space, in UTF-16 units
    moved = []
    for s in styles:
        start, length, style = s.split(":")
        moved.append(f"{int(start) + shift}:{length}:{style}")
    return MENTION_MARK + " " + text, moved, [f"0:1:{RECIPIENT}"]


def find_quote(group, snippet, own_only=False):
    """The message in this group, received or sent, that best matches snippet (case and spacing
    ignored): one that is the snippet, else one that starts with it (after a leading emoji like
    📊), else one that contains it; a tie goes to their messages over the bot's own (which may
    repeat their words), then to the latest. Its quote fields, or None."""
    def norm(s):
        return " ".join(s.split()).lower()
    want, best = norm(snippet), None
    sources = [(sent_log(group), True)]
    if not own_only:
        sources.insert(0, (os.path.join(spool_dir(group), "received.jsonl"), False))
    for path, own in sources:
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    e = json.loads(line)
                    if own_only and "poll" in e:
                        continue            # a poll can't be edited
                    text = norm(e.get("text") or "")
                    bare = re.sub(r"^[^\w`\"'(]+", "", text)
                    rank = 3 if want in (text, bare) else 2 if bare.startswith(want) else 1 if want in text else 0
                    if rank and (not best or (rank, not own, e["ts"]) > (best[2], not best[1], best[0]["ts"])):
                        best = (e, own, rank)
        except FileNotFoundError:
            pass
    if not best:
        return None
    e, own, _ = best
    return {"quoteTimestamp": e["ts"], "quoteAuthor": own_aci() if own else e.get("from") or RECIPIENT,
            "quoteMessage": e["text"]}


def send(raw, files=(), plain=False, status=False, edit_ts=None, mention=False, preview=False, reply=None,
         quote=None):
    """Send (or, with edit_ts, edit) a message in this session's group; return its timestamp.
    reply: quote the latest message whose text contains this snippet."""
    group = my_group()
    quote = find_quote(group, reply) if reply else quote
    if reply and not quote:
        sys.exit(f'not sent: no message in this group contains "{reply}"; give a snippet of its text')
    if quote and reply:
        print(f'quoting: "{short(quote["quoteMessage"])}"')
    text, styles = (raw, []) if plain else from_markdown(raw)
    mentions = []
    if mention:
        text, styles, mentions = with_mention(text, styles)
    params = {"groupId": group, "message": text}
    if mentions:
        params["mention"] = mentions
    if styles:
        params["textStyle"] = styles
    if files:
        params["attachments"] = [os.path.abspath(x) for x in files]
    if preview and not edit_ts:
        params.update(link_preview(text))
    if edit_ts:
        params["editTimestamp"] = edit_ts
    if quote:
        params.update(quote)
    res = call("send", params) or {}
    ts = edit_ts or res.get("timestamp")
    record_sent(group, {"timestamp": ts}, text, quote)
    if status and ts:
        with state_txn() as state:
            state[session_id()]["status"] = {"ts": ts, "edits": 0, "sent": time.time()}
    if not edit_ts and "results" in res and not res["results"]:
        print("sent, but it reached nobody: the user is no longer in the group. Tell them in the "
              "terminal; /signal:start adds them again")
    else:
        print("edited" if edit_ts else "sent")
    return ts


def edit(raw, snippet=None, plain=False):
    """Correct one of the bot's own messages in place: the one matching snippet, else the last
    one sent. Signal marks it edited and keeps the earlier version viewable."""
    group = my_group()
    if snippet:
        q = find_quote(group, snippet, own_only=True)
        if not q:
            sys.exit(f'not edited: none of your messages contains "{snippet}"')
        ts, old = q["quoteTimestamp"], q["quoteMessage"]
    else:
        last = None
        try:
            with open(sent_log(group), encoding="utf-8") as fh:
                for line in fh:
                    e = json.loads(line)
                    if "poll" not in e and (not last or e["ts"] >= last["ts"]):
                        last = e
        except FileNotFoundError:
            pass
        if not last:
            sys.exit("not edited: you sent nothing in this group yet")
        ts, old = last["ts"], last["text"]
    print(f'editing: "{short(old)}"')
    send(raw, plain=plain, edit_ts=ts, quote=sent_quote(group, ts))


def sent_quote(group, ts):
    """The quote a message of ours was sent with (the latest record of it), or None."""
    found = None
    with contextlib.suppress(FileNotFoundError):
        with open(sent_log(group), encoding="utf-8") as fh:
            for line in fh:
                e = json.loads(line)
                if e["ts"] == ts:
                    found = e.get("quote")
    return found


def status_update(raw, plain=False):
    """Edit this session's status message; start a new one if there is none or it can't be edited."""
    st = load_state().get(session_id(), {}).get("status")
    if not st or st["edits"] >= MAX_EDITS or time.time() - st["sent"] > 23 * 3600:
        send(raw, plain=plain, status=True)
        return
    send(raw, plain=plain, edit_ts=st["ts"])
    with state_txn() as state:
        state[session_id()]["status"]["edits"] += 1


def own_aci():
    """The bot account's own UUID (needed to pin its own messages)."""
    accounts = call("listAccounts", {}) or []
    return accounts[0]["aci"] if accounts else None


def pin(ts):
    """Pin message ts (one of ours) in this session's group, unpinning the previous pin."""
    group, me = my_group(), own_aci()
    with state_txn() as state:
        entry = state[session_id()]
        if entry.get("pinned") and entry["pinned"] != ts:
            try:
                call("sendUnpinMessage", {"groupId": group, "targetAuthor": me, "targetTimestamp": entry["pinned"]})
            except SystemExit:
                pass   # already unpinned on the phone
        # without pinDuration signal-cli 0.14 fails with a NullPointerException; -1 = no time limit
        call("sendPinMessage", {"groupId": group, "targetAuthor": me, "targetTimestamp": ts, "pinDuration": -1})
        entry["pinned"] = ts


def unpin():
    group, me = my_group(), own_aci()
    with state_txn() as state:
        entry = state.get(session_id()) or {}
        if entry.get("pinned"):
            call("sendUnpinMessage", {"groupId": group, "targetAuthor": me, "targetTimestamp": entry["pinned"]})
            entry.pop("pinned")


def main():
    cmd, args = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if not RECIPIENT and cmd not in ("table", "render-diff", ""):
        if cmd.startswith("hook-"):
            return                       # not set up: hooks do nothing, silently
        sys.exit(SETUP_HELP)
    if cmd == "start":
        start(" ".join(args).strip())
    elif cmd == "stop":
        stop()
    elif cmd == "shutdown":
        subprocess.run(["pkill", "-f", f"signal-cli daemon --socket {SOCK}"])
    elif cmd == "send":
        reply = None
        if "--reply" in args:
            i = args.index("--reply")
            reply = args[i + 1] if i + 1 < len(args) else sys.exit("--reply needs a snippet of the message's text")
            del args[i:i + 2]
        ts = send(sys.stdin.read().strip(), [a for a in args if not a.startswith("-")],
                  plain="--plain" in args, status="--status" in args, mention="--mention" in args,
                  preview="--preview" in args, reply=reply)
        if "--pin" in args and ts:
            pin(ts)
    elif cmd == "edit":
        edit(sys.stdin.read().strip(), " ".join(a for a in args if a != "--plain") or None,
             plain="--plain" in args)
    elif cmd == "unpin":
        unpin()
    elif cmd == "status":
        status_update(sys.stdin.read().strip(), plain="--plain" in args)
    elif cmd == "typing":
        call("sendTyping", {"groupId": my_group()})
    elif cmd == "wait":
        wait(float(args[0]) if args else 3000)
    elif cmd == "hook-prompt":
        hook_prompt()
    elif cmd == "render-diff":
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        from render import render_diff
        src = open(args[0], encoding="utf-8", errors="replace").read() if args else sys.stdin.read()
        print("\n".join(render_diff(src, os.path.join(RUNTIME, "claude-signal-render"))))
    elif cmd == "table":
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        from render import box_table, list_table
        src = sys.stdin.read()
        width = int(args[0]) if args else 36
        box = box_table(src, width)
        print(f"```\n{box}\n```" if box else list_table(src))
    elif cmd == "hook-stop":
        hook_stop()
    elif cmd == "hook-permission":
        hook_permission()
    elif cmd == "hook-end":
        hook_end()
    elif cmd == "finish-session":
        finish(args[0], "🔚 The terminal session has ended.")
    elif cmd == "poll":
        poll(sys.stdin.read().splitlines(), "--multi" in args)
    elif cmd == "poll-close":
        answer = " ".join(args[args.index("--answer") + 1:]) if "--answer" in args else None
        num = [a for a in args[:args.index("--answer")] if "--answer" in args] if answer else args
        poll_close(int(num[0]) if num else None, answer)
    elif cmd == "rename":
        rename(" ".join(args))
    elif cmd == "list":
        list_groups()
    else:
        sys.exit(__doc__)


main()
