# Learn: notes shared live with Fastlearn

The personal lllm-web instance (https://lllm.varie.lol, never the friends' lllm.lol) keeps
**subjects**, each with text pages: `notes` (My notes), `learning` (Learning notes), `about` (About me)
and any number of `material` pages. The web page's Learn tab edits them, saving as you type, and
the Fastlearn app reads and writes the same pages; each side sees the other's changes within a second
or two. Code: `web/learn.py`; tests: `relay/tests/test_learn.py`.

## Turning it on

It is off by default. In the relay config (`~/.config/lllm/config.json`) add
`"learn": {"enabled": true}` and restart the personal instance (`web/run.sh`); without it, `/api/learn/`
answers 404 and the page shows no Learn tab.

## Access

Every call needs `Authorization: Bearer <64 hex>`. A **learn token** reaches only `/api/learn/`
(anything else answers 401); rod's personal token reaches it too. Learn tokens live in
`~/.config/lllm/web_learn_tokens/<label>`:

    web/lllm_web.py tokens --learn add fastlearn
    web/lllm_web.py tokens --learn link fastlearn     # https://lllm.varie.lol/#t=<token>&learn=1
    web/lllm_web.py tokens --learn revoke fastlearn   # stops working within 2 s

The link opens a Learn-only page in a browser; Fastlearn reads the token from its fragment.

## Data model

- A subject has `id` (12 hex), `name`, `rev`. Every change raises `rev` by one.
- A page has `id` (`notes`, `learning`, `about`, or `m-` + 8 hex), `kind`, `title`, `rev` (the subject
  rev of its last change) and `text`, stored exactly as sent (UTF-8, nothing trimmed).
- Limits: 240,000 characters per page, 300,000 per subject, 200 per name or title. Over: 413.
- Earlier versions (20 per page) are kept when the writer changes (web vs a learn token), after
  2 minutes of edits, and before a restore.
- Files: `~/.local/share/lllm/learn/<id>.json` and `<id>.history.json` (mode 600); `learn.dir` in the
  relay config or `LLLM_LEARN_DIR` moves them.

## Routes (JSON bodies)

| Method and path | Body | Answer |
|---|---|---|
| `GET /api/learn/subjects` | | `{subjects: [{id, name, rev}]}` |
| `POST /api/learn/subjects` | `{name, key?}` | the subject, all page texts |
| `GET /api/learn/subjects/<id>?since=N&wait=W` | | the subject, or `{unchanged: true, rev}` |
| `PUT /api/learn/subjects/<id>` | `{name}` | `{rev}` |
| `DELETE /api/learn/subjects/<id>` | | `{deleted}` |
| `POST .../<id>/pages` | `{title, text?, key?}` | the new material page |
| `PUT .../<id>/pages/<page>` | `{base, text}` and/or `{title}` | `{rev}`; 409 `{error, page}` if `base` is old |
| `POST .../<id>/pages/<page>/append` | `{text, key?}` | `{rev}`; adds `"\n\n" + text` |
| `DELETE .../<id>/pages/<page>` | | `{deleted, rev}`; material only |
| `GET .../<id>/pages/<page>/history` | | `{versions: [{version, at, writer, chars, preview}]}` |
| `POST .../<id>/pages/<page>/restore` | `{version}` | `{rev}` |

- **Polling:** with `since=N` (N > 0) every page is listed but only pages with `rev > N` carry `text`.
  With `wait=W` (at most 20 s) the call waits for a change after N; deleting the subject ends the wait
  with 404 at once. Without `since` every page has its text.
- **Conflicts:** `PUT` needs `base`, the page rev the text was edited from. If the page changed since,
  the answer is 409 with the current page; merge and send again. `append` needs no base.
- **Retries:** `key` (8 to 64 of `A-Za-z0-9_-`) on the three POSTs that create something: a repeated key
  returns the first answer and changes nothing (last 100 per subject, and 100 for new subjects).
- **Errors:** `{error}` with 400 (bad input), 401 (token), 404 (no such subject, page or version),
  409, 413. An identical `PUT` answers the current rev and changes nothing.

## Trying it

`web/learn_sandbox.sh [PORT] [DATA_DIR]` starts a throwaway copy on 127.0.0.1 with its own data and
tokens, and prints a learn link and a full browser link.

## The tutor

A typed chat per subject with the same tutor Fastlearn speaks with (`web/tutor.py`, tests
`relay/tests/test_tutor.py`). It is for rod's browser only: learn tokens get 401 on `/api/tutor`, so
nothing in the contract above changes, and the chat isn't shown in Fastlearn.

Turning it on, in the relay config, then restart the personal instance:

    "learn": {"enabled": true, "tutor": {"enabled": true}}

Optional keys inside `"tutor"`: `model` (default `claude-haiku-5-5`), `daily_usd` (cap per day, default
1.0), `idle_minutes` (default 15), `prompts` (default `~/testtemp/fastlearn/tutor`), `key_file` (default
`~/.config/lllm/anthropic.key`, one line, mode 600). It needs the `anthropic` Python package.

- **Prompt:** Fastlearn's files, read for every question, in the order of its `tutor/README.md`:
  `typed.md`, `learning.md`, `writing.md` (with `{subject}` and `{language}`, the browser's language),
  then the material, About me + Learning notes, and My notes, each read fresh. Cache breakpoints: one hour
  after the material and after the notes, five minutes after My notes and after the conversation.
  Model settings as in the app: effort `low`, `max_tokens` 8000, streaming.
- **Writing:** `<note>` and `<change>` tags in an answer are carried out on My notes as soon as they
  close (writer `web:tutor`, shown as "Tutor" in History) and taken out of what is shown; the answer
  goes back to Claude with its tags. A change whose old words aren't on the page exactly once changes
  nothing and the chat says so.
- **Learning notes:** after 15 minutes without a question, on "New chat", or when another subject is
  opened, the questions since the last update go to Claude with `notes.md`, and the answer replaces
  Learning notes (an earlier version is kept). If the page changed meanwhile it is done again from the
  changed page; on failure the questions are kept (the last 80) and it is tried again 10 minutes later.
- **Storage and money:** chats in `<learn dir>/tutor/<subject id>.json`, gone with the subject. What
  each call costs is added up per day in `tutor/spend.json`; at `daily_usd` new questions are refused
  until the next day.
- **Routes** (browser token): `GET /api/tutor?subject=<id>[&v=<version>&wait=20]` returns the chat
  (`v`, `busy`, `partial`, `pending`, `messages` with `role`, `shown`, `writes`, `end`), long-polling
  when `v` is given. `POST /api/tutor` with `op`: `ask` (`subject`, `text`, `language`, `key`),
  `cancel`, `new`, `opened`.
