"""The process of the plugin (main.py) on a replay of journal events through the core's own reducer: a temp state folder,
never the live hub. The core is HUB_CORE, else the newest layer of ~/.hub-core; its spool is the temp folder's."""
import glob, json, os, shutil, sys, tempfile, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def core_dir():
    if os.environ.get("HUB_CORE"):
        return os.environ["HUB_CORE"]
    layers = sorted(glob.glob(os.path.expanduser("~/.hub-core/layers/*/core/reducer.py")), key=os.path.getmtime)
    return os.path.dirname(os.path.dirname(layers[-1])) if layers else ROOT


CORE = core_dir()
TMP = tempfile.mkdtemp(prefix="quiet-unread-")
os.environ["HUB_STATE_DIR"] = os.path.join(TMP, "state")   # never the live hub
os.environ.pop("HUB_EXTENSION", None)
os.environ["PYTHONPATH"] = CORE + os.pathsep + os.environ.get("PYTHONPATH", "")   # the child checks with the same core
sys.path.insert(0, CORE)
sys.path.insert(0, ROOT)
import main  # noqa: E402

STATE = os.environ["HUB_STATE_DIR"]
REPORT = "Отчёт по соцсетям готов: охваты выросли на 12%, подробности в файле."


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class Journal(unittest.TestCase):
    """A temp hub: a journal written as hubd writes it, the plugin's tail on it."""

    def setUp(self):
        shutil.rmtree(STATE, ignore_errors=True)
        os.makedirs(STATE)
        self.seq, self.ts = 0, 1_800_000_000.0
        self.tail = main.start()   # the first start: from the end of an empty journal

    def ev(self, type, entity=None, data=None, src="core", after=1.0):
        self.seq += 1
        self.ts += after
        e = {"seq": self.seq, "ts": self.ts, "src": src, "type": type, "entity": entity, "data": data or {}}
        with open(main.JOURNAL, "a", encoding="utf-8") as f:
            f.write(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n")   # as hubd writes it
        return e

    def result(self, text, after=60.0, error=False):
        self.ev("turn.started", "analyst", {"marker": f"m{self.seq}"}, src="hook", after=1.0)
        return self.ev("turn.result", "analyst", {"text": text, "subtype": "success", "is_error": error}, src="host",
                       after=after)

    def broken_task(self):
        """The owner gives analyst a task from Telegram; its turn ends on the spend limit: the task is `stopped`."""
        self.ev("session.requested", "analyst", {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli", "owner": True})
        self.ev("session.started", "analyst", {"session_id": "x"}, src="hook")
        m = self.ev("message.received", None, {"to": "analyst", "text": "report please", "channel": "telegram", "owner": True})
        d = self.ev("delegation.created", None, {"session": "analyst", "for": f"m{m['seq']}", "channel": "cli",
                                                  "owner": True, "words": "report please"})
        self.ev("turn.started", "analyst", {"marker": f"m{d['seq']}"}, src="hook")
        self.ev("turn.result", "analyst", {"text": "You've hit your org's monthly spend limit", "subtype": "success",
                                           "is_error": True}, src="host")
        self.ev("message.received", None, {"to": "analyst", "text": "finish it", "about": f"d{d['seq']}",
                                           "channel": "session", "owner": False, "sender": "hub"})
        return d

    def spooled(self, type="owner.notify"):
        found = []
        for path in sorted(glob.glob(os.path.join(STATE, "spool", "*.json"))):
            with open(path, encoding="utf-8") as f:
                item = json.load(f)
            if type is None or item["type"] == type:
                found.append(item)
        return found

    def posted(self):
        """The late results posted to the plugin's channel: their data, parsed."""
        got = self.spooled("ext.post")
        for g in got:
            self.assertEqual(("ext:quiet-unread", "quiet-unread"), (g["src"], g["data"]["plugin"]))
        return [json.loads(g["data"]["text"]) for g in got]

    def run_tail(self, later=10.0):
        self.tail.step(now=self.ts)
        return self.tail.step(now=self.ts + later)   # SETTLE passed: the last result is checked too



class Replay(Journal):
    def test_a_report_after_the_task_broke_goes_to_telegram_once(self):
        d = self.broken_task()
        r = self.result(REPORT)
        self.run_tail()
        got = self.spooled()
        self.assertEqual(1, len(got), got)
        self.assertEqual("owner.notify", got[0]["type"])
        self.assertEqual("ext:quiet-unread", got[0]["src"])
        self.assertEqual({"id": f"r{r['seq']}", "title": "analyst · report please", "text": REPORT, "session": "analyst",
                          "push": False}, got[0]["data"])
        self.assertEqual("stopped", main.state_at(r["seq"])["delegations"][f"d{d['seq']}"]["state"])
        # the same journal again, a reread from its start, a restart: no second notice
        self.run_tail()
        self.tail.mine.update(offset=0, seq=0)
        self.run_tail()
        main.start().step(now=self.ts + 20)
        self.assertEqual(1, len(self.spooled()))
        # his word came from Telegram: on the page a plaque in any chat but analyst's, once
        self.assertEqual([(r["seq"], "analyst", None)], [(p["seq"], p["session"], p["at"]) for p in self.posted()])

    def test_a_pass_on_line_and_a_counter_are_not_sent(self):
        self.broken_task()
        for text in ("—", "— Готово 3 из 5, в работе 2.", "Готово 3 из 5, в работе 2.", "Done 3 of 5, 2 in progress",
                     "ok, на месте"):
            self.result(text)
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_a_reply_the_core_counts_to_the_owner_is_not_sent_again(self):
        self.broken_task()
        m = self.ev("message.received", None, {"to": "analyst", "text": "how is the report?", "channel": "telegram",
                                               "owner": True})
        self.ev("turn.started", "analyst", {"marker": f"m{m['seq']}"}, src="hook")
        r = self.ev("turn.result", "analyst", {"text": REPORT, "subtype": "success", "is_error": False}, src="host", after=60)
        self.assertEqual(r["seq"], main.state_at(r["seq"])["sessions"]["analyst"]["owner_reply"])   # the bot sends it itself
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_a_result_without_a_broken_task_is_not_sent(self):
        self.ev("session.requested", "analyst", {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli", "owner": True})
        self.ev("session.started", "analyst", {"session_id": "x"}, src="hook")
        self.result(REPORT)
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_a_result_long_after_the_break_is_not_sent(self):
        self.broken_task()
        self.result(REPORT, after=main.WINDOW + 60)
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_a_result_the_core_rejected_is_not_sent(self):
        self.broken_task()
        r = self.result(REPORT)
        self.ev("core.rejected", "analyst", {"of": r["seq"], "type": "turn.result", "reason": "test"})
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_the_first_start_does_not_replay_history(self):
        self.broken_task()
        self.result(REPORT)
        shutil.rmtree(os.path.join(STATE, "quiet-unread"), ignore_errors=True)
        fresh = main.start()
        fresh.step(now=self.ts)
        fresh.step(now=self.ts + 20)
        self.assertEqual([], self.spooled())

    def test_a_result_waiting_for_its_verdict_survives_a_restart(self):
        self.broken_task()
        r = self.result(REPORT)
        with mock.patch.object(main, "ask_child", side_effect=AssertionError("checked too early")):
            self.tail.step(now=self.ts)   # read, not yet settled: saved so that a restart reads it again
        again = main.start()
        again.step(now=self.ts)
        again.step(now=self.ts + 20)
        self.assertEqual([f"r{r['seq']}"], [s["data"]["id"] for s in self.spooled()])

    def page_talk(self, channel="web"):
        """The owner writes analyst on the page; analyst answers him there (his reply: the bot keeps it on the page) and
        passes the work to helper; helper's result wakes analyst again (a follow-up of the chain he started on the page)."""
        for name in ("analyst", "helper"):
            self.ev("session.requested", name, {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli", "owner": True})
            self.ev("session.started", name, {"session_id": name}, src="hook")
        m = self.ev("message.received", None, {"to": "analyst", "text": "put the plan into Figma", "channel": channel,
                                               "owner": True})
        self.ev("turn.started", "analyst", {"marker": f"m{m['seq']}"}, src="hook")
        d = self.ev("delegation.created", None, {"session": "helper", "for_session": "analyst", "context": "draw the plan",
                                                 "channel": "session", "owner": False, "sender": "analyst"})
        first = self.ev("turn.result", "analyst", {"text": "Взял, передал рисовать, пришлю ссылку.", "subtype": "success",
                                                   "is_error": False}, src="host", after=5)
        self.ev("turn.started", "helper", {"marker": f"m{d['seq']}"}, src="hook")
        done = self.ev("turn.result", "helper", {"text": "Plan is drawn, frame 12:34 in the file.", "subtype": "success",
                                                 "is_error": False}, src="host", after=30)
        self.ev("turn.started", "analyst", {"marker": f"m{done['seq']}x1"}, src="hook")   # the core hands helper's reply back
        return m, first

    def test_a_follow_up_of_a_page_talk_goes_to_telegram(self):
        m, first = self.page_talk()
        st = main.state_at(first["seq"])
        self.assertEqual(first["seq"], st["sessions"]["analyst"]["owner_reply"])   # his reply: the bot's own rule
        r = self.ev("turn.result", "analyst", {"text": REPORT, "subtype": "success", "is_error": False}, src="host",
                    after=20)
        sess = main.state_at(r["seq"])["sessions"]["analyst"]
        self.assertEqual((r["seq"], f"m{m['seq']}"), (sess.get("owner_out"), sess.get("turn_root")))
        self.assertNotEqual(r["seq"], sess.get("owner_reply"))   # the clean bot drops it: own page talk, not his reply
        self.run_tail()
        got = [s["data"] for s in self.spooled()]
        self.assertEqual([{"id": f"r{r['seq']}", "title": "analyst · put the plan into Figma", "text": REPORT,
                           "session": "analyst", "push": False}], got)   # helper's own result and the first reply: not sent

    def test_a_follow_up_of_a_telegram_talk_is_left_to_the_bot(self):
        self.page_talk(channel="telegram")
        r = self.ev("turn.result", "analyst", {"text": REPORT, "subtype": "success", "is_error": False}, src="host", after=20)
        self.run_tail()
        self.assertEqual([], self.spooled())
        # on the page it is a plaque in any chat but analyst's own: his word has no chat on the page
        self.assertEqual([{"kind": "late", "seq": r["seq"], "session": "analyst", "at": None, "head": REPORT,
                           "words": "put the plan into Figma"}], self.posted())
        main.start().step(now=self.ts + 30)   # a restart: posted once
        self.tail.mine.update(offset=0, seq=0)
        self.run_tail()
        self.assertEqual(1, len(self.posted()))

    def test_a_state_saved_before_plaques_still_posts(self):
        """state.json of 0.8.0 has no "posted": a late result is posted, not a KeyError on every read."""
        self.page_talk(channel="telegram")
        self.run_tail()
        main.save({k: v for k, v in self.tail.mine.items() if k != "posted"})
        self.assertNotIn("posted", main.load())   # as on a hub updated from 0.8.0
        self.tail = main.start()
        r = self.ev("turn.result", "analyst", {"text": REPORT, "subtype": "success", "is_error": False}, src="host", after=20)
        self.run_tail()
        self.assertEqual([r["seq"]], [p["seq"] for p in self.posted()])

    def test_a_follow_up_in_the_chat_of_his_word_gets_no_plaque(self):
        self.page_talk()
        self.ev("turn.result", "analyst", {"text": REPORT, "subtype": "success", "is_error": False}, src="host", after=20)
        self.run_tail()
        self.assertEqual([], self.posted())   # he said it in analyst's chat: the result is right there

    def test_a_later_result_of_his_task_goes_to_the_chat_of_his_word(self):
        """The owner writes boss on the page; boss gives helper his task; helper's first result is his task's reply (the
        core puts it into boss's chat as a reply line); helper's next result, woken by boss, shows nowhere but helper's
        own chat: a plaque in boss's chat."""
        for name in ("boss", "helper"):
            self.ev("session.requested", name, {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli", "owner": True})
            self.ev("session.started", name, {"session_id": name}, src="hook")
        m = self.ev("message.received", None, {"to": "boss", "text": "a table of 100 comments", "channel": "web",
                                               "owner": True})
        self.ev("turn.started", "boss", {"marker": f"m{m['seq']}"}, src="hook")
        d = self.ev("delegation.created", None, {"session": "helper", "for": f"m{m['seq']}", "context": "the table",
                                                 "channel": "session", "owner": False, "sender": "boss"})
        self.ev("turn.result", "boss", {"text": "Отдал таблицу, пришлю, как будет готова.", "subtype": "success",
                                        "is_error": False}, src="host", after=5)
        self.ev("turn.started", "helper", {"marker": f"m{d['seq']}"}, src="hook")
        first = self.ev("turn.result", "helper", {"text": "Таблица на 130 комментариев готова, файл рядом.",
                                                  "subtype": "success", "is_error": False}, src="host", after=30)
        st = main.state_at(first["seq"])
        self.assertEqual(first["seq"], st["delegations"][f"d{d['seq']}"].get("replied_seq"))   # the core's reply line
        w = self.ev("message.received", None, {"to": "helper", "text": "fix line 36", "about": f"d{d['seq']}",
                                               "channel": "session", "owner": False, "sender": "boss"})
        self.ev("turn.started", "helper", {"marker": f"m{w['seq']}"}, src="hook")
        r = self.ev("turn.result", "helper", {"text": "Поправил строку 36, таблица готова.\nФайл: table.xlsx",
                                              "subtype": "success", "is_error": False}, src="host", after=30)
        self.run_tail()
        self.assertEqual([{"kind": "late", "seq": r["seq"], "session": "helper", "at": "boss",
                           "head": "Поправил строку 36, таблица готова.", "words": "a table of 100 comments"}], self.posted())

    def test_the_first_reply_to_his_page_word_stays_on_the_page(self):
        self.page_talk()
        self.run_tail()
        self.assertEqual([], self.spooled())   # he is on the page: his reply and helper's result are not sent

    def hubs_task(self):
        """The owner speaks to the hub from Telegram; the hub passes his word on to analyst as his task (as on 26.11)."""
        for name, kind in (("hub-core", "hub"), ("analyst", "work")):
            self.ev("session.requested", name, {"cwd": TMP, "kind": kind, "role": "agent", "channel": "cli", "owner": True})
            self.ev("session.started", name, {"session_id": name}, src="hook")
        m = self.ev("message.received", None, {"text": "what of my edits is live?", "channel": "telegram", "owner": True})
        d = self.ev("delegation.created", None, {"session": "analyst", "for": f"m{m['seq']}", "for_session": None,
                                                 "context": "check the edits", "channel": "session", "owner": False,
                                                 "sender": "hub-core"})
        self.ev("turn.started", "analyst", {"marker": f"m{d['seq']}"}, src="hook")
        return d

    def test_a_result_after_the_session_closed_his_task_goes_to_telegram(self):
        """26.11: the session closed his task itself (`hub task done`) and then answered: the core ties no reply to a
        closed task, the bot sends it nowhere, he asked from Telegram and got nothing."""
        d = self.hubs_task()
        self.ev("task.noted", f"d{d['seq']}", {"text": "checked", "channel": "session", "owner": False,
                                               "sender": "analyst"}, src="session", after=20)
        self.ev("delegation.done", f"d{d['seq']}", {"channel": "session", "owner": False, "sender": "analyst"},
                src="session")
        r = self.ev("turn.result", "analyst", {"text": REPORT, "subtype": "success", "is_error": False}, src="host",
                    after=7)
        st = main.state_at(r["seq"])
        task, sess = st["delegations"][f"d{d['seq']}"], st["sessions"]["analyst"]
        self.assertEqual(("done", None, None), (task["state"], task.get("reply"), task.get("replied_seq")))
        self.assertEqual(r["seq"], sess.get("owner_out"))
        self.assertNotEqual(r["seq"], sess.get("owner_reply"))   # the core does not send it
        self.run_tail()
        self.assertEqual([{"id": f"r{r['seq']}", "title": "analyst · what of my edits is live?", "text": REPORT,
                           "session": "analyst", "push": False}], [s["data"] for s in self.spooled()])
        self.assertEqual([(r["seq"], None)], [(p["seq"], p["at"]) for p in self.posted()])   # the plaque, once
        self.tail.mine.update(offset=0, seq=0)   # a reread: no second notice, no second plaque
        self.run_tail()
        self.assertEqual((1, 1), (len(self.spooled()), len(self.posted())))

    def interim_then_plugin_turn(self):
        """07.12: an interim result of the turn on his task went to Telegram as the task's reply (replied_seq); a later turn,
        woken by a plugin (another hub's answer), starts."""
        d = self.hubs_task()
        interim = self.ev("turn.result", "analyst", {"text": "Пришлю план, когда они ответят: " + REPORT,
                                                     "subtype": "success", "is_error": False}, src="host", after=20)
        self.assertEqual(interim["seq"], main.state_at(interim["seq"])["delegations"][f"d{d['seq']}"].get("replied_seq"))
        return d

    def plugin_wakes(self):
        m = self.ev("message.received", None, {"to": "analyst", "text": "answer of the other hub", "channel": "session",
                                               "owner": False, "sender": "hub-sync-chats"}, after=300)
        self.ev("turn.started", "analyst", {"marker": f"m{m['seq']}"}, src="hook")

    def test_a_final_result_after_an_interim_reply_and_done_in_a_plugin_turn_goes_to_telegram(self):
        d = self.interim_then_plugin_turn()
        self.plugin_wakes()
        self.ev("delegation.done", f"d{d['seq']}", {"channel": "session", "owner": False, "sender": "analyst"},
                src="session", after=10)
        final = "План готов: " + REPORT
        r = self.ev("turn.result", "analyst", {"text": final, "subtype": "success", "is_error": False}, src="host", after=9)
        st = main.state_at(r["seq"])
        self.assertEqual(r["seq"], st["sessions"]["analyst"].get("owner_out"))
        self.assertNotEqual(r["seq"], st["sessions"]["analyst"].get("owner_reply"))
        self.assertNotEqual(r["seq"], st["delegations"][f"d{d['seq']}"].get("replied_seq"))
        self.run_tail()
        self.assertEqual([f"r{r['seq']}"], [s["data"]["id"] for s in self.spooled() if final in s["data"]["text"]])

    def test_done_in_an_earlier_turn_leaves_the_next_result_alone(self):
        d = self.interim_then_plugin_turn()
        self.ev("delegation.done", f"d{d['seq']}", {"channel": "session", "owner": False, "sender": "analyst"},
                src="session", after=10)
        self.plugin_wakes()
        r = self.ev("turn.result", "analyst", {"text": "Другое: " + REPORT, "subtype": "success", "is_error": False},
                    src="host", after=9)
        self.assertEqual(r["seq"], main.state_at(r["seq"])["sessions"]["analyst"].get("owner_out"))
        self.assertIsNone(main.important(main.state_at(r["seq"]), r))

    def test_a_result_his_task_took_as_its_reply_is_left_to_the_bot(self):
        d = self.hubs_task()
        r = self.ev("turn.result", "analyst", {"text": REPORT, "subtype": "success", "is_error": False}, src="host",
                    after=20)
        self.ev("delegation.done", f"d{d['seq']}", {"channel": "session", "owner": False, "sender": "analyst"},
                src="session")
        self.assertEqual(r["seq"], main.state_at(r["seq"])["delegations"][f"d{d['seq']}"].get("replied_seq"))
        self.run_tail()
        self.assertEqual([], self.spooled())


WAIT = "владелец: посмотреть тестовую сцену перед генерацией"
SHOWN = "Тестовая сцена готова, посмотри ролик, прежде чем запускать генерацию.\nФайл: test-v1.mp4"


class OwnerWait(Journal):
    """A result while the session waits for the owner (`hub wait "владелец: …"`): it pings him once, with sound."""

    def owner_task(self):
        """The owner gives analyst a task from Telegram; its turn is running (as hub-launch at 11:44 on 20.11)."""
        self.ev("session.requested", "analyst", {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli", "owner": True})
        self.ev("session.started", "analyst", {"session_id": "x"}, src="hook")
        m = self.ev("message.received", None, {"to": "analyst", "text": "make a test scene", "channel": "telegram",
                                               "owner": True})
        d = self.ev("delegation.created", None, {"session": "analyst", "for": f"m{m['seq']}", "channel": "cli",
                                                  "owner": True, "words": "make a test scene"})
        self.ev("turn.started", "analyst", {"marker": f"m{d['seq']}"}, src="hook")
        return d

    def wait(self, what=WAIT, label="ab12"):
        """`hub wait` in the turn: two checks of one wait, as bin/hub writes them."""
        for n in (1, 2):
            self.ev("schedule.set", f"analyst-wait-{label}-{n}",
                    {"session": "analyst", "at": self.ts + 600 * n, "prompt": f"[waiting for reply] {what}. Check now.",
                     "wait": what, "channel": "session", "owner": False, "sender": "analyst"}, src="session")
        return f"analyst-wait-{label}"

    def answer(self, text=SHOWN, after=30.0):
        return self.ev("turn.result", "analyst", {"text": text, "subtype": "success", "is_error": False}, src="host",
                       after=after)

    def notices(self):
        return [s["data"] for s in self.spooled()]

    def test_the_reply_of_his_task_while_it_waits_for_him_pings_him(self):
        """The case of 20.11 11:44: the core sends the reply itself (his task), the plugin adds one short ping."""
        d = self.owner_task()
        self.wait()
        r = self.answer()
        st = main.state_at(r["seq"])
        self.assertEqual(r["seq"], st["delegations"][f"d{d['seq']}"].get("replied_seq"))   # the bot sends the reply itself
        self.run_tail()
        self.assertEqual([{"id": f"w{r['seq']}", "title": "👀 Waits for you: Тестовая сцена готова, посмотри ролик, "
                           "прежде чем запускать генерацию.", "text": WAIT, "session": "analyst", "push": False}],
                         self.notices())
        self.assertEqual([{"kind": "wait", "seq": r["seq"], "session": "analyst", "at": None,
                           "head": "Тестовая сцена готова, посмотри ролик, прежде чем запускать генерацию.",
                           "words": WAIT}], self.plaques())
        # a reread, a restart: no second ping
        self.tail.mine.update(offset=0, seq=0)
        self.run_tail()
        main.start().step(now=self.ts + 20)
        self.assertEqual(1, len(self.spooled()))
        self.assertEqual(1, len(self.plaques()))

    def plaques(self):
        """The posts of the channel but the list of open waits (kind "waits", the session rows' marks)."""
        return [p for p in self.posted() if p["kind"] != "waits"]

    def test_the_owners_language_names_the_ping(self):
        self.owner_task()
        self.wait()
        r = self.answer()
        with mock.patch("core.i18n.state_lang", return_value="ru"):
            got = main.check(r["seq"])
        self.assertTrue(got["wait"]["notice"]["title"].startswith("👀 Ждёт тебя: Тестовая сцена"), got)

    def test_a_reply_without_a_wait_is_not_pinged(self):
        self.owner_task()
        self.answer()
        self.run_tail()
        self.assertEqual([], self.spooled())
        self.assertEqual([], self.posted())

    def test_a_wait_of_someone_else_is_not_pinged(self):
        self.owner_task()
        self.wait("analyst-helper: ответ по таблице, потом владельцу")
        self.answer()
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_a_second_result_under_the_same_wait_does_not_ping_again(self):
        self.owner_task()
        self.wait()
        r = self.answer()
        self.ev("message.received", None, {"to": "analyst", "text": "check the log", "channel": "session", "owner": False,
                                           "sender": "hub"})
        self.ev("turn.started", "analyst", {"marker": f"m{self.seq}"}, src="hook")
        self.answer("Лог проверил, сцена та же, жду твоего взгляда на ролик.")
        self.run_tail()
        self.assertEqual([f"w{r['seq']}"], [n["id"] for n in self.notices()])

    def test_a_new_wait_pings_again(self):
        self.owner_task()
        self.wait()
        self.answer()
        self.ev("turn.started", "analyst", {"marker": f"m{self.seq}"}, src="hook")
        self.wait("владелец: выбрать один из трёх вариантов", label="cd34")
        r = self.answer("Сделал три варианта сцены, выбери один.")
        self.run_tail()
        self.assertEqual(2, len(self.notices()))
        self.assertEqual(f"w{r['seq']}", self.notices()[-1]["id"])

    def test_a_wait_done_before_the_result_is_not_pinged(self):
        self.owner_task()
        job = self.wait()
        for n in (1, 2):
            self.ev("schedule.remove_requested", f"{job}-{n}", {"channel": "session", "owner": False, "sender": "analyst"},
                    src="session")
        self.assertEqual({"removed"}, {main.state_at(self.seq)["schedule"][f"{job}-{n}"]["state"] for n in (1, 2)})
        self.answer()
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_a_result_the_bot_does_not_send_comes_whole_once(self):
        """The owner's task broke; the late result (0.8.0 sends it as r<seq>) waits for him: one notice, the whole text."""
        self.broken_task()
        self.ev("turn.started", "analyst", {"marker": f"m{self.seq}"}, src="hook")
        self.wait()
        r = self.answer(REPORT)
        self.run_tail()
        self.assertEqual([{"id": f"w{r['seq']}", "title": "👀 Waits for you: " + REPORT, "text": REPORT,
                           "session": "analyst", "push": False}], self.notices())

    def watch(self, ask="Посмотри ролик и скажи, запускать ли генерацию"):
        return self.ev("watch.needs_owner", "analyst", {"p": 1.0, "ask": ask, "text": SHOWN, "seen_at": self.ts,
                                                        "channel": "cli", "owner": True}, src="watch", after=5)

    def next_turn(self, after=None):
        """A later turn of the same talk, past AGAIN: its result does not ping again under the same wait."""
        self.ev("turn.started", "analyst", {}, src="hook", after=main.AGAIN if after is None else after)
        return self.answer("Поправил сцену, ролик тот же, жду твоего взгляда.")

    def test_the_watchdogs_mark_pings_once_per_result(self):
        self.owner_task()
        self.wait()
        r = self.answer()
        self.next_turn()
        w = self.watch()
        self.assertIn("attention", main.state_at(w["seq"])["sessions"]["analyst"])   # the core took the mark
        self.watch("Ещё раз: запускать?")   # the same result: no second ping
        self.run_tail()
        self.assertEqual([f"w{r['seq']}", f"w{w['seq']}"], [n["id"] for n in self.notices()])
        self.assertEqual({"id": f"w{w['seq']}", "title": "👀 Waits for you: Посмотри ролик и скажи, запускать ли "
                          "генерацию", "text": SHOWN, "session": "analyst", "push": False}, self.notices()[-1])

    def test_a_mark_without_his_wait_is_a_guess_and_does_not_ping(self):
        """The owner on 20.11 (m923575, "why did it come to me in Telegram?"): the watchdog's mark without a question
        form is a guess; on his task it pings only while a `hub wait` of the session waits for him."""
        self.owner_task()
        self.answer()
        self.watch()
        self.run_tail()
        self.assertEqual([], self.spooled())
        self.assertEqual([], self.posted())

    def others_task(self, wait=False, text=None):
        """The case of 20.11 18:51 (journal 923208-923245): a writer gives a line of the interface to the session that
        asked for it (its task, --for-session); the watchdog marks the result as waiting for the owner: the mark."""
        self.ev("session.requested", "analyst", {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli", "owner": True})
        self.ev("session.started", "analyst", {"session_id": "x"}, src="hook")
        self.ev("session.requested", "builder", {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli",
                                                 "owner": True})
        self.ev("session.started", "builder", {"session_id": "y"}, src="hook")
        root = self.ev("message.received", None, {"to": "builder", "text": "make the send page", "channel": "web",
                                                  "owner": True})
        d = self.ev("delegation.created", None, {"session": "analyst", "for_session": "builder", "root": f"m{root['seq']}",
                                                  "context": "One line of the interface: a hint under a stuck post.",
                                                  "channel": "session", "owner": False, "sender": "builder"},
                    src="session")
        if wait:
            self.wait()
        self.ev("turn.started", "analyst", {"marker": f"m{d['seq']}"}, src="hook")
        self.assertEqual("builder", main.state_at(self.seq)["delegations"][f"d{d['seq']}"]["for_session"])
        r = self.answer(text or "«Хаб не отвечает: нажми «Вернуть в очередь» выше»\nКнопку называю прямо, чтобы подсказка "
                        "вела к ней.")
        if text:
            return r
        w = self.watch("Нажмите кнопку «Вернуть в очередь» выше.")
        self.assertIn("attention", main.state_at(w["seq"])["sessions"]["analyst"])   # the core took the mark
        return w

    def test_a_mark_on_another_sessions_task_does_not_ping(self):
        self.others_task()
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_a_mark_on_another_sessions_task_is_not_his_even_under_his_wait(self):
        """Not at all (m923604): a wait for him makes no guess about another session's task his."""
        w = self.others_task(wait=True)
        self.assertIsNone(main.check(w["seq"])["wait"])

    def test_the_watchdogs_mark_after_a_wait_ping_is_not_sent(self):
        self.owner_task()
        self.wait()
        r = self.answer()
        self.watch()
        self.run_tail()
        self.assertEqual([f"w{r['seq']}"], [n["id"] for n in self.notices()])

    def test_the_watchdogs_marks_of_a_busy_talk_ping_once_in_a_while(self):
        """review-briefly on 20.11 12:11-12:18: a mark on every turn of a live talk, one ping per AGAIN."""
        self.owner_task()
        self.wait()
        r = self.answer()
        first = None
        for after in (main.AGAIN, 60.0, 60.0, main.AGAIN):
            self.next_turn(after)
            last = self.watch()
            first = first or last
        self.run_tail()
        self.assertEqual([f"w{r['seq']}", f"w{first['seq']}", f"w{last['seq']}"], [n["id"] for n in self.notices()])

    def test_a_rejected_mark_is_not_sent(self):
        self.owner_task()
        self.answer()
        w = self.watch()
        self.ev("core.rejected", "analyst", {"of": w["seq"], "type": "watch.needs_owner", "reason": "test"})
        self.run_tail()
        self.assertEqual([], self.spooled())


NEED = "Сцена собрана, черновик ролика лежит рядом с проектом.\n\n**Нужно от тебя:** «да» на полный рендер"
NEEDED = "«да» на полный рендер"


class NeedLine(OwnerWait):
    """A result to the owner with a line "Нужно от тебя: …" waits for him as a `hub wait` for him does (the owner on
    01.12, m1074493: "important notices wait for me, and I do not see that they wait"; a direction session wrote such lines)."""

    def test_a_need_line_in_a_result_to_him_pings_him(self):
        self.owner_task()
        r = self.answer(NEED)
        self.run_tail()
        # the bot sent the reply of his task itself: the ping names what is needed, under the result's first line
        self.assertEqual([{"id": f"w{r['seq']}", "title": "👀 Waits for you: " + NEEDED,
                           "text": "Сцена собрана, черновик ролика лежит рядом с проектом.", "session": "analyst",
                           "push": False}], self.notices())
        self.assertEqual("wait", self.plaques()[0]["kind"])
        self.assertEqual(NEEDED, self.plaques()[0]["words"])

    def test_the_forms_of_the_need_line(self):
        for text, want in (("Готово.\nНужно от тебя: выбрать вариант", "выбрать вариант"),
                           ("Готово.\n**Нужно от тебя:** выбрать вариант", "выбрать вариант"),
                           ("Готово.\n- **Нужно от тебя**: выбрать `v2` или v3.", "выбрать v2 или v3."),
                           ("Готово.\n> нужно от тебя: ок на выкат", "ок на выкат"),
                           ("Done.\nNeeds from you: pick one of the three", "pick one of the three"),
                           ("Done.\n__Need from you:__ a yes", "a yes"),
                           ("Готово.\nНужно от тебя:\n- посмотреть ролик\n- выбрать музыку", "посмотреть ролик"),
                           ("Готово.\nНужно от тебя: ничего", None),
                           ("Готово.\nНужно от тебя: —", None),
                           ("Готово, тут нужно от тебя: ничего не ждём", None),
                           ("Готово, ничего не нужно.", None)):
            self.assertEqual(want, main.need_line(text), text)

    def test_a_result_with_nothing_needed_is_not_pinged(self):
        self.owner_task()
        self.answer("Ролик собран и отправлен коллеге.\nНужно от тебя: ничего")
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_a_need_line_on_another_sessions_task_does_not_ping(self):
        """As the watchdog's mark (20.11, m923575): a turn on another session's task is not his."""
        r = self.others_task(text="Строка готова: «Нажми „Вернуть в очередь“».\nНужно от тебя: выбрать формулировку")
        self.assertIsNone(main.check(r["seq"])["wait"])
        self.run_tail()
        self.assertEqual([], self.spooled())

    def test_the_owners_language_names_the_need_ping(self):
        self.owner_task()
        r = self.answer(NEED)
        with mock.patch("core.i18n.state_lang", return_value="ru"):
            got = main.check(r["seq"])
        self.assertEqual("👀 Ждёт тебя: " + NEEDED, got["wait"]["notice"]["title"])


WED =1_799_836_200.0   # Wed 13.01.2027 10:30 UTC: a work day, the tests' clock is UTC


class Repeat(OwnerWait):
    """A ping stays open while the owner says nothing: it comes again every 30 minutes of a work day, 10:00-19:00, with no
    cap (the owner on 01.12, q1075429; it was every 2 hours, up to 4 times); his word to the session, a reaction, a card
    answer, `hub wait done`, a mark dropped by a new turn or a new result without the need line end it."""

    def setUp(self):
        super().setUp()
        self.ts = WED
        zone = mock.patch.object(main, "ZONE", main.datetime.timezone.utc)
        zone.start()
        self.addCleanup(zone.stop)
        with open(os.path.join(STATE, "workcal-2027.json"), "w", encoding="utf-8") as f:
            json.dump({"year": 2027, "off": ["01-16", "01-17", "01-18"]}, f)   # a weekend and a Monday holiday

    def pinged(self):
        self.owner_task()
        self.wait()
        r = self.answer()
        self.run_tail()
        self.assertEqual([f"w{r['seq']}"], [n["id"] for n in self.notices()])
        return r

    def clock(self, hours, every=600):
        """The tail runs for hours more: [(hour UTC, id)] of what it sent."""
        got, end, t = [], self.ts + hours * 3600, self.ts
        while t < end:
            t += every
            got += [(main.datetime.datetime.fromtimestamp(t, main.datetime.timezone.utc).strftime("%a %H:%M"), n["id"])
                     for n in self.tail.step(now=t)]
        self.ts = t
        return got

    def test_a_silent_owner_is_pinged_again_every_thirty_minutes_with_no_cap(self):
        """Replaces "every two hours, up to four times" (0.9.3-0.9.6): the owner chose every 30 minutes until he answers
        (01.12, q1075429)."""
        r = self.pinged()
        w = f"w{r['seq']}"
        got = self.clock(30)
        wed = ["11:10", "11:40", "12:10", "12:40", "13:10", "13:40", "14:10", "14:40", "15:10", "15:40", "16:10", "16:40",
               "17:10", "17:40", "18:10", "18:40"]
        thu = ["10:00", "10:30", "11:00", "11:30", "12:00", "12:30", "13:00", "13:30", "14:00", "14:30", "15:00", "15:30",
               "16:00", "16:30"]
        want = ["Wed " + h for h in wed] + ["Thu " + h for h in thu]
        self.assertEqual([(t, f"{w}.{n}") for n, t in enumerate(want, 1)], got)
        again = self.notices()[1]
        self.assertEqual((self.notices()[0]["title"], "analyst: " + WAIT, "analyst", False),
                         (again["title"], again["text"], again["session"], again["push"]))

    def test_evening_and_days_off_wait_for_ten_in_the_morning(self):
        self.ts = WED + 2 * 86400 + 7 * 3600   # Fri 17:30
        r = self.pinged()
        w = f"w{r['seq']}"
        got = self.clock(4 * 24 + 1)
        self.assertEqual([("Fri 18:10", w + ".1"), ("Fri 18:40", w + ".2"), ("Tue 10:00", w + ".3"),
                          ("Tue 10:30", w + ".4")], got[:4])
        self.assertEqual({"Fri", "Tue"}, {t.split()[0] for t, _ in got})   # Sat, Sun and the Monday holiday are off

    def test_his_word_to_the_session_stops_the_pings(self):
        self.pinged()
        self.ev("message.received", None, {"to": "analyst", "text": "смотрю", "channel": "telegram", "owner": True},
                after=600)
        self.assertEqual([], self.clock(48))

    def test_his_reaction_to_its_post_stops_the_pings(self):
        r = self.pinged()
        self.ev("message.reacted", None, {"target": str(r["seq"]), "session": "analyst", "emoji": "👍",
                                          "channel": "web", "owner": True}, src="web", after=600)
        self.assertEqual([], self.clock(48))

    def test_a_relayed_word_of_his_stops_the_pings(self):
        self.pinged()
        self.ev("message.received", None, {"to": "analyst", "text": "владелец: годится", "for": "m1",
                                           "channel": "session", "owner": False, "sender": "hub"}, after=600)
        self.assertEqual([], self.clock(48))

    def test_wait_done_stops_the_pings(self):
        r = self.pinged()
        self.assertEqual([("Wed 11:10", f"w{r['seq']}.1")], self.clock(0.7))
        for n in (1, 2):
            self.ev("schedule.remove_requested", f"analyst-wait-ab12-{n}",
                    {"channel": "session", "owner": False, "sender": "analyst"}, src="session", after=60)
        self.assertEqual([], self.clock(48))

    def tool(self, command, after=60):
        return self.ev("turn.tool", "analyst", {"id": f"toolu_{self.seq}", "name": "Bash", "input": {"command": command}},
                       src="host", after=after)

    def checks_run(self):
        """Both checks of the wait ran (state done): no active check is left for `hub wait done` to remove."""
        for n in (1, 2):
            job = main.state_at(self.seq)["schedule"][f"analyst-wait-ab12-{n}"]
            self.ev("schedule.due", job["id"], {"slot": job["at"]}, after=max(1.0, job["at"] - 30 - self.ts))
        self.assertEqual({"done"}, {main.state_at(self.seq)["schedule"][f"analyst-wait-ab12-{n}"]["state"] for n in (1, 2)})

    def test_wait_done_after_the_checks_ran_stops_the_pings(self):
        """The case of 03.12: both checks of a `hub wait` had run (done), then the session ran `hub wait done 449b`; the core
        removes only active checks, no event came, and the ping came every 30 minutes for a wait that was gone."""
        self.pinged()
        self.checks_run()
        self.assertTrue(self.clock(0.7))   # it repeats while nothing took the wait off
        self.tool("hub wait done ab12 2>&1 | tail -1; hub direction x task edit T -s Done 2>&1 | tail -1")
        self.assertEqual([], self.clock(48))

    def test_wait_done_by_a_piece_of_the_text_or_without_a_label_stops_the_pings(self):
        for command in ('hub wait done "тестовую сцену"', "cd /x && hub wait done", "hub wait done 2>&1"):
            self.setUp()
            self.pinged()
            self.checks_run()
            self.tool(command)
            self.assertEqual([], self.clock(2), command)

    def test_wait_done_of_another_wait_does_not_stop_the_pings(self):
        self.pinged()
        self.checks_run()
        self.tool("hub wait done cd34")
        self.assertTrue(self.clock(1.2))
        self.tool('hub wait done "что-то другое"')
        self.assertTrue(self.clock(1.2))

    def test_wait_done_of_another_session_does_not_stop_the_pings(self):
        self.pinged()
        self.checks_run()
        self.ev("turn.tool", "builder", {"id": "t1", "name": "Bash", "input": {"command": "hub wait done ab12"}},
                src="host")
        self.assertTrue(self.clock(1.2))

    def test_a_need_line_goes_on_when_its_hub_wait_is_taken_off(self):
        self.pinged()
        self.checks_run()
        self.ev("turn.started", "analyst", {}, src="hook", after=60)
        r2 = self.answer(NEED)
        self.run_tail()
        self.tool("hub wait done")   # the wait is off, "Нужно от тебя" still stands
        got = self.clock(0.7)
        self.assertEqual([f"w{r2['seq']}.1"], [i for _, i in got])
        self.assertEqual("analyst: " + NEEDED, self.notices()[-1]["text"])

    def test_a_word_of_his_to_another_session_does_not_stop_them(self):
        self.pinged()
        self.ev("message.received", None, {"to": "hub", "text": "что нового?", "channel": "telegram", "owner": True},
                after=600)
        self.assertEqual(6, len(self.clock(3)))

    def test_a_mark_pings_again_until_a_new_turn_drops_it(self):
        self.owner_task()
        self.wait()
        self.answer()
        self.next_turn()
        w = self.watch()
        self.run_tail()
        self.assertEqual(f"w{w['seq']}", self.notices()[-1]["id"])
        self.assertEqual([("Wed 11:26", f"w{w['seq']}.1")], self.clock(0.7))
        self.ev("turn.started", "analyst", {}, src="hook", after=60)
        self.answer("Сделал без тебя, ничего не нужно.")   # the mark is gone with the new turn
        self.assertEqual([], self.clock(48))

    def test_a_restart_keeps_the_pings_going(self):
        r = self.pinged()
        self.tail = main.start()
        self.assertEqual(f"w{r['seq']}.1", self.clock(1)[0][1])

    def test_a_new_wait_takes_the_place_of_the_old_one(self):
        self.pinged()
        self.ev("turn.started", "analyst", {}, src="hook", after=600)
        self.wait("владелец: выбрать один из трёх вариантов", label="cd34")
        r = self.answer("Сделал три варианта сцены, выбери один.")
        self.run_tail()
        got = self.clock(3)
        self.assertEqual([f"w{r['seq']}.{n}" for n in range(1, 6)], [i for _, i in got])

    def test_a_need_line_waits_until_a_result_without_it(self):
        self.owner_task()
        r = self.answer(NEED)
        self.run_tail()
        self.assertEqual([("Wed 11:10", f"w{r['seq']}.1")], self.clock(0.7))
        self.assertEqual("analyst: " + NEEDED, self.notices()[-1]["text"])
        self.ev("turn.started", "analyst", {}, src="hook", after=60)
        r2 = self.answer("Полный рендер запустил сам, ролик пришлю, как будет готов.")
        self.assertEqual(r2["seq"], main.state_at(r2["seq"])["sessions"]["analyst"]["owner_out"])   # a result to him
        self.assertEqual([], self.clock(48))

    def test_the_same_need_line_in_the_next_result_keeps_waiting_with_no_new_ping(self):
        self.owner_task()
        r = self.answer(NEED)
        self.run_tail()
        self.ev("turn.started", "analyst", {}, src="hook", after=60)
        self.answer("Поправил свет в черновике.\nНужно от тебя: «да» на полный рендер")
        got = self.clock(1)
        self.assertEqual([f"w{r['seq']}", f"w{r['seq']}.1", f"w{r['seq']}.2"], [n["id"] for n in self.notices()], got)

    def test_a_need_line_pings_though_its_hub_wait_was_pinged_already(self):
        """01.12 replay: a direction session held a `hub wait` for him all day, pinged once in the morning; he talked to it, and
        each new result asked him "«да» на полный рендер" again - none pinged, the wait counted as pinged already."""
        r = self.pinged()
        m = self.ev("message.received", None, {"to": "analyst", "text": "покажи черновик", "channel": "telegram",
                                               "owner": True}, after=600)
        self.ev("turn.started", "analyst", {"marker": f"m{m['seq']}"}, src="hook", after=60)
        r2 = self.answer(NEED)
        self.run_tail()
        self.assertEqual([f"w{r['seq']}", f"w{r2['seq']}"], [n["id"] for n in self.notices()])
        self.assertEqual("👀 Ждёт тебя: " + NEEDED, self.notices()[-1]["title"])   # his Russian word: the hub's language
        self.assertEqual(f"w{r2['seq']}.1", self.clock(0.7)[0][1])

    def test_a_result_without_the_need_line_leaves_the_hub_wait_repeating(self):
        r = self.pinged()
        self.ev("turn.started", "analyst", {}, src="hook", after=60)
        r2 = self.answer(NEED)
        self.run_tail()
        self.assertEqual(f"w{r2['seq']}", self.notices()[-1]["id"])
        self.ev("turn.started", "analyst", {}, src="hook", after=60)
        self.answer("Поправил свет в черновике, жду тебя по-прежнему.")   # its `hub wait` for him is still on
        got = self.clock(1)
        self.assertEqual([f"w{r2['seq']}.1", f"w{r2['seq']}.2"], [i for _, i in got])
        self.assertEqual("analyst: " + WAIT, self.notices()[-1]["text"])   # the wait it stands for now

    def second(self, name="builder"):
        """A second session with a task of his and a need line in its reply, a minute later."""
        self.ev("session.requested", name, {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli", "owner": True})
        self.ev("session.started", name, {"session_id": "z"}, src="hook")
        m = self.ev("message.received", None, {"to": name, "text": "make the page", "channel": "telegram", "owner": True})
        d = self.ev("delegation.created", None, {"session": name, "for": f"m{m['seq']}", "channel": "cli", "owner": True,
                                                  "words": "make the page"})
        self.ev("turn.started", name, {"marker": f"m{d['seq']}"}, src="hook")
        return self.ev("turn.result", name, {"text": "Страница готова.\nНужно от тебя: выбрать цвет кнопки",
                                             "subtype": "success", "is_error": False}, src="host", after=60)

    def test_one_message_names_all_that_wait_for_him(self):
        self.pinged()
        b = self.second()
        self.run_tail()
        self.assertEqual(f"w{b['seq']}", self.notices()[-1]["id"])
        got = self.clock(0.7)
        self.assertEqual(1, len(got), got)
        one = self.notices()[-1]
        self.assertEqual({"id": one["id"], "title": "👀 Waiting for you: 2",
                          "text": f"1) `analyst`: {WAIT}\n2) `builder`: выбрать цвет кнопки", "push": False}, one)
        self.assertTrue(one["id"].startswith("all"), one)
        # his word to one of them: the other one goes on alone, in the old form
        self.ev("message.received", None, {"to": "builder", "text": "синий", "channel": "telegram", "owner": True})
        got = self.clock(0.5)
        self.assertEqual(1, len(got), got)
        self.assertEqual("analyst: " + WAIT, self.notices()[-1]["text"])
        self.assertTrue(self.notices()[-1]["id"].endswith(".2"))   # the list counted as its repeat

    def card(self, question="Запускать полный рендер ролика?"):
        """A card of analyst to the owner (AskUserQuestion), open."""
        self.ev("session.requested", "analyst", {"cwd": TMP, "kind": "work", "role": "agent", "channel": "cli", "owner": True})
        self.ev("session.started", "analyst", {"session_id": "x"}, src="hook")
        self.ev("turn.started", "analyst", {}, src="hook")
        c = self.ev("permission.requested", "analyst", {
            "request_id": "rq1", "tool": "AskUserQuestion", "interactive": True,
            "input": {"questions": [{"question": question, "header": "Рендер",
                                     "options": [{"label": "Да"}, {"label": "Нет"}]}]}}, src="host")
        from core import owner
        self.assertEqual(["q:analyst:rq1"], [q[0] for q in owner.questions(main.state_at(c["seq"]), c["ts"])])
        return c

    def test_an_open_card_comes_again_between_the_cores_reminders(self):
        """The core reminds of a card at 30 minutes, 3 hours and the next morning; the plugin fills the gaps to every
        30 minutes, never within SLACK of a reminder of the core."""
        c = self.card()
        self.run_tail()
        self.assertEqual([], self.clock(0.5))   # the core's own reminder is due at 30 minutes
        self.ev("timer.fired", "q:analyst:rq1", {"n": 1}, after=1)   # hubd writes it at since + 30 min
        got = self.clock(2.6)
        at = [main.datetime.datetime.strptime(t, "%a %H:%M") for t, _ in got]
        self.assertGreaterEqual(len(got), 3, got)
        self.assertTrue(all(b - a >= main.datetime.timedelta(minutes=30) for a, b in zip(at, at[1:])), got)
        first = (main.datetime.datetime.fromtimestamp(c["ts"], main.datetime.timezone.utc).replace(tzinfo=None)
                 + main.datetime.timedelta(hours=1)).strftime("%H:%M")
        self.assertLessEqual(first, got[0][0].split()[1])   # not before 30 minutes after the core's reminder
        self.assertEqual({"title": "👀 Waits for you: card: Запускать полный рендер ролика?",
                          "text": "card: Запускать полный рендер ролика?", "session": "analyst", "push": False},
                         {k: v for k, v in self.notices()[0].items() if k != "id"})
        self.assertFalse(any(t >= "Wed 13:15" for t, _ in got), got)   # the core's second reminder at 3 hours is near
        self.ev("permission.answered", "analyst", {"request_id": "rq1", "owner": True, "channel": "web",
                                                   "behavior": "allow", "answers": {"q": "Да"}}, src="web")
        self.assertEqual([], self.clock(3))

    def test_a_card_and_a_wait_come_in_one_message(self):
        self.pinged()
        self.ev("permission.requested", "analyst", {
            "request_id": "rq2", "tool": "AskUserQuestion", "interactive": True,
            "input": {"questions": [{"question": "Какую музыку ставим?", "header": "Музыка",
                                     "options": [{"label": "A"}, {"label": "B"}]}]}}, src="host")
        self.ev("timer.fired", "q:analyst:rq2", {"n": 1}, after=1800)
        got = self.clock(1.5)
        both = [n for n in self.notices() if n["id"].startswith("all")]
        self.assertTrue(both, got)
        self.assertEqual(f"1) `analyst`: {WAIT}\n2) `analyst`: card: Какую музыку ставим?", both[0]["text"])

    def test_the_session_rows_show_what_waits_for_him(self):
        r = self.pinged()
        self.assertEqual({"kind": "waits", "open": [{"session": "analyst", "what": WAIT, "seq": r["seq"]}]},
                         self.posted()[-1])
        self.ev("message.received", None, {"to": "analyst", "text": "смотрю", "channel": "telegram", "owner": True},
                after=600)
        self.clock(0.2)
        self.assertEqual({"kind": "waits", "open": []}, self.posted()[-1])
        self.assertEqual(2, len([p for p in self.posted() if p["kind"] == "waits"]))


class Snapshot(Journal):
    """The check folds only the journal after a kept copy of the core's state file, not the whole journal (26.11: a
    check folded 62 MB on every result, past CHECK_TIMEOUT on a loaded Mac, and the notices were lost)."""

    def save(self):
        """hubd writes the state file: the state folded up to the last event."""
        from core import journal, reducer
        journal.save_state(STATE, reducer.fold(reducer.empty(), journal.read(main.JOURNAL)))

    def full(self, seq):
        from core import journal, reducer
        return reducer.fold(reducer.empty(), [e for e in journal.read(main.JOURNAL) if e["seq"] <= seq])

    def folded(self, seq):
        """main.state_at(seq) and how many events it folded."""
        from core import reducer
        with mock.patch.object(reducer, "fold", wraps=reducer.fold) as fold:
            st = main.state_at(seq)
        return st, sum(len(c.args[1]) for c in fold.call_args_list)

    def ahead_of_a_result(self):
        """A copy kept at the broken task, then a result, and the state file already further on."""
        self.broken_task()
        self.save()
        self.tail.step(now=self.ts)   # the process keeps a copy of the state file
        r = self.result(REPORT)
        self.ev("turn.started", "analyst", {}, src="hook")
        self.save()   # the state file is ahead of the result
        return r

    def same(self, st, seq):
        """st is the whole journal folded up to seq, as the core loads a state (reducer.loaded fills what it derives)."""
        from core import reducer
        def loaded(state):
            return json.dumps(reducer.loaded(json.loads(json.dumps({**reducer.empty(), **state}, default=str))),
                              sort_keys=True, default=str)
        self.assertEqual(seq, st["seq"])
        self.assertEqual(loaded(self.full(seq)), loaded(st))

    def test_a_state_file_ahead_folds_only_the_tail_after_a_kept_copy(self):
        r = self.ahead_of_a_result()
        st, n = self.folded(r["seq"])
        self.same(st, r["seq"])
        self.assertLessEqual(n, 2)   # the result's turn, not the journal from its start
        self.run_tail()
        self.assertEqual([f"r{r['seq']}"], [g["data"]["id"] for g in self.spooled()])

    def test_without_a_copy_the_whole_journal_is_folded(self):
        self.broken_task()
        r = self.result(REPORT)
        self.save()
        self.ev("turn.started", "analyst", {}, src="hook")
        self.save()
        st, n = self.folded(r["seq"])
        self.same(st, r["seq"])
        self.assertEqual(r["seq"], n)

    def test_a_copy_of_another_journal_is_not_used(self):
        r = self.ahead_of_a_result()
        for path in glob.glob(os.path.join(STATE, "quiet-unread", "snaps", "*.json")):
            with open(path, encoding="utf-8") as f:
                snap = json.load(f)
            os.remove(path)   # a link: the live file stays as it is
            with open(path, "w", encoding="utf-8") as f:
                json.dump({**snap, "head": "0000000000000000"}, f)   # saved over the start of a rotated journal
        st, n = self.folded(r["seq"])
        self.same(st, r["seq"])
        self.assertEqual(r["seq"], n)

    def test_only_the_copies_a_check_can_still_need_are_kept(self):
        for _ in range(4):
            self.ev("turn.started", "analyst", {}, src="hook")
            self.save()
            self.tail.step(now=self.ts)
        kept = sorted(int(os.path.basename(p)[:-5]) for p in
                      glob.glob(os.path.join(STATE, "quiet-unread", "snaps", "*.json")))
        self.assertEqual([self.seq - 1, self.seq], kept)   # the newest at or before the read seq, and what is newer


if __name__ == "__main__":
    unittest.main()
