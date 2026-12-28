"""Tutor: a typed chat with Fastlearn's tutor about one Learn subject (personal web instance).

Off unless "learn": {"enabled": true, "tutor": {"enabled": true}} in the relay config. The calls go
straight to the Claude API with the key in ~/.config/lllm/anthropic.key (or "key_file").

The prompt is Fastlearn's (tutor/README.md in that repo, read from "prompts", default
~/testtemp/fastlearn/tutor): typed.md, learning.md and writing.md, then the subject's material, about
+ learning notes, and "My notes", all read fresh for every question so an edit counts at once.
Claude writes on "My notes" with <note> and <change> tags in its answer; they are carried out as
soon as they close and taken out of what is shown, but kept in what goes back to Claude. After a
quiet spell (or a new chat, or another subject opened) the questions are worked into "Learning
notes" with notes.md, the way Fastlearn does after a spoken session.

Chats are kept in <learn dir>/tutor/<subject id>.json. Spending is counted per day and capped
("daily_usd", default 1.0). Browser routes in lllm_web.py: GET /api/tutor, POST /api/tutor.
"""
import datetime
import json
import os
import re
import threading
import time
from pathlib import Path

import learn

MODEL = "claude-haiku-5-5"
MAX_TOKENS = 8000
QUESTION_MAX = 20_000     # characters in one question
EARLIER = 40              # earlier messages sent along with a question
PENDING_MAX = 80          # questions kept for the learning notes
PENDING_TEXT = 1500       # characters of each question and answer kept for them
NOTES_MAX = 12_000        # characters of the learning notes
IDLE = 15 * 60            # seconds without a question before the learning notes are updated
RETRY = 10 * 60           # seconds before a failed update is tried again
WAIT_MAX = 20.0
WRITER = "web:tutor"      # shows as "Tutor" in a page's history
LANGUAGE_RE = re.compile(r"[A-Za-z][A-Za-z ()-]{1,39}")

# Dollars per million tokens: input, 5-minute cache write, 1-hour cache write, cache read, output.
# Claude Haiku 5.5 costs more for prompts over 100,000 tokens. A model not listed is counted at the
# Opus price, so the daily cap errs on the safe side.
OPUS = (4.0, 5.0, 8.0, 0.20, 20.0)
PRICES = {
    "claude-haiku-5-5": ((0.10, 0.125, 0.20, 0.01, 0.50), (0.50, 0.625, 1.0, 0.05, 2.50), 100_000),
    "claude-sonnet-5-6": ((2.0, 2.5, 4.0, 0.10, 10.0), None, None),
    "claude-sonnet-5-5": ((2.0, 2.5, 4.0, 0.10, 10.0), None, None),
    "claude-opus-5-6": (OPUS, None, None),
}

TAG_RE = re.compile(r"<note>(.*?)</note>|<change>(.*?)</change>", re.S)
CHANGE_RE = re.compile(r"\s*<old>(.*?)</old>\s*<new>(.*?)</new>\s*", re.S)
OPENERS = ("<note>", "<change>")


class TutorError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def split(full, final=False):
    """The answer as shown (tags taken out) and the finished tags in it, in order.

    While the answer is still arriving, a tag that has begun but not ended is hidden, also when only
    its first characters ("<no") are there; at the end such a tag is dropped.
    """
    shown, actions, pos = [], [], 0
    for m in TAG_RE.finditer(full):
        shown.append(full[pos:m.start()])
        pos = m.end()
        actions.append(("note", m.group(1)) if m.group(1) is not None else ("change", m.group(2)))
    tail = full[pos:]
    cuts = [i for i in (tail.find(o) for o in OPENERS) if i >= 0]
    if cuts:
        tail = tail[:min(cuts)]
    elif not final:
        k = max((k for o in OPENERS for k in range(1, len(o)) if tail.endswith(o[:k])), default=0)
        tail = tail[:len(tail) - k]
    shown.append(tail)
    text = re.sub(r"\n{3,}", "\n\n", "".join(shown))
    return (text.strip() if final else text.lstrip()), actions


def cost(model, usage):
    """Dollars for one response's usage."""
    plain, long, over = PRICES.get(model, (OPUS, None, None))
    created = getattr(usage, "cache_creation_input_tokens", 0) or 0
    read = getattr(usage, "cache_read_input_tokens", 0) or 0
    fresh = getattr(usage, "input_tokens", 0) or 0
    hour = getattr(getattr(usage, "cache_creation", None), "ephemeral_1h_input_tokens", 0) or 0
    price = long if long and fresh + created + read > over else plain
    tokens = (fresh, created - hour, hour, read, getattr(usage, "output_tokens", 0) or 0)
    return sum(t * p for t, p in zip(tokens, price)) / 1e6


class Tutor:
    def __init__(self, store, cfg, root, start=True):
        self.store, self.cfg = store, cfg or {}
        self.model = self.cfg.get("model") or MODEL
        self.cap = float(self.cfg.get("daily_usd", 1.0))
        self.idle = float(self.cfg.get("idle_minutes", IDLE / 60)) * 60
        self.prompts = Path(self.cfg.get("prompts") or "~/testtemp/fastlearn/tutor").expanduser()
        self.key_file = Path(self.cfg.get("key_file") or "~/.config/lllm/anthropic.key").expanduser()
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cond = threading.Condition()
        self.chats, self.version, self.client = {}, 0, None
        for path in self.root.glob("*.json"):
            if learn.SUBJECT_ID_RE.fullmatch(path.stem):
                try:
                    self.chats[path.stem] = {**json.loads(path.read_text("utf-8")), "busy": False}
                except (OSError, ValueError):
                    pass
        try:
            self.spent = json.loads((self.root / "spend.json").read_text("utf-8"))
        except (OSError, ValueError):
            self.spent = {}
        store.on_delete.append(self.forget)
        if start:
            threading.Thread(target=self._ticker, daemon=True, name="tutor-notes").start()

    # -- storage and state

    def _write(self, path, data):
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)

    def _save(self, sid):
        c = self.chats[sid]
        self._write(self.root / f"{sid}.json", {k: c[k] for k in ("messages", "pending", "last") if k in c})

    def _chat(self, sid):
        self.store.get(sid)  # 404 for a subject that doesn't exist (any more)
        return self.chats.setdefault(sid, {"messages": [], "pending": [], "last": 0, "busy": False})

    def _changed(self, c):
        self.version += 1
        c["v"] = self.version
        self.cond.notify_all()

    def forget(self, sid):
        """The subject was deleted: its chat goes too."""
        with self.cond:
            c = self.chats.pop(sid, None)
            if c:
                c["cancel"] = True
            try:
                (self.root / f"{sid}.json").unlink()
            except FileNotFoundError:
                pass
            self.cond.notify_all()

    def _view(self, c):
        return {"v": c.get("v", 0), "busy": c["busy"], "partial": c.get("partial"),
                "pending": len(c["pending"]), "model": self.model,
                "messages": [{k: m[k] for k in ("role", "shown", "at", "writes", "end") if k in m}
                             for m in c["messages"]]}

    def state(self, sid, v=None, wait=0.0):
        """The chat; with `v` (even 0), waits up to `wait` seconds for a change after that version."""
        try:
            v, wait = (None if v in (None, "") else int(v)), min(WAIT_MAX, max(0.0, float(wait or 0)))
        except (TypeError, ValueError):
            raise TutorError(400, "v and wait must be numbers") from None
        deadline = time.monotonic() + wait
        with self.cond:
            while True:
                c = self._chat(sid)
                if v is None or c.get("v", 0) > v:
                    return self._view(c)
                left = deadline - time.monotonic()
                if left <= 0:
                    return {"unchanged": True, "v": c.get("v", 0)}
                self.cond.wait(left)

    def spent_today(self):
        return self.spent.get(datetime.date.today().isoformat(), 0.0)

    def _spend(self, usage):
        usd = cost(self.model, usage)
        with self.cond:
            day = datetime.date.today().isoformat()
            self.spent = {d: x for d, x in self.spent.items() if d >= (datetime.date.today() - datetime.timedelta(days=60)).isoformat()}
            self.spent[day] = self.spent.get(day, 0.0) + usd
            self._write(self.root / "spend.json", self.spent)

    # -- talking to Claude

    def _client(self):
        if self.client is None:
            try:
                import anthropic
            except ImportError:
                raise TutorError(503, "The tutor needs the anthropic package on the Pi: "
                                      "pip install --user --break-system-packages anthropic") from None
            kwargs = {"max_retries": 2, "timeout": 120.0}
            if os.environ.get("LLLM_TUTOR_BASE_URL"):  # the tests' stand-in for the API
                kwargs["base_url"] = os.environ["LLLM_TUTOR_BASE_URL"]
            try:
                key = self.key_file.read_text().strip() if self.key_file.exists() else None
                self.client = anthropic.Anthropic(api_key=key, **kwargs) if key else anthropic.Anthropic(**kwargs)
            except (OSError, anthropic.AnthropicError):
                raise TutorError(503, f"No Claude key: put one in {self.key_file} (mode 600)") from None
        return self.client

    def _prompt(self, name, **fill):
        try:
            text = (self.prompts / name).read_text("utf-8").strip()
        except OSError:
            raise TutorError(503, f"The tutor's instructions are missing: {self.prompts / name}") from None
        for k, v in fill.items():
            text = text.replace("{" + k + "}", v)
        return text

    def system(self, view, language):
        """The system prompt, in the parts and order of Fastlearn's tutor/README.md."""
        pages = {p["id"]: p["text"] for p in view["pages"]}
        head = "\n\n".join(self._prompt(n, subject=view["name"], language=language)
                           for n in ("typed.md", "learning.md", "writing.md"))
        blocks = [{"type": "text", "text": head}]
        hour = {"type": "ephemeral", "ttl": "1h"}
        material = "\n\n".join(f'<material title="{p["title"].replace(chr(34), chr(39))}">\n{p["text"]}\n</material>'
                               for p in view["pages"] if p["kind"] == "material")
        if material:
            blocks.append({"type": "text", "text": material, "cache_control": hour})
        about, notes, mine = pages["about"].strip(), pages["learning"], pages["notes"]
        blocks.append({"type": "text", "cache_control": hour, "text":
                       f"<about_the_learner>\n{about or '(nothing written)'}\n</about_the_learner>\n\n"
                       f"<learning_notes>\n{notes if notes.strip() else '(none yet: this is the first session)'}\n</learning_notes>"})
        blocks.append({"type": "text", "cache_control": {"type": "ephemeral"},
                       "text": f"<my_notes>\n{mine if mine.strip() else '(empty)'}\n</my_notes>"})
        return blocks

    @staticmethod
    def messages(history, question):
        """Earlier questions with their answers (tags kept), then the new question."""
        out = []
        for q, a in zip(history, history[1:]):
            if q["role"] == "user" and a["role"] == "assistant" and a.get("raw"):
                out += [{"role": "user", "content": q["text"]}, {"role": "assistant", "content": a["raw"]}]
        out = out[-EARLIER:]
        # The last breakpoint: the next question finds this conversation already read.
        out.append({"role": "user", "content": [{"type": "text", "text": question, "cache_control": {"type": "ephemeral"}}]})
        return out

    def _check_budget(self):
        if self.spent_today() >= self.cap:
            raise TutorError(429, f"Today's tutor budget (${self.cap:.2f}) is used up; it starts again "
                                  "tomorrow. \"daily_usd\" in the config raises it.")

    # -- asking

    def ask(self, sid, text, language="English", key=None):
        if not isinstance(text, str) or not text.strip():
            raise TutorError(400, "write a question")
        if len(text) > QUESTION_MAX:
            raise TutorError(413, f"a question holds at most {QUESTION_MAX} characters")
        language = language if isinstance(language, str) and LANGUAGE_RE.fullmatch(language) else "English"
        self._check_budget()
        self._client()
        with self.cond:
            c = self._chat(sid)
            if key and key == c.get("key"):
                return self._view(c)  # the same question sent again after a lost answer
            if c["busy"]:
                raise TutorError(409, "the tutor is still answering")
            history = list(c["messages"])
            c["messages"].append({"role": "user", "text": text, "shown": text, "at": time.time()})
            c.update(busy=True, partial="", cancel=False, last=time.time(), key=key)
            self._changed(c)
            self._save(sid)
        threading.Thread(target=self._answer, args=(sid, c, history, text, language), daemon=True).start()
        return self._view(c)

    def cancel(self, sid):
        with self.cond:
            c = self._chat(sid)
            c["cancel"] = True
            return {"v": c.get("v", 0)}

    def _answer(self, sid, c, history, question, language):
        import anthropic
        full, writes, end, last = "", [], None, 0.0
        try:
            view = self.store.get(sid)
            request = dict(model=self.model, max_tokens=MAX_TOKENS, output_config={"effort": "low"},
                           system=self.system(view, language), messages=self.messages(history, question))
            with self._client().messages.stream(**request) as stream:
                for chunk in stream.text_stream:
                    full += chunk
                    shown, actions = split(full)
                    wrote = len(actions) > len(writes)
                    for action in actions[len(writes):]:
                        writes.append(self._carry_out(sid, *action))
                    if c.get("cancel"):
                        end = "stopped"
                        break
                    if wrote or time.monotonic() - last > 0.25:
                        last = time.monotonic()
                        with self.cond:
                            c["partial"] = shown
                            self._changed(c)
                if end is None:
                    final = stream.get_final_message()
                    self._spend(final.usage)
                    end = {"max_tokens": "cut", "refusal": "refused"}.get(final.stop_reason)
        except TutorError as e:
            end, error = "error", str(e)
        except anthropic.AuthenticationError:
            end, error = "error", f"Claude refused the key in {self.key_file}."
        except anthropic.PermissionDeniedError:
            end, error = "error", f"The key may not use {self.model}."
        except anthropic.RateLimitError:
            end, error = "error", "Claude is busy right now (rate limit). Try again in a minute."
        except anthropic.APIStatusError as e:
            end, error = "error", f"Claude answered with an error ({e.status_code}): {e.message}"
        except anthropic.APIConnectionError:
            end, error = "error", "Couldn't reach Claude. Is the Pi online?"
        except learn.LearnError as e:
            end, error = "error", str(e)
        except Exception as e:  # noqa: BLE001 - shown in the chat instead of a silent hang
            end, error = "error", f"internal error: {type(e).__name__}: {e}"
        else:
            error = None
        shown, actions = split(full, final=True)
        if not shown and writes and all(w["ok"] for w in writes):
            kinds = {w["kind"] for w in writes}
            shown = "Written down." if kinds == {"note"} else "Changed." if kinds == {"change"} else "Done."
        with self.cond:
            if full:
                m = {"role": "assistant", "raw": full, "shown": shown, "at": time.time()}
                if writes:
                    m["writes"] = writes
                if end:
                    m["end"] = end
                c["messages"].append(m)
                if end not in ("stopped", "error", "refused"):
                    c["pending"] = (c["pending"] + [[question[:PENDING_TEXT], shown[:PENDING_TEXT]]])[-PENDING_MAX:]
            if error:
                c["messages"].append({"role": "error", "shown": error, "at": time.time()})
            c.update(busy=False, partial=None, last=time.time())
            self._changed(c)
            if sid in self.chats:
                self._save(sid)

    # -- writing on "My notes"

    def _carry_out(self, sid, kind, body):
        """Carries out one tag on the page "My notes". Returns what happened, for the chat."""
        if kind == "change":
            m = CHANGE_RE.fullmatch(body)
            if not m:
                return {"kind": "change", "ok": False, "why": "the change wasn't in the expected form"}
            old, new = m.groups()
        else:
            new = body.strip()
            if not new:
                return {"kind": "note", "ok": False, "why": "the note was empty"}
        for _ in range(5):
            page = next(p for p in self.store.get(sid)["pages"] if p["id"] == "notes")
            text = page["text"]
            if kind == "note":
                sep = "" if not text.strip() else "" if text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
                result = (text + sep + new) if text.strip() else new
            else:
                n = text.count(old) if old else 0
                if n != 1:
                    why = "those words aren't on the page" if n == 0 else f"those words are on the page {n} times"
                    return {"kind": "change", "ok": False, "why": why}
                result = text.replace(old, new, 1)
            try:
                self.store.put_page(sid, "notes", {"text": result, "base": page["rev"]}, WRITER)
                return {"kind": kind, "ok": True}
            except learn.LearnError as e:
                if e.status != 409:
                    return {"kind": kind, "ok": False, "why": str(e)}
        return {"kind": kind, "ok": False, "why": "the page kept changing"}

    # -- the learning notes

    def new_chat(self, sid):
        """Starts over: the questions so far are first worked into the learning notes."""
        with self.cond:
            c = self._chat(sid)
            if c["busy"]:
                raise TutorError(409, "the tutor is still answering")
            c["messages"] = []
            self._changed(c)
            self._save(sid)
        self._notes_soon(sid)
        return {"v": c["v"]}

    def opened(self, sid):
        """Another subject was opened: the others' questions go into their learning notes now."""
        with self.cond:
            others = [s for s in self.chats if s != sid]
        for s in others:
            self._notes_soon(s)
        return {}

    def _notes_soon(self, sid):
        with self.cond:
            c = self.chats.get(sid)
            if not c or not c["pending"] or c["busy"] or c.get("noting"):
                return
            c["noting"] = True
        threading.Thread(target=self._update_notes, args=(sid, c), daemon=True).start()

    def _ticker(self):
        while True:
            time.sleep(30)
            now = time.time()
            with self.cond:
                due = [s for s, c in self.chats.items()
                       if c["pending"] and now - c.get("last", 0) > self.idle and now >= c.get("retry_at", 0)]
            for sid in due:
                self._notes_soon(sid)

    def update_notes(self, sid):
        """Works the waiting questions into "Learning notes" now (returns True when it did)."""
        with self.cond:
            c = self.chats.get(sid)
            if not c or not c["pending"] or c.get("noting"):
                return False
            c["noting"] = True
        return self._update_notes(sid, c)

    def _update_notes(self, sid, c):
        try:
            self._check_budget()
            exchanges = list(c["pending"])
            talk = "\n\n".join(f"Learner: {q}\nTutor: {a}" for q, a in exchanges)
            for _ in range(3):
                view = self.store.get(sid)
                pages = {p["id"]: p for p in view["pages"]}
                notes = pages["learning"]
                content = (f"<current_notes>\n{notes['text'] if notes['text'].strip() else '(none yet)'}\n</current_notes>\n\n"
                           f"<about_the_learner>\n{pages['about']['text'].strip()}\n</about_the_learner>\n\n"
                           f'<session date="{datetime.date.today().isoformat()}">\n{talk}\n</session>\n\nWrite the updated notes.')
                with self._client().messages.stream(
                        model=self.model, max_tokens=MAX_TOKENS, output_config={"effort": "low"},
                        system=self._prompt("notes.md", subject=view["name"]),
                        messages=[{"role": "user", "content": content}]) as stream:
                    final = stream.get_final_message()
                self._spend(final.usage)
                text = "".join(b.text for b in final.content if b.type == "text").strip()[:NOTES_MAX]
                if final.stop_reason == "refusal" or not text:
                    raise TutorError(502, "no notes came back")
                try:
                    self.store.put_page(sid, "learning", {"text": text, "base": notes["rev"], "keep_previous": True}, WRITER)
                except learn.LearnError as e:
                    if e.status == 409:
                        continue  # changed while Claude was writing: again, from the changed page
                    raise
                with self.cond:
                    c["pending"] = c["pending"][len(exchanges):]
                    c.pop("retry_at", None)
                    self._changed(c)
                    if sid in self.chats:
                        self._save(sid)
                return True
            raise TutorError(409, "the learning notes kept changing")
        except Exception as e:  # noqa: BLE001 - the questions stay and it is tried again later
            with self.cond:
                c["retry_at"] = time.time() + RETRY
                c["notes_error"] = f"{type(e).__name__}: {e}"
            return False
        finally:
            with self.cond:
                c["noting"] = False


def route(tutor, method, query, body):
    """GET /api/tutor?subject=&v= and POST /api/tutor {op, subject, ...}. Returns (status, result)."""
    sid = (query if method == "GET" else body).get("subject")
    if method == "GET":
        return 200, tutor.state(sid, query.get("v"), query.get("wait", WAIT_MAX))
    op = body.get("op")
    if op == "ask":
        return 200, tutor.ask(sid, body.get("text"), body.get("language"), body.get("key"))
    if op == "cancel":
        return 200, tutor.cancel(sid)
    if op == "new":
        return 200, tutor.new_chat(sid)
    if op == "opened":
        return 200, tutor.opened(sid)
    raise TutorError(400, f"unknown op: {op!r}")

