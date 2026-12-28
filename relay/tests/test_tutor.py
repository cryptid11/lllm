#!/usr/bin/env python3
"""Tutor (web/tutor.py): the typed chat with Fastlearn's tutor, against a stand-in Claude API.

    python3 relay/tests/test_tutor.py

Needs the anthropic package; skipped without it. Nothing here reaches the real API.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WEBDIR = HERE.parent.parent / "web"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(WEBDIR))
import learn  # noqa: E402
import tutor  # noqa: E402
from mock_anthropic import MockAnthropic, Reply  # noqa: E402
from test_relay import free_port  # noqa: E402
from test_web import wait_port  # noqa: E402

try:
    import anthropic  # noqa: F401
    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False

PROMPTS = {
    "typed.md": "You are a patient tutor in a chat. Answer in {language}.\n",
    "learning.md": 'They are learning about "{subject}".\n',
    "writing.md": "Write with <note> and <change>.\n",
    "notes.md": 'You keep the learning notes of one person learning about "{subject}".\n',
}


def wait_for(check, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


class SplitTest(unittest.TestCase):
    def test_tags_are_taken_out_and_collected(self):
        shown, actions = tutor.split("Sure.\n\n<note>der Hund</note>\n\nWritten down.", final=True)
        self.assertEqual(shown, "Sure.\n\nWritten down.")
        self.assertEqual(actions, [("note", "der Hund")])
        shown, actions = tutor.split("<change><old>a</old><new>b</new></change>Changed it.", final=True)
        self.assertEqual((shown, actions), ("Changed it.", [("change", "<old>a</old><new>b</new>")]))

    def test_a_tag_still_arriving_is_hidden(self):
        for partial in ("Sure. <", "Sure. <no", "Sure. <note", "Sure. <note>der H", "Sure. <cha", "Sure. <change><old>x"):
            self.assertEqual(tutor.split(partial)[0], "Sure. ", partial)
        self.assertEqual(tutor.split("a < b")[0], "a < b")  # not the start of a tag
        # One that never closes is dropped at the end.
        self.assertEqual(tutor.split("Sure. <note>never closed", final=True), ("Sure.", []))

    def test_cost(self):
        class U:  # 1,000 tokens of each kind on Haiku 5.5 under 100k
            input_tokens, cache_creation_input_tokens, cache_read_input_tokens, output_tokens = 1000, 1000, 1000, 1000
            cache_creation = type("C", (), {"ephemeral_1h_input_tokens": 400})()
        expected = (1000 * 0.10 + 600 * 0.125 + 400 * 0.20 + 1000 * 0.01 + 1000 * 0.50) / 1e6
        self.assertAlmostEqual(tutor.cost("claude-haiku-5-5", U), expected)
        U.cache_read_input_tokens = 150_000  # over 100k: the long-prompt prices
        self.assertGreater(tutor.cost("claude-haiku-5-5", U), 5 * expected)


@unittest.skipUnless(HAVE_SDK, "needs the anthropic package")
class TutorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "prompts").mkdir()
        for name, text in PROMPTS.items():
            (root / "prompts" / name).write_text(text)
        (root / "key").write_text("test-key\n")
        self.mock = MockAnthropic()
        os.environ["LLLM_TUTOR_BASE_URL"] = self.mock.url
        self.store = learn.Learn(root / "learn")
        self.cfg = {"enabled": True, "prompts": str(root / "prompts"), "key_file": str(root / "key")}
        self.tutor = tutor.Tutor(self.store, self.cfg, root / "learn" / "tutor", start=False)
        self.sid = self.store.create('Deutsch "A1"')["id"]
        self.root = root

    def tearDown(self):
        self.mock.close()
        os.environ.pop("LLLM_TUTOR_BASE_URL", None)
        self.tmp.cleanup()

    def page(self, pid):
        return next(p for p in self.store.get(self.sid)["pages"] if p["id"] == pid)

    def put(self, pid, text):
        self.store.put_page(self.sid, pid, {"text": text, "base": self.page(pid)["rev"]}, "web:rod")

    def ask(self, text, **kw):
        self.tutor.ask(self.sid, text, **kw)
        self.assertTrue(wait_for(lambda: not self.tutor.state(self.sid)["busy"]), "no answer")
        return self.tutor.state(self.sid)["messages"]

    def test_the_request_is_like_the_apps(self):
        self.put("about", "  Beginner, likes examples.  ")
        self.store.add_page(self.sid, 'Kapitel "1"', "der, die, das", None, "web:rod")
        msgs = self.ask("What is der?", language="German")
        self.assertEqual(msgs[-1], {"role": "assistant", "shown": "Plain answer.", "at": msgs[-1]["at"]})
        r = self.mock.requests[-1]
        self.assertEqual((r["model"], r["max_tokens"], r["output_config"], r["stream"]),
                         ("claude-haiku-5-5", 8000, {"effort": "low"}, True))
        self.assertEqual(r["_headers"]["key"], "test-key")
        head, material, person, mine = r["system"]
        self.assertEqual(head["text"], 'You are a patient tutor in a chat. Answer in German.\n\n'
                                       'They are learning about "Deutsch "A1"".\n\nWrite with <note> and <change>.')
        self.assertNotIn("cache_control", head)
        self.assertEqual(material["text"], "<material title=\"Kapitel '1'\">\nder, die, das\n</material>")
        self.assertEqual(person["text"], "<about_the_learner>\nBeginner, likes examples.\n</about_the_learner>\n\n"
                                         "<learning_notes>\n(none yet: this is the first session)\n</learning_notes>")
        self.assertEqual(mine["text"], "<my_notes>\n(empty)\n</my_notes>")
        self.assertEqual([b.get("cache_control") for b in (material, person, mine)],
                         [{"type": "ephemeral", "ttl": "1h"}] * 2 + [{"type": "ephemeral"}])
        self.assertEqual(r["messages"], [{"role": "user", "content": [
            {"type": "text", "text": "What is der?", "cache_control": {"type": "ephemeral"}}]}])
        # Without material that part is left out; a language that isn't one becomes English.
        self.store.delete_page(self.sid, next(p["id"] for p in self.store.get(self.sid)["pages"] if p["kind"] == "material"))
        self.ask("And die?", language="<script>")
        r = self.mock.requests[-1]
        self.assertEqual(len(r["system"]), 3)
        self.assertIn("Answer in English.", r["system"][0]["text"])
        # The earlier question and answer go along.
        self.assertEqual([m["role"] for m in r["messages"]], ["user", "assistant", "user"])

    def test_writing_on_my_notes(self):
        self.put("notes", "Words:\n")
        self.mock.reply = lambda body: Reply("Sure.\n\n<note>  der Hund = the dog  </note>\n\nWritten down.", chunk=2)
        msgs = self.ask("Write that down")
        self.assertEqual(self.page("notes")["text"], "Words:\n\nder Hund = the dog")
        self.assertEqual(msgs[-1]["shown"], "Sure.\n\nWritten down.")
        self.assertEqual(msgs[-1]["writes"], [{"kind": "note", "ok": True}])
        # The tags stay in what goes back to Claude.
        self.mock.reply = lambda body: Reply("<change><old>Hund</old><new>Katze</new></change>")
        msgs = self.ask("Not dog: cat")
        self.assertIn("<note>  der Hund = the dog  </note>", self.mock.requests[-1]["messages"][1]["content"])
        self.assertEqual(self.page("notes")["text"], "Words:\n\nder Katze = the dog")
        self.assertEqual(msgs[-1]["shown"], "Changed.")
        # A change whose old words aren't there exactly once changes nothing and says so.
        self.mock.reply = lambda body: Reply("Hmm. <change><old>Maus</old><new>x</new></change>")
        msgs = self.ask("Change Maus")
        self.assertEqual(msgs[-1]["writes"], [{"kind": "change", "ok": False, "why": "those words aren't on the page"}])
        self.assertEqual(self.page("notes")["text"], "Words:\n\nder Katze = the dog")
        # A page history entry says it was the tutor (kept once someone else edits after it).
        self.put("notes", "rewritten")
        self.assertEqual(self.store.history(self.sid, "notes")["versions"][0]["writer"], "web:tutor")  # newest first

    def test_a_note_lands_even_while_the_page_changes(self):
        self.put("notes", "mine")
        self.mock.reply = lambda body: Reply("<note>theirs</note>", before=lambda: self.put("notes", "mine, typed on"))
        self.ask("Write that down")
        self.assertEqual(self.page("notes")["text"], "mine, typed on\n\ntheirs")

    def test_stop_cut_and_errors(self):
        self.mock.reply = lambda body: Reply("word " * 400, chunk=5, delay=0.01)
        self.tutor.ask(self.sid, "Tell me a lot")
        self.assertTrue(wait_for(lambda: (self.tutor.state(self.sid).get("partial") or "").startswith("word")))
        self.tutor.cancel(self.sid)
        self.assertTrue(wait_for(lambda: not self.tutor.state(self.sid)["busy"]))
        last = self.tutor.state(self.sid)["messages"][-1]
        self.assertEqual(last["end"], "stopped")
        self.assertLess(len(last["shown"]), 1500)
        self.mock.reply = lambda body: Reply("Too long", stop="max_tokens")
        self.assertEqual(self.ask("More")[-1]["end"], "cut")
        self.mock.key = "another"
        msgs = self.ask("Again")
        self.assertEqual(msgs[-1]["role"], "error")
        self.assertIn("refused the key", msgs[-1]["shown"])
        # A question without an answer doesn't go along with the next one.
        self.mock.key = "test-key"
        self.ask("Once more")
        roles = [m["role"] for m in self.mock.requests[-1]["messages"]]
        self.assertEqual(roles, ["user", "assistant", "user", "assistant", "user"])

    def test_one_question_at_a_time_and_retries(self):
        self.mock.reply = lambda body: Reply("slow " * 50, delay=0.01)
        self.tutor.ask(self.sid, "First", key="k1")
        with self.assertRaises(tutor.TutorError) as e:
            self.tutor.ask(self.sid, "Second")
        self.assertEqual(e.exception.status, 409)
        self.tutor.ask(self.sid, "First", key="k1")  # sent again: not asked twice
        self.assertTrue(wait_for(lambda: not self.tutor.state(self.sid)["busy"]))
        self.assertEqual([m["role"] for m in self.tutor.state(self.sid)["messages"]], ["user", "assistant"])

    def test_daily_budget(self):
        self.tutor.cap = 0.0001
        self.ask("One")  # mock usage costs a little over that
        self.assertGreater(self.tutor.spent_today(), 0.0001)
        with self.assertRaises(tutor.TutorError) as e:
            self.tutor.ask(self.sid, "Two")
        self.assertEqual(e.exception.status, 429)

    def test_learning_notes(self):
        self.put("about", "Beginner")
        self.put("learning", "## Understands\n- der")
        self.mock.reply = lambda body: Reply("Hello <note>n</note> done.")
        self.ask("What is die?")
        self.assertEqual(self.tutor.state(self.sid)["pending"], 1)
        # First try: the page changes while Claude writes, so it is done again from the changed page.
        changes = iter([lambda: self.put("learning", "## Understands\n- der\n- edited"), None])
        self.mock.reply = lambda body: Reply("## Understands\n- der, die", before=next(changes))
        self.tutor.new_chat(self.sid)
        self.assertTrue(wait_for(lambda: self.tutor.state(self.sid)["pending"] == 0))
        self.assertEqual(self.page("learning")["text"], "## Understands\n- der, die")
        first, second = self.mock.requests[-2:]
        self.assertEqual(second["system"], 'You keep the learning notes of one person learning about "Deutsch "A1"".')
        content = second["messages"][0]["content"]
        self.assertIn("<current_notes>\n## Understands\n- der\n- edited\n</current_notes>", content)
        self.assertIn("<about_the_learner>\nBeginner\n</about_the_learner>", content)
        self.assertIn("Learner: What is die?\nTutor: Hello  done.", content)  # without the tags
        self.assertTrue(content.endswith("</session>\n\nWrite the updated notes."))
        self.assertEqual(self.tutor.state(self.sid)["messages"], [])
        # Earlier versions keep both edits.
        texts = [v["preview"] for v in self.store.history(self.sid, "learning")["versions"]]
        self.assertIn("## Understands\n- der\n- edited", texts)

    def test_failed_notes_are_kept_and_opening_another_subject_updates(self):
        self.ask("Q1")
        self.mock.reply = lambda body: Reply("boom", status=500)
        self.tutor.update_notes(self.sid)
        self.assertEqual(self.tutor.state(self.sid)["pending"], 1)
        self.mock.reply = lambda body: Reply("## Notes")
        self.tutor.chats[self.sid].pop("retry_at")
        self.tutor.opened("someotherid0")
        self.assertTrue(wait_for(lambda: self.tutor.state(self.sid)["pending"] == 0))

    def test_kept_across_restarts_and_gone_with_the_subject(self):
        self.ask("Remember me")
        again = tutor.Tutor(self.store, self.cfg, self.root / "learn" / "tutor", start=False)
        self.assertEqual([m["shown"] for m in again.state(self.sid)["messages"]], ["Remember me", "Plain answer."])
        self.assertEqual(oct((self.root / "learn" / "tutor" / f"{self.sid}.json").stat().st_mode & 0o777), "0o600")
        self.store.delete(self.sid)
        self.assertFalse((self.root / "learn" / "tutor" / f"{self.sid}.json").exists())
        with self.assertRaises(learn.LearnError):
            self.tutor.state(self.sid)

    def test_missing_instructions_say_so(self):
        (self.root / "prompts" / "typed.md").unlink()
        msgs = self.ask("Hi")
        self.assertIn("instructions are missing", msgs[-1]["shown"])


@unittest.skipUnless(HAVE_SDK, "needs the anthropic package")
class TutorHttpTest(unittest.TestCase):
    TOKENS = {"rod": "a" * 64, "phone": "e" * 64}

    def test_routes(self):
        mock = MockAnthropic()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prompts").mkdir()
            for name, text in PROMPTS.items():
                (root / "prompts" / name).write_text(text)
            (root / "key").write_text("test-key")
            cfg = {"engine": "builtin", "providers": {"local": {"type": "ollama", "base_url": "http://127.0.0.1:9"}},
                   "default_provider": "local", "sessions_dir": str(root / "sessions"),
                   "learn": {"enabled": True, "dir": str(root / "learn"),
                             "tutor": {"enabled": True, "prompts": str(root / "prompts"), "key_file": str(root / "key")}}}
            (root / "config.json").write_text(json.dumps(cfg))
            for folder, label in (("personal", "rod"), ("learn", "phone")):
                (root / "t" / folder).mkdir(parents=True)
                (root / "t" / folder / label).write_text(self.TOKENS[label])
            env = {**os.environ, "LLLM_CONFIG": str(root / "config.json"), "LLLM_WEB_TOKENS": str(root / "t/personal"),
                   "LLLM_WEB_LEARN_TOKENS": str(root / "t/learn"), "LLLM_TUTOR_BASE_URL": mock.url}
            port = free_port()
            server = subprocess.Popen([sys.executable, str(WEBDIR / "lllm_web.py"), "serve", "--port", str(port)], env=env)
            try:
                wait_port(port)

                def call(method, path, body=None, who="rod"):
                    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                                 data=None if body is None else json.dumps(body).encode(),
                                                 headers={"Authorization": "Bearer " + self.TOKENS[who]})
                    try:
                        with urllib.request.urlopen(req, timeout=30) as r:
                            return r.status, json.load(r)
                    except urllib.error.HTTPError as e:
                        return e.code, json.load(e)

                self.assertTrue(call("POST", "/api/rpc", {"op": "info"})[1]["data"]["tutor"])
                sid = call("POST", "/api/learn/subjects", {"name": "Bio"})[1]["id"]
                # Fastlearn's learn token reaches the pages, not the tutor.
                self.assertEqual(call("GET", f"/api/tutor?subject={sid}", who="phone")[0], 401)
                self.assertEqual(call("POST", "/api/tutor", {"op": "ask", "subject": sid, "text": "hi"}, who="phone")[0], 401)
                status, view = call("POST", "/api/tutor", {"op": "ask", "subject": sid, "text": "What is a cell?", "language": "English"})
                self.assertEqual((status, view["busy"]), (200, True))
                v = view["v"]
                while True:  # long-poll the way the page does
                    status, view = call("GET", f"/api/tutor?subject={sid}&v={v}&wait=5")
                    self.assertEqual(status, 200)
                    if not view.get("unchanged"):
                        v = view["v"]
                        if not view["busy"]:
                            break
                self.assertEqual([m["shown"] for m in view["messages"]], ["What is a cell?", "Plain answer."])
                self.assertEqual(call("GET", "/api/tutor?subject=000000000000")[0], 404)
                self.assertEqual(call("POST", "/api/tutor", {"op": "dance", "subject": sid})[0], 400)
                self.assertEqual(call("POST", "/api/tutor", {"op": "ask", "subject": sid, "text": " "})[0], 400)
            finally:
                server.terminate()
                server.wait()
                mock.close()


if __name__ == "__main__":
    unittest.main()
