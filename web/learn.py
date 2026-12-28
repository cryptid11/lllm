"""Learn: subjects with editable text pages, shared live between the lllm website and Fastlearn.

Storage: one JSON file per subject in the learn folder (default ~/.local/share/lllm/learn), plus
<id>.history.json with earlier versions of its pages. Everything is also kept in memory: one
lllm-web process owns the folder.

Every change raises the subject's `rev`; a page's `rev` is the subject rev of its last change, so
one number tells a client whether anything changed. Clients long-poll a subject with `since`.
The HTTP contract is in docs/LEARN.md.
"""
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

PAGE_MAX = 240_000      # characters in one page
SUBJECT_MAX = 300_000   # characters in all pages of a subject
NAME_MAX = 200
HISTORY = 20            # earlier versions kept per page
SNAPSHOT_EVERY = 120    # seconds: typing does not make a version per keystroke
KEYS = 100              # retry keys remembered per subject (and for creating subjects)
WAIT_MAX = 20.0
FIXED = (("notes", "My notes"), ("learning", "Learning notes"), ("about", "About me"))

SUBJECT_ID_RE = re.compile(r"[0-9a-f]{12}")
PAGE_ID_RE = re.compile(r"(?:notes|learning|about|m-[0-9a-f]{8})")
KEY_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")


class LearnError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.extra = status, extra


def _text(value, field="text"):
    if not isinstance(value, str):
        raise LearnError(400, f"{field} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise LearnError(400, f"{field} is not valid text") from None
    if len(value) > PAGE_MAX:
        raise LearnError(413, f"a page holds at most {PAGE_MAX} characters")
    return value


def _name(value, field="name"):
    if not isinstance(value, str) or not value.strip():
        raise LearnError(400, f"{field} is required")
    value = _text(value.strip(), field)
    if len(value) > NAME_MAX:
        raise LearnError(400, f"{field} is at most {NAME_MAX} characters")
    return value


def _key(value):
    if value is None:
        return None
    if not isinstance(value, str) or not KEY_RE.fullmatch(value):
        raise LearnError(400, "key must be 8 to 64 characters: letters, digits, - and _")
    return value


class Learn:
    def __init__(self, root):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cond = threading.Condition()
        self.on_delete = []  # called with the subject id after a delete, outside the lock
        self.subjects, self.histories = {}, {}
        for path in self.root.glob("*.json"):
            if SUBJECT_ID_RE.fullmatch(path.stem):
                try:
                    self.subjects[path.stem] = json.loads(path.read_text("utf-8"))
                except (OSError, ValueError):
                    pass  # a damaged file is left alone, not overwritten
        try:
            self.create_keys = json.loads((self.root / "keys.json").read_text("utf-8"))
        except (OSError, ValueError):
            self.create_keys = []

    # -- storage

    def _write(self, path, data):
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)

    def _save(self, s):
        self._write(self.root / f"{s['id']}.json", s)

    def _history(self, sid):
        if sid not in self.histories:
            try:
                self.histories[sid] = json.loads((self.root / f"{sid}.history.json").read_text("utf-8"))
            except (OSError, ValueError):
                self.histories[sid] = {}
        return self.histories[sid]

    # -- views

    @staticmethod
    def _page(p, text=True):
        out = {"id": p["id"], "kind": p["kind"], "title": p["title"], "rev": p["rev"]}
        if text:
            out["text"] = p["text"]
        return out

    def _view(self, s, since=0):
        return {"id": s["id"], "name": s["name"], "rev": s["rev"],
                "pages": [self._page(p, not since or p["rev"] > since) for p in s["pages"]]}

    def _subject(self, sid):
        s = self.subjects.get(sid) if isinstance(sid, str) else None
        if s is None:
            raise LearnError(404, "no such subject")
        return s

    def _find(self, s, pid):
        for p in s["pages"]:
            if p["id"] == pid:
                return p
        raise LearnError(404, "no such page")

    @staticmethod
    def _remembered(keys, key):
        return next((result for k, result in keys if k == key), None) if key else None

    @staticmethod
    def _remember(keys, key, result):
        if key:
            keys.append([key, result])
            del keys[:-KEYS]

    def _bump(self, s):
        s["rev"] += 1
        s["updated"] = time.time()
        return s["rev"]

    def _set_text(self, s, p, text, writer, keep_previous=False):
        """Changes a page's text, first keeping the old one as a version when it is worth it."""
        if sum(len(x["text"]) for x in s["pages"] if x is not p) + len(text) > SUBJECT_MAX:
            raise LearnError(413, f"a subject holds at most {SUBJECT_MAX} characters in all its pages")
        if text == p["text"]:
            return
        versions = self._history(s["id"]).setdefault(p["id"], [])
        last = versions[-1] if versions else None
        if p["text"] and (keep_previous or last is None or time.time() - last["at"] > SNAPSHOT_EVERY
                          or p.get("writer") != writer):
            versions.append({"version": (last["version"] + 1) if last else 1, "at": time.time(),
                             "writer": p.get("writer"), "text": p["text"]})
            del versions[:-HISTORY]
            self._write(self.root / f"{s['id']}.history.json", self.histories[s["id"]])
        p["text"], p["writer"] = text, writer

    # -- operations (each returns a JSON-able result)

    def list(self):
        with self.cond:
            subjects = sorted(self.subjects.values(), key=lambda s: s.get("created", 0))
            return {"subjects": [{"id": s["id"], "name": s["name"], "rev": s["rev"]} for s in subjects]}

    def create(self, name, key=None):
        name, key = _name(name), _key(key)
        with self.cond:
            done = self._remembered(self.create_keys, key)
            if done is not None and done in self.subjects:
                return self._view(self.subjects[done])
            sid = secrets.token_hex(6)
            now = time.time()
            s = {"id": sid, "name": name, "rev": 1, "created": now, "updated": now, "keys": [],
                 "pages": [{"id": pid, "kind": pid, "title": title, "rev": 1, "text": ""} for pid, title in FIXED]}
            self.subjects[sid] = s
            self._save(s)
            self._remember(self.create_keys, key, sid)
            self._write(self.root / "keys.json", self.create_keys)
            self.cond.notify_all()
            return self._view(s)

    def get(self, sid, since=0, wait=0.0):
        """The subject; with `since`, waits up to `wait` seconds for a change after that rev."""
        try:
            since = max(0, int(since or 0))
            wait = min(WAIT_MAX, max(0.0, float(wait or 0)))
        except (TypeError, ValueError):
            raise LearnError(400, "since and wait must be numbers") from None
        deadline = time.monotonic() + wait
        with self.cond:
            while True:
                s = self._subject(sid)  # deleted while waiting: 404 at once
                if s["rev"] > since or not since:
                    return self._view(s, since)
                left = deadline - time.monotonic()
                if left <= 0:
                    return {"unchanged": True, "rev": s["rev"]}
                self.cond.wait(left)

    def rename(self, sid, name):
        name = _name(name)
        with self.cond:
            s = self._subject(sid)
            if s["name"] != name:
                s["name"] = name
                self._bump(s)
                self._save(s)
                self.cond.notify_all()
            return {"rev": s["rev"]}

    def delete(self, sid):
        with self.cond:
            self._subject(sid)
            del self.subjects[sid]
            self.histories.pop(sid, None)
            for name in (f"{sid}.json", f"{sid}.history.json"):
                try:
                    (self.root / name).unlink()
                except FileNotFoundError:
                    pass
            self.cond.notify_all()
        for hook in self.on_delete:
            hook(sid)
        return {"deleted": sid}

    def put_page(self, sid, pid, body, writer):
        """Replaces a page's text (needs `base`, the page rev it was edited from) and/or a material title."""
        with self.cond:
            s = self._subject(sid)
            p = self._find(s, pid)
            title = body.get("title")
            if title is not None:
                if p["kind"] != "material":
                    raise LearnError(400, "only material pages can be renamed")
                title = _name(title, "title")
            if "text" in body:
                text = _text(body["text"])
                base = body.get("base")
                if not isinstance(base, int) or isinstance(base, bool):
                    raise LearnError(400, "base (the page rev the text was edited from) is required")
                if base != p["rev"]:
                    raise LearnError(409, "the page changed since that version", page=self._page(p))
                if text == p["text"] and title in (None, p["title"]):
                    return {"rev": p["rev"]}
                self._set_text(s, p, text, writer, keep_previous=bool(body.get("keep_previous")))
            elif title is None:
                raise LearnError(400, "send text (with base) or a title")
            if title is not None:
                p["title"] = title
            p["rev"] = self._bump(s)
            self._save(s)
            self.cond.notify_all()
            return {"rev": p["rev"]}

    def append(self, sid, pid, text, key, writer):
        text, key = _text(text), _key(key)
        with self.cond:
            s = self._subject(sid)
            done = self._remembered(s["keys"], key)
            if done is not None:
                return done
            p = self._find(s, pid)
            new = p["text"] + "\n\n" + text
            if len(new) > PAGE_MAX:
                raise LearnError(413, f"a page holds at most {PAGE_MAX} characters")
            self._set_text(s, p, new, writer)
            p["rev"] = self._bump(s)
            result = {"rev": p["rev"]}
            self._remember(s["keys"], key, result)
            self._save(s)
            self.cond.notify_all()
            return result

    def add_page(self, sid, title, text, key, writer):
        title, text, key = _name(title, "title"), _text(text if text is not None else ""), _key(key)
        with self.cond:
            s = self._subject(sid)
            done = self._remembered(s["keys"], key)
            if done is not None:
                return done
            if sum(len(x["text"]) for x in s["pages"]) + len(text) > SUBJECT_MAX:
                raise LearnError(413, f"a subject holds at most {SUBJECT_MAX} characters in all its pages")
            p = {"id": "m-" + secrets.token_hex(4), "kind": "material", "title": title, "text": text,
                 "writer": writer, "rev": self._bump(s)}
            s["pages"].append(p)
            result = self._page(p)
            self._remember(s["keys"], key, result)
            self._save(s)
            self.cond.notify_all()
            return result

    def delete_page(self, sid, pid):
        with self.cond:
            s = self._subject(sid)
            p = self._find(s, pid)
            if p["kind"] != "material":
                raise LearnError(400, "My notes, Learning notes and About me cannot be deleted")
            s["pages"].remove(p)
            self._bump(s)
            self._history(sid).pop(pid, None)
            self._save(s)
            self.cond.notify_all()
            return {"deleted": pid, "rev": s["rev"]}

    def history(self, sid, pid):
        with self.cond:
            self._find(self._subject(sid), pid)
            versions = self._history(sid).get(pid, [])
            return {"versions": [{"version": v["version"], "at": v["at"], "writer": v.get("writer"),
                                  "chars": len(v["text"]), "preview": v["text"][:300]} for v in reversed(versions)]}

    def restore(self, sid, pid, version, writer):
        with self.cond:
            s = self._subject(sid)
            p = self._find(s, pid)
            old = next((v for v in self._history(sid).get(pid, []) if v["version"] == version), None)
            if old is None:
                raise LearnError(404, "no such version")
            self._set_text(s, p, old["text"], writer, keep_previous=True)
            p["rev"] = self._bump(s)
            self._save(s)
            self.cond.notify_all()
            return {"rev": p["rev"]}


def route(store, method, parts, query, body, writer):
    """Dispatches /api/learn/<parts>. Returns (status, result)."""
    n = len(parts)
    if parts[:1] != ["subjects"]:
        raise LearnError(404, "not found")
    if n == 1:
        if method == "GET":
            return 200, store.list()
        if method == "POST":
            return 200, store.create(body.get("name"), body.get("key"))
    elif n == 2:
        sid = parts[1]
        if method == "GET":
            return 200, store.get(sid, query.get("since"), query.get("wait"))
        if method == "PUT":
            return 200, store.rename(sid, body.get("name"))
        if method == "DELETE":
            return 200, store.delete(sid)
    elif parts[2] == "pages":
        sid = parts[1]
        if n == 3 and method == "POST":
            return 200, store.add_page(sid, body.get("title"), body.get("text"), body.get("key"), writer)
        if n >= 4 and not PAGE_ID_RE.fullmatch(parts[3]):
            raise LearnError(404, "no such page")
        if n == 4 and method == "PUT":
            return 200, store.put_page(sid, parts[3], body, writer)
        if n == 4 and method == "DELETE":
            return 200, store.delete_page(sid, parts[3])
        if n == 5 and parts[4] == "append" and method == "POST":
            return 200, store.append(sid, parts[3], body.get("text"), body.get("key"), writer)
        if n == 5 and parts[4] == "history" and method == "GET":
            return 200, store.history(sid, parts[3])
        if n == 5 and parts[4] == "restore" and method == "POST":
            return 200, store.restore(sid, parts[3], body.get("version"), writer)
    raise LearnError(405 if n <= 5 else 404, "not supported")
