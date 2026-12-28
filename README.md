# lllm

A Claude-Code-style Android client for your own LLM. The phone connects over SSH to a small
relay on your server, which talks to Ollama (or any OpenAI-compatible backend) and keeps
every conversation on disk, so sessions survive disconnects and can be resumed anywhere.

[<img src="https://raw.githubusercontent.com/ImranR98/Obtainium/main/assets/graphics/badge_obtainium.png" alt="Get it on Obtainium" height="54">](https://apps.obtainium.imranr.dev/redirect?r=obtainium://add/https://github.com/cryptid11/lllm)

Or grab the APK from [Releases](https://github.com/cryptid11/lllm/releases/latest).

```
Android app ──SSH (key auth, exec channel)──▶ server: `lllm-relay serve`
               JSON lines over stdin/stdout          │  sessions saved as JSON on the server
                                                     └─▶ HTTP ─▶ Ollama / OpenAI-compatible backend
```

- **relay/**: `lllm-relay`, one Python file (stdlib only) for the server.
- **android/**: the app (Kotlin, Jetpack Compose, sshj).
- **docs/PROTOCOL.md**: the wire protocol between them.

## 1. Server

```bash
git clone https://github.com/cryptid11/lllm && cd lllm
relay/install.sh        # -> ~/.local/bin/lllm-relay and ~/.config/lllm/config.json
lllm-relay doctor       # checks the backend, lists models
lllm-relay chat         # terminal chat; --last resumes, -s ID picks a session
```

The relay must run on a machine the phone can SSH into. The model itself can be elsewhere:
just point `base_url` at it.

`~/.config/lllm/config.json`:

```json
{
  "default_provider": "ollama",
  "providers": {
    "ollama":   {"type": "ollama", "base_url": "http://127.0.0.1:11434", "default_model": "qwen3.5:2b",
                 "options": {"num_ctx": 8192}, "keep_alive": "30m"},
    "llamacpp": {"type": "openai", "base_url": "http://127.0.0.1:8080/v1"},
    "openrouter": {"type": "openai", "base_url": "https://openrouter.ai/api/v1",
                   "api_key_file": "~/openrouter.key",
                   "models": ["moonshotai/kimi-k3.1-pro", "qwen/qwen3.8-max-prime"],
                   "default_model": "moonshotai/kimi-k3.1-pro",
                   "params": {"max_tokens": 1024}}
  },
  "system_prompt": "You are a helpful assistant.",
  "sessions_dir": "~/.local/share/lllm/sessions"
}
```

An empty `default_model` means "the first model the backend reports".

- `models` limits the app's model picker to that list (otherwise it shows everything the backend lists).
- The key comes from `api_key` (inline), `api_key_file` (read on each request, so you can rotate it
  without restarting), or `api_key_env` (an environment variable).
- `params` go into every request (`max_tokens`, `temperature`, ...). With OpenRouter, set
  `max_tokens`: without it, OpenRouter reserves the model's whole output budget up front and refuses
  requests from keys with a low spending limit.
- `headers` adds extra HTTP headers.

## 2. Phone

1. Install the app (Obtainium button above).
2. Enter host, port and user; tap **Generate** to create a key on the phone.
3. Copy the shown line into `~/.ssh/authorized_keys` on the server. By default the line is
   locked with `command="…lllm-relay serve",restrict`, so that key can only run the relay.
4. **Save & connect.** The server's host key is pinned on first connect.

In a chat: type `/` for commands (`/new`, `/model`, `/sessions`, `/settings`, `/help`),
tap the model name to switch models, and tap ✕ to interrupt a reply. If the connection drops
mid-reply, the server finishes and saves it, and the app picks it up when it reconnects.

### Agent engine: OpenCode

With `"engine": "opencode"` in `config.json`, the app works directly with the
[OpenCode](https://opencode.ai) service on the server. Your OpenCode sessions show up in the app
and sessions started on the phone show up in OpenCode, with its models, tools and agents.

```json
"engine": "opencode",
"local_engine": "pi",
"opencode": {"workdir": "~", "permission_mode": "auto-read"}
```

The session list then has a switch at the top between OpenCode and `local_engine`: each side shows
its own sessions, and **New session** creates one there.

The relay finds the service with `opencode service status` (starting it if needed) and reads its
password from `~/.config/opencode/service.json`, so the password stays on the server and no port
is opened: the phone still only uses SSH. `lllm-relay doctor` checks the connection.

- OpenCode allows every tool by default, so sessions created from the app get approval rules
  (`workdir` and `permission_mode` above). Sessions started in the terminal keep theirs and show
  as `auto` until you change them with `/mode`.
- **Always** on an approval saves OpenCode's rule for the whole project; the card shows which one.
- Questions from the agent appear as a card, or a notification when the app is in the background.
- If the phone disconnects, OpenCode carries on; the app catches up when it reconnects.
- Older Pi and built-in sessions keep their engine and appear on the `local_engine` side.
- The chat header shows the working folder; **edit folder** under the prompt changes it.

### Web version

`web/lllm_web.py` is the same app in a browser: the session list with its tabs, chats with
streaming, tool calls, approvals and questions, images and videos (with the cost check), model,
mode and folder. It runs on the server next to the relay, uses the same config and sessions,
and listens on `127.0.0.1:18772` only; publish it through a tunnel or reverse proxy.

Access works like gerconsole: one token per person in `~/.config/lllm/web_tokens/<label>`,
sent from the URL fragment (`https://<host>/#t=<token>`, never sent to the server by the browser)
as a Bearer header. Add `&s=<session id>` to open a chat directly.

```bash
web/lllm_web.py tokens add rod        # new token (also: list, revoke rod, link rod)
LLLM_WEB_URL=https://<public host> web/lllm_web.py tokens link rod   # the private link
web/run.sh                            # (re)start the server in tmux session lllm-web
```

**Friends (guest instance).** `--guest` runs a second, separate instance (port 18773, public at
`lllm.lol`) with its own tokens in `~/.config/lllm/web_guest_tokens`. Each guest token sees only
the sessions it created, and only the engines in `"web_guest": {"engines": ["builtin", "image"]}`:
`builtin` is plain chat without tools; add `"video"` to share video generation. Agents (OpenCode,
Pi) are never offered to guests, because they run commands on the server. Guests use your API
keys and credits (OpenRouter for chat, Hugging Face for images).

```bash
web/lllm_web.py --guest tokens add alice     # a token for a friend (list, revoke alice, link alice)
web/lllm_web.py --guest tokens link alice    # https://lllm.lol/#t=…
web/services.sh                              # start both instances if not running; `status` to check
```

### Images

With `"image": {"enabled": true}` in `config.json` the app gets an **Images** tab: describe a
picture to generate it, or tap **+** to attach photos (or tap a result and **Edit**) to change
them; several photos are combined in one edit (up to `"max_inputs"`, default 4).
Tap an image to view it full size or **Save** it to Pictures/lllm. Generation runs on Hugging Face
Inference Providers with your token (`~/.cache/huggingface/token`, billed to your HF credits) and
needs `pip3 install --user huggingface_hub` on the server. Models are configured as
`"models": {"qwen-image": {"generate": "Qwen/Qwen-Image", "edit": "Qwen/Qwen-Image-Edit-2511"}}`.

### Videos

With `"video": {"enabled": true}` the app gets a **Videos** tab: describe a clip, optionally with
pictures (**+**), and it is made by ByteDance's Seedance models on [Replicate](https://replicate.com).
One picture is the first frame; several are reference pictures (characters, style, places), which
needs a 2.x model (`2.0-mini` is the cheapest: up to 9 pictures; 2.5/2.6 take up to 30).
Every clip costs money, so the app shows its price before sending, the default is the cheapest
model (`1-pro-fast` at 480p, about $0.075 for 5 seconds), and the relay enforces
`"daily_cap_usd"` (default $2). Tap the `480p · 5s · ~$0.07` line under the prompt to change
resolution or length; tap the model name for another model. The relay downloads each MP4 as soon as
it is ready (Replicate's links expire after about an hour); tap ▶ to play it, **Save** puts it in
Movies/lllm. Put the Replicate token in `~/.config/lllm/replicate.token` (or `REPLICATE_API_TOKEN`)
on the server only. The Replicate code is ported from `vm.py` in the videomaker project.

### Learn

The personal web console can have a **Learn** tab (off by default: `"learn": {"enabled": true}` in the
relay config): subjects with My notes, Learning notes, About me and
material, edited live together with the Fastlearn app. Fastlearn gets a token that reaches only this
(`web/lllm_web.py tokens --learn add fastlearn`). Contract: [docs/LEARN.md](docs/LEARN.md).

Each subject can also have a **Tutor** chat (off by default: `"tutor": {"enabled": true}` inside `"learn"`):
the same tutor as Fastlearn's, typed instead of spoken. It calls the Claude API directly (Claude Haiku 5.5,
key in `~/.config/lllm/anthropic.key`, `pip install --user --break-system-packages anthropic`), writes on
My notes when asked, and works the questions into Learning notes. See "The tutor" in docs/LEARN.md.

### Videomaker

The Videos tab sends your words straight to the video model. The Videomaker tab talks to a Claude Code
session on the server instead (`videomaker` in the config: `enabled`, `dir`, `tmux`). It can open links, look
at pictures and write the prompt, and it quotes a price before generating. Its spending is **not** counted in
`video.daily_cap_usd`, and guests never get this tab because that session can run commands on the server.

### Agent engine: Pi

With `"engine": "pi"` in `config.json`, new sessions run on [Pi](https://pi.dev) instead of the
relay's own tool loop. For each message the relay starts `pi --mode rpc` on that session's Pi
session (so Pi keeps the full context, with compaction), mirrors its events to the app, and answers
Pi's tool approvals through a small extension it writes to `~/.local/share/lllm/pi/`.
Approvals, Stop, reconnects and notifications work exactly as below.

Setup (Pi needs Node 22.19+; here installed next to the system Node, without sudo):

```bash
mkdir -p ~/.local/node22 && curl -fsSL https://nodejs.org/dist/v22.23.4/node-v22.23.4-linux-arm64.tar.xz \
  | tar -xJ -C ~/.local/node22 --strip-components=1
PATH=~/.local/node22/bin:$PATH npm install -g --prefix ~/.local/node22 --ignore-scripts @earendil-works/pi-coding-agent
```

```json
"engine": "pi",
"pi": {"command": ["~/.local/node22/bin/node", "~/.local/node22/bin/pi"],
       "session_dir": "~/.local/share/lllm/pi-sessions", "args": []}
```

The provider's key is handed to Pi (`OPENROUTER_API_KEY` for OpenRouter); set `pi_provider` /
`pi_key_env` on a provider if the guess is wrong. A Pi session keeps the folder it started in.
Existing sessions keep the engine they were created with.

### Agent mode

New sessions are agents: the model can run commands and read, write and edit files on the server,
as the user the relay runs as (like Claude Code). Each call shows as `● Bash(…)` with its output.
Calls that change things wait for **Allow / Always / Deny** (anything typed in the box goes to the
model as the reason for a denial); with the app in the background you get a notification with
Allow and Deny buttons.

- `/mode` (or tap the mode in the footer) cycles `ask` → `auto-read` (default: reads are automatic)
  → `auto` (nothing asks).
- `/cd PATH` changes the working directory, `/agent off` makes a session chat-only.
- In `config.json`, `"agent": {"enabled", "permission_mode", "workdir", "confine_to", "max_steps",
  "approval_timeout"}` sets the defaults; `confine_to` keeps file tools inside one folder (bash is
  not confined).

Note that an agent can do anything the relay's user can, so the approvals are the safety net.

The connection stays open in the background (also after swiping the app away from Recents),
shown by an ongoing "Connected" notification with a **Disconnect** button. Dropped connections
reconnect on their own, and the phone is kept awake only while a reply is streaming.

## Testing without a model

```bash
python3 relay/tests/test_relay.py              # relay end-to-end tests
python3 relay/tests/mock_ollama.py 11434 0.08  # fake Ollama for trying the app
```

The mock echoes your message back. Include "markdown" for a formatted reply, "think" for
reasoning output, "slow" for a slow reply, or "boom" for a backend error.

## Builds

Every push to `main` builds the APK in GitHub Actions and publishes it as a release.
The debug signing key is committed (`android/app/debug.keystore`) so every build installs
as an update; it is public, so don't reuse it for anything else.
