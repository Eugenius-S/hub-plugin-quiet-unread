#!/usr/bin/env python3
"""quiet-unread — the process of the plugin: a result that comes after the owner's task broke off goes to Telegram too.

The page lights such a result up (main.js, afterStopped): the owner's task of a session went `stopped` (a spend limit, a
crash, a stop), and the session answered later anyway. The core counts that answer to nobody (no `owner_reply`), so the
Telegram bot does not send it: the owner sees it only on the page. This process sends it as a notice (owner.notify), once.

How: it reads the tail of journal.jsonl (raw lines; only `turn.result` lines are parsed). A result that can matter (no
error, at least MIN_TEXT characters, not a pass-on "—" or a conveyor counter, not the hub) is checked in a child process
against the core's state at exactly that event (journal.state_at from the newest copy of the core's state file at or
before it: the state file is written every 50 events and is often further on by then, so this process keeps its last
copies in <state>/quiet-unread/snaps, hard links, free; without one the whole journal is folded up to it): the session
counted it to the owner (owner_out) but not as his reply (owner_reply), no task of his
took it as its reply (replied_seq: the bot sends that one itself), and either a task of his on that session is `stopped`
since at most WINDOW before it, or the session closed a task of his itself in this turn before the result (closed_early:
the core ties no reply to a closed task; the turn is the one the core started at turn_ts, whoever woke it, and an interim
reply of the task does not matter), or the turn is a later one of a chain he began with his own words to this session on the
page (page_talk: the bot keeps such a chain on the page as his own talk, though only his direct reply is read there). The child keeps the core's state (hundreds of MB) out of this long-lived process.

A result to the owner while its session waits for him pings him (waiting): a `hub wait` of that session, still on at the
result, waits for him ("владелец: …", "owner: …", "отмашка"), or the watchdog marked the session as waiting for him
(watch.needs_owner, taken by the core) on a turn of his own task while such a wait is on: the mark alone is the
watchdog's guess, and a turn on another session's task is never his (owner's word 20.11). The bot sends such a result
like any other, with nothing that says he is needed: one notice "👀 Waits for you: <first line>", once per wait and once per turn. The bot sent the result already (his reply,
his task's reply): the notice carries what the session waits for; it did not: the notice is the result itself, instead
of r<seq>. On the page the result stays "new" until he is in its chat (a "wait" post, main.js).

A result the core counted to the owner (owner_out) with a line "Нужно от тебя: …" / "Needs from you: …" (NEED; "nothing"
after it does not count) waits for him the same way when the session has no `hub wait` for him: "👀 Waits for you: <that
line>". It is over when he answers that session or a later result of it comes without such a line. A result on another
session's task (for_session) does not ping: that session reads it, not he.

A ping he leaves unanswered comes again (nag): every EVERY of a work day (10:00-19:00, Russian work calendar of hub-sync,
<state>/workcal-<year>.json; without it Saturday and Sunday are off), with no cap, until he answers (q1075429). An evening
or a day off keeps the repeat to 10:00 of the next work day. It stops on his answer to that session, read from the journal
lines: his message to it (the page, Telegram, a reply to its post there), his word passed to it (`--for`, a task), his
reaction to its post, his answer to its card; and when the wait is over, checked in a child against the core's state: its
`hub wait` removed (`hub wait done`), the watchdog's mark dropped (a new turn), a need line not in the newest result, the
session gone. A new ping of the session takes the place of its open repeats.

Open cards (owner.questions) are repeated too: the core reminds of a card itself (owner.due: 30 min, 3 h, the next
morning, then never), so a card gets a repeat EVERY after the latest of its card, the core's reminder (timer.fired q:…)
and the plugin's last repeat, never within SLACK of the core's next one. All that is due at once goes in one notice: a
single wait as w<seq>.<n>, a single card as c<time>, several as all<time> "👀 Waiting for you: N" with a line each.
The cards are looked up in the same child round as the waits, every CARD_POLL while any may be open.

The open waits go to the plugin's channel as {"kind": "waits", "open": [{session, what, seq}]} whenever they change: the
page marks each waiting session's row "waits for you: <what>" (main.js, slot sidebar.session).

Out: owner.notify {id: r<seq> | w<seq> | w<seq>.<n> | c<time> | all<time>, title, text, session, push: false} through the spool. The same id is never sent
twice: the sent ids live in <state>/quiet-unread/state.json, written after the spool. The first start begins at the journal's end
(history is not replayed). `python3 main.py --dry [hours]` prints what the current journal would have sent, sends nothing.
"""
import datetime, json, os, re, shutil, subprocess, sys, time

KEY = os.environ.get("HUB_EXTENSION") or "quiet-unread"   # hub.json extensions key: <account>:quiet-unread from the market
NAME = KEY.split(":")[-1]
STATE = os.environ.get("HUB_STATE_DIR") or os.path.expanduser("~/.hub-core")
HOME = os.path.join(STATE, NAME)
JOURNAL = os.path.join(STATE, "journal.jsonl")
WINDOW = 3 * 3600     # the result came at most this long after the task broke off (main.js STOPPED_WINDOW)
MIN_TEXT = 20         # a shorter result is a status line, not something to read
POLL = 2.0            # seconds between reads of the journal
SETTLE = 3.0          # a result is checked once the core's verdict on it (the next line) is written, or after this
KEEP = 200            # sent ids kept against repeats
HEAD = 300            # characters of a late result's first line and of the owner's word on its plaque
CHECK_TIMEOUT = 120   # the child gives up: the result is logged, not sent
LIVE = os.path.join(STATE, "state.json")   # the core's state file (journal.save_state)
SNAPS = os.path.join(HOME, "snaps")       # copies of it: <seq>.json
SNAPS_MAX = 8         # copies kept at most, however far behind a check is
SEQ = re.compile(rb'^\{"seq":([0-9]+),')
PASS_ON = re.compile(r"^\s*[—–-](\s|$)")   # "—" and "— Done 3 of 5": nothing to read (main.js PASS_ON)
COUNTER = re.compile(r"^\s*(готово|done)\s+\d+\s+(из|of)\s+\d+\b[^\n]*$", re.I)   # a bare conveyor counter line
# a `hub wait` for the owner: "владелец: …", "owner: …" at the start, "отмашка" anywhere (hub-sync proactive.py WAIT_OWNER),
# but not "… потом владельцу": that one waits for another session first
OWNER_WAIT = re.compile(r"^\s*(владел|owner\b)|отмашк", re.I)
LOOK = {"en": "👀 Waits for you: ", "ru": "👀 Ждёт тебя: "}
MANY = {"en": "👀 Waiting for you: {n}", "ru": "👀 Ждут тебя: {n}"}   # one repeat for all that wait
CARD = {"en": "card", "ru": "карточка"}
TITLE = 150           # characters of the first line in the title of a ping
AGAIN = 15 * 60       # a watchdog's mark does not ping a session pinged this recently (a new hub wait still does)
EVERY = 30 * 60       # an unanswered ping comes again this often, in work hours, until he answers (q1075429)
SLACK = EVERY // 2    # a card is not repeated this close to a reminder of the core's own
CARD_POLL = 600       # open cards are looked up this often while there are any
WORK = (10, 19)       # the work hours of a work day, local time
RETRY = 600           # a repeat whose check failed is tried again this much later
FORGET = 7 * 86400    # an open repeat is dropped this long after its ping
ZONE = None           # the clock of work hours: the machine's local time (tests set UTC)
# "Нужно от тебя: …" / "Needs from you: …" at the start of a line, bold or a list item or a quote too
NEED = re.compile(r"^[ \t]*(?:[>*•-][ \t]*)*(?:\*\*|__|\*|_)?[ \t]*(?:нужно от тебя|needs? from you)[ \t]*"
                  r"(?:\*\*|__|\*|_)?[ \t]*:[ \t]*(?:\*\*|__|\*|_)?(.*)$", re.I | re.M)
NOTHING = re.compile(r"^(?:ничего|nothing|none|нет|no|[—–-]+)\W*$", re.I)
ANSWERS = (b'"message.received"', b'"message.reacted"', b'"permission.answered"', b'"delegation.created"')
CARDS = (b'"timer.fired","entity":"q:', b'"permission.requested"')   # a core's reminder of a card; a new card
WANTED = (b'"turn.result"', b'"core.rejected"', b'"watch.needs_owner"') + ANSWERS + CARDS   # the journal lines parsed
CHECKED = (b'"turn.result"', b'"watch.needs_owner"')                      # the lines checked in a child
WAIT_DONE = re.compile(r"\bhub wait done\b([^;&|<>\n]*)")   # `hub wait done [tag or a piece of the text]` in a command


def log(*parts):
    print(time.strftime("%H:%M:%S"), NAME, *parts, flush=True)


def maybe(ev):
    """The shown text of a result worth a check, or None: cheap tests on the event alone."""
    from core import reducer
    data = ev.get("data") or {}
    if ev.get("type") != "turn.result" or not ev.get("entity") or data.get("is_error") or reducer.failure(data):
        return None
    text = reducer.shown_text(data.get("text")).strip()
    if len(text) < MIN_TEXT or PASS_ON.match(text) or COUNTER.match(text):
        return None
    return text


def _seq(did):
    return int(did[1:]) if isinstance(did, str) and re.fullmatch(r"d\d+", did) else None


def important(st, ev):
    """The notice for result ev given the core's state right after it, or None (see the module doc)."""
    text = maybe(ev)
    if text is None:
        return None
    name, seq = ev["entity"], ev["seq"]
    sess = (st.get("sessions") or {}).get(name) or {}
    if sess.get("kind") == "hub" or sess.get("owner_out") != seq or sess.get("owner_reply") == seq:
        return None   # not counted to the owner, or counted as his reply: the bot sends that one itself
    if (sess.get("merged") or {}).get("seq") == seq:
        return None
    tasks = list((st.get("delegations") or {}).values())
    if any(d.get("replied_seq") == seq and d.get("for") for d in tasks):
        return None   # the reply of his task: the bot sends it
    if page_talk(st, name, sess):
        return notice(name, seq, text, ((st.get("messages") or {}).get(sess["turn_root"]) or {}).get("text"))
    broke = [d for d in tasks if d.get("session") == name and d.get("for") and d.get("state") == "stopped"
             and (_seq(d.get("id")) or seq) < seq and isinstance(d.get("since"), (int, float))
             and 0 <= ev["ts"] - d["since"] <= WINDOW]
    broke += closed_early(tasks, name, sess, seq, ev["ts"])
    if not broke:
        return None
    d = max(broke, key=lambda d: d["since"])
    return notice(name, seq, text, d.get("words"))


def closed_early(tasks, name, sess, seq, ts):
    """The owner's tasks of this session it closed itself (`hub task done`) in this turn, before its result: the result
    is his final answer, though the core ties no reply to a closed task (the bot sends it nowhere). Two shapes: the
    session had no reply to the task yet and the turn is on his word (the marker or the chain root); or the closing came
    after the turn began (turn_ts of the session, the start of the turn the core keeps; an insertion mid-turn does not
    move it), whoever woke the turn (a plugin, another hub, an executor) and even if an interim reply of the task
    went out before. A task closed in an earlier turn is not this one's."""
    start = sess.get("turn_ts")
    return [d for d in tasks if d.get("session") == name and d.get("for") and not d.get("for_session")
            and d.get("state") == "done" and d.get("replied_seq") != seq
            and (_seq(d.get("id")) or seq) < seq and isinstance(d.get("since"), (int, float))
            and 0 <= ts - d["since"] <= WINDOW
            and ((not d.get("reply") and not d.get("replied_seq")
                  and (sess.get("turn_marker") == d.get("message") or (d.get("root") and sess.get("turn_root") == d["root"])))
                 or (isinstance(start, (int, float)) and d["since"] >= start))]


def late(st, ev):
    """A late result in the thread of the owner's word, for the page: a later turn of a chain his own word began (not his
    direct reply: turn_marker is not the word), that the core counted to him (owner_out) but showed nowhere as his reply -
    neither as the session's owner_reply nor as the reply line of a task of his (replied_seq). The page shows it as a plaque
    in the chat where he said that word (at), so that a result does not hide in a chat he is not in; a word from Telegram or
    the terminal has no chat on the page: at is None, any open chat but the session's own. A result in the chat the word was
    said in is already in front of him: none. {kind, seq, session, at, head, words} or None."""
    text = maybe(ev)
    if text is None:
        return None
    name, seq = ev["entity"], ev["seq"]
    sess = (st.get("sessions") or {}).get(name) or {}
    if sess.get("kind") == "hub" or sess.get("owner_out") != seq or sess.get("owner_reply") == seq:
        return None
    if (sess.get("merged") or {}).get("seq") == seq:
        return None
    if any(d.get("replied_seq") == seq and d.get("for") for d in (st.get("delegations") or {}).values()):
        return None
    root = sess.get("turn_root")
    word = (st.get("messages") or {}).get(root or "") or {}
    if not root or sess.get("turn_marker") == root or not word.get("from_owner"):
        return None
    at = word.get("session", word.get("to")) if word.get("channel") == "web" else None
    if at == name:
        return None
    words = " ".join(str(word.get("text") or "").split())
    return {"kind": "late", "seq": seq, "session": name, "at": at, "head": text.splitlines()[0].strip()[:HEAD],
            "words": words[:HEAD]}


def page_talk(st, name, sess):
    """A later turn of a chain the owner began with his own words to this session on the page (not Telegram): the turn
    was woken by something else (a specialist's reply, an executor's result). The bot keeps the whole chain on the page
    (own_talk), though he has left it long ago; only his direct reply (owner_reply) stays there."""
    root = sess.get("turn_root")
    start = (st.get("messages") or {}).get(root or "") or {}
    return bool(root and sess.get("turn_marker") != root and start.get("from_owner") and start.get("channel") != "telegram"
                and start.get("session", start.get("to")) == name)


def notice(name, seq, text, words):
    words = " ".join(str(words or "").split())
    title = name + (" · " + words[:40] + ("…" if len(words) > 40 else "") if words else "")
    return {"id": f"r{seq}", "title": title, "text": text, "session": name, "push": False}


def owner_waits(st, name):
    """The `hub wait`s of session name that wait for the owner and are still on: {kin: what it waits for}."""
    from core import schedule
    got = {}
    for jid, job in (st.get("schedule") or {}).items():
        if not isinstance(job, dict) or job.get("session") != name or job.get("state") in schedule.ENDED:
            continue
        what = schedule.waiting_for({**job, "id": jid})
        if what and OWNER_WAIT.search(what):
            got[schedule.kin(jid)] = " ".join(what.split())
    return got


def look(st):
    """ "👀 Waits for you: " in the owner's language."""
    return LOOK[lang(st)]


def lang(st):
    """The owner's language, of those the plugin speaks: "en" or "ru"."""
    try:
        from core import i18n
        got = i18n.state_lang(st)
    except Exception:   # noqa: BLE001 — an older core without languages: English
        got = None
    return got if got in LOOK else "en"


def plain(line):
    """A line without markdown marks and list bullets, spaces collapsed."""
    line = re.sub(r"\*\*|__|`+|~~", "", line)
    line = re.sub(r"^[ \t]*(?:[>*•-]|\d+[.)])[ \t]+", "", line)
    return " ".join(line.split()).strip(" *_")


def need_line(text):
    """What a result says it needs from the owner: the rest of its line "Нужно от тебя: …" (or the next line, when the
    rest is empty: a list under it), None when there is no such line or it needs nothing."""
    m = NEED.search(text or "")
    if not m:
        return None
    what = plain(m[1])
    if not what:
        what = next((plain(line) for line in text[m.end():].splitlines() if plain(line)), "")
    return None if not what or NOTHING.match(what) else what


def others_task(st, sess):
    """Whether the session's turn is on another session's task (for_session): what it needs then is that session's."""
    msg = (st.get("messages") or {}).get(sess.get("turn_marker") or "")
    if msg and (msg.get("from_owner") or msg.get("re")):
        return False
    did = (msg.get("task") or msg.get("for_delegation") or msg.get("delegation") or msg.get("about") if msg
           else sess.get("delegation") or sess.get("last_task"))
    return bool(((st.get("delegations") or {}).get(did or "") or {}).get("for_session"))


def _ping(st, name, seq, head, text):
    head = head[:TITLE] + ("…" if len(head) > TITLE else "")
    return {"id": f"w{seq}", "title": look(st) + head, "text": text, "session": name, "push": False}


def waiting(st, ev):
    """Result ev to the owner while its session waits for him (see the module doc): {notice, waits: [kins], turn, post}
    or None. The parent sends it once per wait (waits); its notice replaces r<seq>."""
    text = maybe(ev)
    if text is None:
        return None
    name, seq = ev["entity"], ev["seq"]
    sess = (st.get("sessions") or {}).get(name) or {}
    if sess.get("kind") == "hub" or sess.get("owner_out") != seq or (sess.get("merged") or {}).get("seq") == seq:
        return None
    sent = sess.get("owner_reply") == seq or any(d.get("replied_seq") == seq and d.get("for")
                                                  for d in (st.get("delegations") or {}).values())
    head = text.splitlines()[0].strip()
    waits = owner_waits(st, name)
    need = None if others_task(st, sess) else need_line(text)
    if not waits and not need:
        return None
    hub = "; ".join(dict.fromkeys(waits.values()))
    if need:
        # its own kin beside the `hub wait`s: a hub wait pinged once already does not keep a new need line quiet
        waits = {**waits, f"need:{name}:{need[:HEAD]}": need}
        notice = _ping(st, name, seq, need, (hub or head) if sent else text)   # the title names what is needed
    else:
        notice = _ping(st, name, seq, head, hub if sent else text)
    what = need or hub
    return {"notice": notice, "waits": sorted(waits), "need": bool(need), "turn": f"{name}:{sess.get('turn_seq')}",
            "what": what, "hub": hub,
            "post": {"kind": "wait", "seq": seq, "session": name, "at": None, "head": head[:HEAD], "words": what[:HEAD]}}


def owners_turn(st, sess):
    """Whether the session's turn is on the owner's own word: his message, his word passed on (--for), or his task -
    `for` with no `for_session` (as the core's digest of his tasks); not the chain's root, which an old word of his to
    the hub gives to every task of every session after it. A turn without a marker goes on with the session's task."""
    msg = (st.get("messages") or {}).get(sess.get("turn_marker") or "")
    if msg and (msg.get("from_owner") or msg.get("re")):
        return True
    did = (msg.get("task") or msg.get("for_delegation") or msg.get("delegation") or msg.get("about") if msg
           else sess.get("delegation") or sess.get("last_task"))
    d = (st.get("delegations") or {}).get(did or "") or {}
    return bool(d.get("for") and not d.get("for_session"))


def marked(st, ev):
    """The watchdog's "waits for you" mark ev, as the core took it: {notice, waits: [], turn} or None. The parent sends
    it once per turn and not within AGAIN of the session's last ping. The page shows the mark itself (attention)."""
    name, data = ev.get("entity"), ev.get("data") or {}
    sess = (st.get("sessions") or {}).get(name) or {}
    if not sess or sess.get("kind") == "hub" or (sess.get("attention") or {}).get("since") != ev["ts"]:
        return None   # rejected, or not this mark
    if not owners_turn(st, sess) or not owner_waits(st, name):
        return None   # a guess: the turn is not on his task, or nothing of the session says it waits for him
    ask, text = " ".join(str(data.get("ask") or "").split()), str(data.get("text") or "").strip()
    head = ask or (text.splitlines() or [""])[0].strip()
    if not head:
        return None
    return {"notice": _ping(st, name, ev["seq"], head, text or ask), "waits": [], "turn": f"{name}:{sess.get('turn_seq')}",
            "what": head, "mark": ev["ts"]}


def still(st, nag):
    """Whether the wait of an open repeat is still on in state st: its session is there, its `hub wait`s are not removed
    (a wait whose checks are done still waits), or - a watchdog's mark - the very mark is still on the session, or - a need
    line - its result is still the session's last one to him."""
    from core import schedule
    sess = (st.get("sessions") or {}).get(nag["session"]) or {}
    if not sess or sess.get("state") == "removed":
        return False
    if not nag.get("kins"):
        return (sess.get("attention") or {}).get("since") == nag.get("mark")
    if nag.get("need") and sess.get("owner_out") == nag["seq"]:
        return True
    kins = [k for k in nag["kins"] if not k.startswith("need:")]
    jobs = [job for jid, job in (st.get("schedule") or {}).items()
            if isinstance(job, dict) and schedule.kin(jid) in kins]
    return bool(jobs) and not any(job.get("state") == "removed" for job in jobs)


def answered(e):
    """The session the owner answered with journal event e, or None: his message to it (his own, or his word passed on
    with `for`), a task for him given to it, his reaction to its post, his answer to its card."""
    data, kind = e.get("data") or {}, e.get("type")
    if kind == "message.received" and (data.get("owner") or data.get("for")):
        return data.get("to")
    if kind == "delegation.created" and data.get("for"):
        return data.get("session")
    if kind == "message.reacted" and data.get("owner"):
        return data.get("session")
    if kind == "permission.answered" and data.get("owner"):
        return e.get("entity")
    return None


def waits_done(e):
    """(session, [labels]) of the `hub wait done` commands of a session's tool call e, else None. A label is the wait's tag
    or a piece of its text, "" for no label (all of its waits). The core removes only the checks still active, so a wait
    whose checks have all run is cancelled by this command alone, without an event of its own."""
    data = e.get("data") or {}
    if e.get("type") != "turn.tool" or not e.get("entity") or data.get("name") != "Bash":
        return None
    labels = [re.sub(r"\s+\d$", "", m[1]).strip().strip("\"'").strip().lower()   # "2" is the start of `2>&1`
              for m in WAIT_DONE.finditer(str((data.get("input") or {}).get("command") or ""))]
    return (e["entity"], labels) if labels else None


def closes(nag, label):
    """The `hub wait` kins of an open repeat that `hub wait done <label>` takes off: the one with this tag (the end of the
    kin, as bin/hub says it), or those whose text has this piece; every one for no label."""
    kins = [k for k in nag["kins"] if not k.startswith("need:")]
    if not label:
        return kins
    if re.fullmatch(r"[0-9a-f]{4}", label):
        return [k for k in kins if k.rsplit("-", 1)[-1] == label]
    return kins if label in f"{nag.get('hub') or ''} {nag['what']}".lower() else []


def _local(ts):
    return datetime.datetime.fromtimestamp(ts, ZONE) if ZONE else datetime.datetime.fromtimestamp(ts).astimezone()


def off(day):
    """Whether date day is a day off: the Russian work calendar hub-sync keeps (workday), else Saturday and Sunday."""
    try:
        with open(os.path.join(STATE, f"workcal-{day.year}.json"), encoding="utf-8") as f:
            days = json.load(f)["off"]
        return day.strftime("%m-%d") in days
    except (OSError, ValueError, KeyError, TypeError):
        return day.weekday() >= 5


def next_work(ts):
    """The first moment at or after ts in work hours of a work day."""
    t = _local(ts)
    for _ in range(60):
        start, end = t.replace(hour=WORK[0], minute=0, second=0, microsecond=0), t.replace(hour=WORK[1], minute=0,
                                                                                            second=0, microsecond=0)
        if not off(t.date()) and t < end:
            return max(t, start).timestamp()
        t = (start + datetime.timedelta(days=1)).replace(hour=0)
    return ts


def head_seq(path):
    """The seq a state file (or a copy) is saved at, from its first bytes: None - no such file."""
    try:
        with open(path, "rb") as f:
            head = SEQ.match(f.read(40))
    except OSError:
        return None
    return int(head[1]) if head else None


def copies():
    """The kept copies of the state file: [(seq, path)], oldest first."""
    try:
        names = os.listdir(SNAPS)
    except OSError:
        return []
    return sorted((int(n[:-5]), os.path.join(SNAPS, n)) for n in names if n[:-5].isdigit() and n.endswith(".json"))


def keep_copy(floor):
    """The parent: a new state file of the core is kept as a copy (a hard link: hubd replaces the file, the old one lives
    on under the link; a copy where links do not work). Kept: the newest copy at or before floor (the oldest seq a check
    can still ask for) and all newer ones, at most SNAPS_MAX."""
    seq = head_seq(LIVE)
    have = copies()
    if seq is not None and seq not in {s for s, _ in have}:
        os.makedirs(SNAPS, exist_ok=True)
        tmp = os.path.join(SNAPS, "new.tmp")
        try:
            os.remove(tmp)
        except OSError:
            pass
        try:
            os.link(LIVE, tmp)
        except OSError:
            shutil.copyfile(LIVE, tmp)
        seq = head_seq(tmp)   # hubd may have replaced the file between the two reads
        if seq is None:
            os.remove(tmp)
        else:
            os.replace(tmp, os.path.join(SNAPS, "%d.json" % seq))
        have = copies()
    keep = ([c for c in have if c[0] <= floor][-1:] + [c for c in have if c[0] > floor])[-SNAPS_MAX:]
    for _, path in set(have) - set(keep):
        try:
            os.remove(path)
        except OSError:
            pass


def state_at(seq):
    """The core's state right after event seq: the newest state file at or before seq (the live one, else a kept copy)
    plus the journal after it up to seq; none such or none that joins the journal (a copy from before a rotation) — the
    whole journal folded up to seq. None: not found."""
    from core import journal
    found = [c for c in copies() + [(head_seq(LIVE), LIVE)] if c[0] is not None and c[0] <= seq]
    for _, path in sorted(found, reverse=True):
        try:
            with open(path, encoding="utf-8") as f:
                snap = json.loads(f.read())   # read whole and closed first: Windows refuses hubd the replace while it is open
        except (OSError, ValueError):
            continue
        st = journal.state_at(STATE, seq, snap=snap)
        if isinstance(st, dict):
            return st
        if st is not journal.AHEAD:
            break   # not of this journal: an older copy is not either
    return fold_all(seq)


def fold_all(seq):
    """The whole journal folded up to seq."""
    from core import reducer
    events = []
    with open(JOURNAL, "rb") as f:
        for line in f:
            head = SEQ.match(line)
            if head and int(head[1]) <= seq and line.endswith(b"\n"):
                events.append(json.loads(line))   # after a rotation the journal starts with older seqs: all lines are read
    st = reducer.fold(reducer.empty(), events)
    return st if st.get("seq") == seq else None


def cards(st, now):
    """The owner's open cards (questions, tool requests) as the core keeps them: [{qid, session, since, text, core_next}],
    core_next - when the core's own next reminder of it is due (None: all three sent). None while he is away: the core
    keeps them for his return."""
    from core import owner
    o = st.get("owner") or {}
    if not o or o.get("state") == "away":
        return []
    loud = owner.loud_questions(st)
    got = []
    for qid, name, since, text in owner.questions(st, now):
        line = next((plain(x) for x in str(text or "").splitlines() if plain(x)), "")
        got.append({"qid": qid, "session": name, "since": since, "text": line[:120],
                    "core_next": owner.due(o, qid, since, qid in loud)})
    return got


def rounded(st, query):
    """A round of repeats in state st: {still: {wid: whether its wait is on}, cards: [...] or None, lang}. query:
    {nags: {wid: nag}, cards: whether to look up the cards, now}."""
    return {"still": {wid: still(st, nag) for wid, nag in (query.get("nags") or {}).items()},
            "cards": cards(st, query.get("now") or time.time()) if query.get("cards") else None, "lang": lang(st)}


def round_(seq, query):
    """The child: rounded() right after event seq (None: no state)."""
    st = state_at(seq)
    return rounded(st, query) if st else None


def judge(st, ev):
    """{notice, late, wait, out} for result ev, {wait} for a watchdog's mark; out - the core counted the result to the
    owner (a later result without a need line ends the wait of an earlier one)."""
    if ev["type"] == "watch.needs_owner":
        return {"wait": marked(st, ev)}
    sess = (st.get("sessions") or {}).get(ev.get("entity")) or {}
    return {"notice": important(st, ev), "late": late(st, ev), "wait": waiting(st, ev),
            "out": sess.get("kind") != "hub" and sess.get("owner_out") == ev["seq"]}


class Folder:
    """A dry run's checks in this process: the core's state folded forward along the journal (a child per check
    folds from the newest kept copy, and a dry run over hours is older than all of them)."""

    def __init__(self):
        self.st = self.f = self.ahead = None

    def _next(self):
        """The next event of the journal, or None."""
        ev, self.ahead = self.ahead, None
        for line in self.f if ev is None else ():
            if line.strip() and line.endswith(b"\n"):
                ev = json.loads(line)
                break
        if ev is not None:
            for line in self.f:
                if line.strip() and line.endswith(b"\n"):
                    self.ahead = json.loads(line)
                    break
        return ev

    def at(self, seq):
        from core import reducer
        if self.st is None or self.st.get("seq", 0) > seq:
            if self.f:
                self.f.close()
            self.st, self.ahead = state_at(seq), None
            if not self.st:
                return None
            self.f = open(JOURNAL, "rb")
            for line in self.f:
                head = SEQ.match(line)
                if head and int(head[1]) >= self.st["seq"]:
                    self.ahead = json.loads(line) if int(head[1]) > self.st["seq"] else None
                    break
        while self.st["seq"] < seq:
            ev = self._next()
            if ev is None:
                return None
            if ev["seq"] <= self.st["seq"]:
                continue
            nxt = self.ahead or {}
            known = ("rejected" if nxt.get("type") == "core.rejected" and (nxt.get("data") or {}).get("of") == ev["seq"]
                     else "accepted")
            if ev["type"] == "core.snapshot" and (ev.get("data") or {}).get("state"):
                self.st = reducer.restore(ev)
            else:
                self.st, _, _ = reducer.reduce(self.st, ev, known)
        return self.st if self.st["seq"] == seq else None


def check(seq):
    """The child: judge() of event seq of the journal, or None."""
    ev = None
    with open(JOURNAL, "rb") as f:
        for line in f:
            if line.startswith(b'{"seq":%d,' % seq) and any(w in line[:300] for w in CHECKED):
                ev = json.loads(line)
    if not ev:
        return None
    st = state_at(seq)
    return judge(st, ev) if st else None


def ask_child(seq, query=None):
    """Run a check in a child process: the core's state stays out of this one. (judge() or None, error or None); with
    query: round_()."""
    args = ["--round", str(seq)] if query is not None else ["--check", str(seq)]
    try:
        out = subprocess.run([sys.executable, os.path.abspath(__file__), *args], capture_output=True,
                             input=json.dumps(query).encode() if query is not None else None, timeout=CHECK_TIMEOUT,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})   # a Windows console code page has no 👀
    except subprocess.TimeoutExpired:
        return None, "timeout"
    if out.returncode:
        return None, (out.stderr.decode("utf-8", "replace").strip().splitlines() or ["code %d" % out.returncode])[-1]
    return json.loads(out.stdout.decode("utf-8") or "null"), None


def send(notice):
    from core import spool
    spool.put(os.path.join(STATE, "spool"), "owner.notify", None, notice, src="ext:" + KEY)


def post(late):
    """A late result into the plugin's own channel: the page reads it (hub.feed); the channel goes nowhere else."""
    from core import spool
    spool.put(os.path.join(STATE, "spool"), "ext.post", None,
              {"plugin": NAME, "text": json.dumps(late, ensure_ascii=False)}, src="ext:" + KEY)


def load():
    try:
        with open(os.path.join(HOME, "state.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(mine):
    os.makedirs(HOME, exist_ok=True)
    path = os.path.join(HOME, "state.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(mine, f)
    os.replace(path + ".tmp", path)


class Tail:
    """Reads journal.jsonl from where it stopped; after a rotation continues in the new file (journal.go_on)."""

    def __init__(self, mine, dry=False):
        self.mine = mine   # {seq, ino, offset, sent: [ids], posted: [ids], waited: [wait kins], pinged: [turns]}
        for key in ("sent", "posted", "waited", "pinged"):
            mine.setdefault(key, [])   # a state saved by an older version lacks the newer list
        mine.setdefault("pinged_at", {})   # {session: ts of its last ping}
        mine.setdefault("nag", {})   # {wid: {seq, session, kins, need, mark, title, what, n, due, at}} open repeats
        mine.setdefault("cards", True)   # whether open cards may be there: looked up in each round while so
        mine.setdefault("cards_due", 0)   # when to look them up next with no repeat due
        mine.setdefault("card_at", {})   # {qid: ts the plugin last named the card}
        mine.setdefault("core_at", {})   # {qid: ts of the core's last reminder of it}
        mine.setdefault("shown", [])   # the open waits last posted for the session rows
        self.pending = []  # [(event, seen at, offset)] results waiting for the core's verdict
        self.dry = [] if dry else None   # a dry run: [(ts, kind, data)] of what would go out; nothing is sent or saved
        self.folder = Folder() if dry else None   # a dry run checks in this process

    def _check(self, ev):
        if self.folder is None:
            return ask_child(ev["seq"])
        st = self.folder.at(ev["seq"])
        return (judge(st, ev) if st else None), None

    def _round(self, seq, query):
        if self.folder is None:
            return ask_child(seq, query)
        st = self.folder.at(seq)
        return (rounded(st, query) if st else None), None

    def _send(self, notice, now):
        if self.dry is None:
            send(notice)
        else:
            self.dry.append((now, "notice", notice))

    def _post(self, late, now):
        if self.dry is None:
            post(late)
        else:
            self.dry.append((now, "post", late))

    def lines(self):
        """New journal lines: (seq, event, offset of the line) - the event parsed only for a result, a rejection or a
        watchdog's mark, else None; the offset is None for the end of the archive after a rotation."""
        from core import journal
        now = journal.identity(JOURNAL)
        if not now:
            return []
        ino, offset, got = self.mine.get("ino"), self.mine.get("offset") or 0, []
        if ino and ino != now:   # rotated: finish the archive, then the new file from its "rotate" snapshot
            went = journal.go_on(JOURNAL, ino, offset, now)
            got, offset = ([(e["seq"], e, None) for e in went[0]], went[1]) if went else ([], 0)
        try:
            with open(JOURNAL, "rb") as f:
                if f.seek(0, 2) < offset:
                    offset = 0
                f.seek(offset)
                for line in f:
                    if not line.endswith(b"\n"):
                        break   # hubd is writing it
                    at, offset = offset, offset + len(line)
                    head = SEQ.match(line)
                    if head:
                        wanted = any(w in line[:300] for w in WANTED) or (
                            b'"turn.tool"' in line[:150] and b"hub wait done" in line)
                        got.append((int(head[1]), json.loads(line) if wanted else None, at))
        except OSError:
            return []
        self.mine.update(ino=now, offset=offset)
        return got

    def step(self, now=None):
        """One read: new results queue up, settled ones (the core's verdict line is written, or SETTLE passed) are
        checked and sent; due repeats are checked and sent. The notices sent."""
        now = time.time() if now is None else now
        if self.dry is None:
            try:
                keep_copy(min([p[0]["seq"] for p in self.pending] + [self.mine.get("seq") or 0]))
            except OSError as e:   # a check without a copy folds the whole journal: slower, not lost
                log("copy failed:", repr(e)[:300])
        return self.feed(self.lines(), now)

    def feed(self, items, now):
        before, last, heard, dones = dict(self.mine), self.mine.get("seq") or 0, [], []
        for seq, e, at in items:
            if seq <= last:
                continue   # read already (a carried part after a rotation, a reread from the start)
            who = e and answered(e)
            if who:
                heard.append((seq, who))
            elif e and e["type"] == "turn.tool":
                done = waits_done(e)
                if done:
                    dones.append((seq, *done))
            elif e and e["type"] == "core.rejected":
                of = (e.get("data") or {}).get("of")
                self.pending = [p for p in self.pending if p[0]["seq"] != of]
            elif e and (e["type"] == "watch.needs_owner" or maybe(e) is not None):
                self.pending.append((e, now, at))
            elif e and e["type"] == "timer.fired" and str(e.get("entity") or "").startswith("q:"):
                self.mine["core_at"] = {**self.mine["core_at"], e["entity"]: e.get("ts") or now}   # the core reminded
            elif e and e["type"] == "permission.requested":
                self.mine.update(cards=True, cards_due=0)   # a new card: look it up in the next round
            self.mine["seq"] = last = seq
        sent = []
        while self.pending and (self.pending[0][0]["seq"] < last or now - self.pending[0][1] >= SETTLE):
            ev = self.pending.pop(0)[0]
            nid, pid, wid = f"r{ev['seq']}", f"p{ev['seq']}", f"w{ev['seq']}"
            if {nid, wid} & set(self.mine["sent"]) and {pid, wid} & set(self.mine["posted"]):
                continue
            got, err = self._check(ev)
            if err:
                log("check", ev["seq"], "failed:", err)
                continue
            notice, lt, wt = (got or {}).get("notice"), (got or {}).get("late"), (got or {}).get("wait")
            name, at_ts = ev.get("entity"), ev.get("ts") or now
            if (got or {}).get("out") and not (wt and wt.get("need")):
                self._unneed(name)   # a new result to him without the need line: what the last one needed is over
            elif wt and wt.get("need") and all(k in self.mine["waited"] for k in wt["waits"]):
                # the same need line again: the open repeat goes on under the new result, with no new ping
                self.mine["nag"] = {k: {**v, "seq": ev["seq"]} if v["session"] == name and v.get("need") else v
                                    for k, v in self.mine["nag"].items()}
            if wt and (any(k not in self.mine["waited"] for k in wt["waits"]) if wt["waits"]
                       else wt["turn"] not in self.mine["pinged"]
                       and at_ts - self.mine["pinged_at"].get(name, 0) >= AGAIN):
                self.mine["pinged_at"] = {**self.mine["pinged_at"], name: at_ts}
                if wid not in self.mine["sent"]:
                    self._send(wt["notice"], now)   # the result's own text when the bot did not send it: instead of r<seq>
                    self.mine["sent"] = (self.mine["sent"] + [wid])[-KEEP:]
                    sent.append(wt["notice"])
                    log("pinged", wid, ev.get("entity"))
                    nags = {k: v for k, v in self.mine["nag"].items() if v["session"] != name}   # it takes their place
                    nags[wid] = {"seq": ev["seq"], "session": name, "kins": wt["waits"], "need": bool(wt.get("need")),
                                 "mark": wt.get("mark"), "title": wt["notice"]["title"], "what": wt.get("what") or "",
                                 "hub": wt.get("hub") or "",
                                 "n": 0, "due": next_work(now + EVERY), "at": now}
                    self.mine["nag"] = nags
                self.mine["waited"] = (self.mine["waited"] + [k for k in wt["waits"] if k not in self.mine["waited"]])[-KEEP:]
                self.mine["pinged"] = (self.mine["pinged"] + [wt["turn"]])[-KEEP:]
                notice, lt, pid = None, wt.get("post"), wid
            elif wt and not wt["waits"]:   # a mark not pinged (pinged lately): an open repeat of a mark follows the new one
                self.mine["nag"] = {k: {**v, "mark": wt["mark"]} if v["session"] == name and not v["kins"] else v
                                    for k, v in self.mine["nag"].items()}
            if notice and nid not in self.mine["sent"]:
                self._send(notice, now)   # first the spool, then the record: a crash between them repeats, the id edits the same message
                self.mine["sent"] = (self.mine["sent"] + [nid])[-KEEP:]
                sent.append(notice)
                log("sent", nid, ev.get("entity"))
            if lt and pid not in self.mine["posted"]:
                self._post(lt, now)
                self.mine["posted"] = (self.mine["posted"] + [pid])[-KEEP:]
                log("posted", pid, ev.get("entity"), "->", lt["at"] or "*")
        sent += self.nag(heard, now, dones)
        self._show(now)
        if self.dry is not None:
            return sent
        if self.mine != before:
            ev, _, at = self.pending[0] if self.pending else (None, None, None)
            # a result still waiting: a restart reads again from its line
            save({**self.mine, "seq": ev["seq"] - 1, "offset": at} if at is not None else self.mine)
        return sent


    def _unneed(self, name):
        """The need line of session name is over: its repeat closes, the same line later pings anew; a repeat that also
        stands for a `hub wait` of the session goes on as that wait's."""
        nags = {}
        for k, v in self.mine["nag"].items():
            if v["session"] == name and v.get("need"):
                v = {**v, "need": False, "kins": [i for i in v["kins"] if not i.startswith("need:")],
                     "what": v.get("hub") or v["what"]}
                if not v["kins"]:
                    continue
            nags[k] = v
        self.mine["nag"] = nags
        self.mine["waited"] = [k for k in self.mine["waited"] if not k.startswith(f"need:{name}:")]

    def _show(self, now):
        """The open waits into the plugin's channel when they change: the page marks the session rows (main.js)."""
        shown = [{"session": v["session"], "what": v["what"][:HEAD], "seq": v["seq"]}
                 for _, v in sorted(self.mine["nag"].items(), key=lambda kv: kv[1]["seq"])]
        if shown != self.mine["shown"]:
            self._post({"kind": "waits", "open": shown}, now)
            self.mine["shown"] = shown

    def nag(self, heard, now, dones=()):
        """Close the repeats he answered (heard: [(seq, session)]), whose `hub wait` the session took off after the ping
        (dones: [(seq, session, [label])]) or that are old; once a repeat or a look at the cards
        is due, one round: check in a child which waits are still on and which cards are open, and send what is due in
        one notice - a single one in its own form, several as a list."""
        for _, s in heard:
            self.mine["waited"] = [k for k in self.mine["waited"] if not k.startswith(f"need:{s}:")]
        nags = {k: v for k, v in self.mine["nag"].items()
                if now - v["at"] < FORGET and not any(s == v["session"] and seq > v["seq"] for seq, s in heard)}
        for seq, s, labels in dones:
            for k, v in list(nags.items()):
                gone = {kin for label in labels for kin in closes(v, label)} if v["session"] == s and seq > v["seq"] else ()
                if gone:   # a need line that stands too goes on without the wait
                    left = [kin for kin in v["kins"] if kin not in gone]
                    if left:
                        nags[k] = {**v, "kins": left}
                    else:
                        del nags[k]
        self.mine["nag"] = nags
        poll = self.mine["cards"] and self.mine["cards_due"] <= now
        if self.pending or not (poll or any(v["due"] <= now for v in nags.values())):
            return []   # nothing due; or a result read is not checked yet: it may take the place of a repeat
        soon = {k: v for k, v in nags.items() if v["due"] <= now + SLACK}   # due ones take along those due soon
        got, err = self._round(self.mine["seq"], {"nags": soon, "cards": self.mine["cards"], "now": now})
        if err or got is None:
            log("round failed:", err or "no state")
            self.mine["nag"] = {k: {**v, "due": now + RETRY} if k in soon and v["due"] <= now else v
                                for k, v in nags.items()}
            self.mine["cards_due"] = now + RETRY
            return []
        for k in soon:
            if not got["still"].get(k):
                log("repeat", k, "over")
                del nags[k]
        items = [("nag", k, v) for k, v in sorted(nags.items(), key=lambda kv: kv[1]["seq"]) if k in soon]
        if got.get("cards") is not None:
            items += self._cards(got["cards"], now)
            self.mine["cards_due"] = next_work(now + CARD_POLL)
        lg = got.get("lang") if got.get("lang") in LOOK else "en"
        if not any(v["due"] <= now if kind == "nag" else v["due"] for kind, _, v in items):
            self.mine["nag"] = nags
            return []   # only some due soon: they wait for their own time
        if len(items) == 1:
            kind, k, v = items[0]
            if kind == "nag":
                notice = {"id": f"{k}.{v['n'] + 1}", "title": v["title"], "text": f"{v['session']}: {v['what']}",
                          "session": v["session"], "push": False}
            else:
                what = f"{CARD[lg]}: {v['text']}"
                notice = {"id": f"c{int(now)}", "title": LOOK[lg] + what, "text": what, "session": v["session"],
                          "push": False}
        else:
            lines = [f"{i}) `{v['session']}`: " + (v["what"] if kind == "nag" else f"{CARD[lg]}: {v['text']}")
                     for i, (kind, _, v) in enumerate(items, 1)]
            notice = {"id": f"all{int(now)}", "title": MANY[lg].format(n=len(items)), "text": "\n".join(lines),
                      "push": False}
        self._send(notice, now)
        log("repeated", notice["id"], ", ".join(v["session"] for _, _, v in items))
        for kind, k, v in items:
            if kind == "nag":
                nags[k] = {**v, "n": v["n"] + 1, "due": next_work(now + EVERY)}
            else:
                self.mine["card_at"] = {**self.mine["card_at"], k: now}
        self.mine["nag"] = nags
        return [notice]

    def _cards(self, found, now):
        """The open cards of a round that may come again now: [("card", qid, {session, text, due})], due - it is its
        time (else it is due within SLACK and goes along). Not one the core itself reminds of within SLACK."""
        self.mine["cards"] = bool(found)
        open_ = {c["qid"] for c in found}
        self.mine["card_at"] = {k: v for k, v in self.mine["card_at"].items() if k in open_}
        self.mine["core_at"] = {k: v for k, v in self.mine["core_at"].items() if k in open_}
        got = []
        for c in found if next_work(now) <= now else ():   # an evening, a day off: cards wait for the morning too
            nxt = c.get("core_next")
            if nxt is not None and now - EVERY < nxt < now + SLACK:
                continue   # the core's own reminder is near (or just due: hubd is writing it)
            at = max(c["since"], self.mine["card_at"].get(c["qid"], 0), self.mine["core_at"].get(c["qid"], 0)) + EVERY
            if at <= now + SLACK:
                got.append(("card", c["qid"], {"session": c["session"], "text": c["text"], "due": at <= now}))
        return got


def start():
    """The first start: from the journal's end, history is not replayed."""
    mine = load()
    if not mine.get("ino"):
        from core import journal
        try:
            size = os.path.getsize(JOURNAL)
        except OSError:
            size = 0
        mine.update(ino=journal.identity(JOURNAL), offset=size, seq=0, sent=mine.get("sent") or [],
                    posted=mine.get("posted") or [])
    return Tail(mine)


def dry(hours, now=None):
    """What the tail would have sent over the last hours of the current journal, repeats too, replayed on the events'
    own clock and then on to now (nothing is sent or saved). Prints each notice and post, then the repeats by session."""
    from core import journal
    now = time.time() if now is None else now
    since, offset, seq = now - hours * 3600, 0, 0
    with open(JOURNAL, "rb") as f:
        for line in f:
            head = SEQ.match(line)
            if head and b'"ts":' in line[:80] and json.loads(line)["ts"] >= since:
                break
            offset, seq = offset + len(line), int(head[1]) if head else seq
    tail = Tail({"ino": journal.identity(JOURNAL), "offset": offset, "seq": seq}, dry=True)
    items, clock = tail.lines(), since
    for item in items:
        clock = max(clock, (item[1] or {}).get("ts") or clock)
        tail.feed([item], clock)
    while clock < now:
        clock = min(now, clock + 600)
        tail.feed([], clock)
    by, hourly = {}, {}
    for ts, kind, data in tail.dry:
        what = data["id"] if kind == "notice" else "post " + data["kind"]
        who = data.get("session") or ("-" if kind == "notice" else ",".join(w["session"] for w in data.get("open", [])))
        print(time.strftime("%d.%m %H:%M", time.localtime(ts)), who, what,
              (data.get("title") or data.get("head") or "")[:160]
              + (" | " + data["text"].replace("\n", " | ")[:300] if what.startswith("all") else ""), flush=True)
        if kind == "notice":
            hour = time.strftime("%d.%m %H", time.localtime(ts))
            hourly[hour] = hourly.get(hour, 0) + 1
            if "." in data["id"] or not data.get("session"):
                by[who] = by.get(who, 0) + 1
    print("lines", len(items), "repeats", sum(by.values()), json.dumps(by, ensure_ascii=False))
    print("telegram by hour", json.dumps(hourly, ensure_ascii=False))
    for wid, v in tail.mine["nag"].items():
        print("open", wid, v["session"], "sent", v["n"], "next", time.strftime("%d.%m %H:%M", time.localtime(v["due"])),
              v["what"][:100])


def main(argv):
    if argv[:1] == ["--check"]:
        print(json.dumps(check(int(argv[1]))))   # ASCII: whatever the console's code page
        return
    if argv[:1] == ["--round"]:
        print(json.dumps(round_(int(argv[1]), json.loads(sys.stdin.buffer.read() or b"{}"))))
        return
    if argv[:1] == ["--dry"]:
        return dry(float(argv[1]) if argv[1:] else 24)
    tail = start()
    log("watching", JOURNAL)
    while True:
        try:
            tail.step()
        except Exception as e:   # noqa: BLE001 — one bad read must not stop the process: the next read retries
            log("error:", repr(e)[:300])
        time.sleep(POLL)


if __name__ == "__main__":
    main(sys.argv[1:])
