"use strict";
// lllm in a browser: the same sessions as the Android app, through lllm_web.py.
(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };

  // ---------------------------------------------------------------- token
  // In the URL fragment (#t=...), which browsers never send; we send it on every API call.
  // #s=<session id> opens that session (a bookmarkable chat).
  // #t=...&learn=1 is a Learn-only link (Fastlearn's kind): it opens only the Learn tab.
  const LEARN_ONLY = (() => {
    const on = /(?:^|[#&])learn=1(?:&|$)/.test(location.hash);
    try { if (on) sessionStorage.setItem("lllm_learn", "1"); return on || sessionStorage.getItem("lllm_learn") === "1"; } catch (_) { return on; }
  })();
  const START = (/(?:^|[#&])s=([A-Za-z0-9_-]{1,64})(?:&|$)/.exec(location.hash) || [])[1] || null;
  function readToken() {
    const m = /(?:^|[#&])t=([0-9a-fA-F]{64})(?:&|$)/.exec(location.hash);
    if (m) {
      try { sessionStorage.setItem("lllm_t", m[1]); } catch (_) {}
      history.replaceState(null, "", location.pathname);
      return m[1];
    }
    try { return sessionStorage.getItem("lllm_t") || ""; } catch (_) { return ""; }
  }
  const TOKEN = readToken();
  const AUTH = { Authorization: "Bearer " + TOKEN };

  async function post(path, body) {
    const r = await fetch(path, { method: "POST", headers: { ...AUTH, "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const j = await r.json().catch(() => ({}));
    if (r.status === 401) throw new Error("This link is not valid (or was revoked).");
    if (!r.ok) throw new Error(j.error || ("HTTP " + r.status));
    return j;
  }
  const rpc = async (op, fields = {}) => (await post("/api/rpc", { op, ...fields })).data;
  const blobs = new Map();
  async function blobUrl(path) {
    if (blobs.has(path)) return blobs.get(path);
    const r = await fetch(path, { headers: AUTH });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || "HTTP " + r.status);
    const url = URL.createObjectURL(await r.blob());
    blobs.set(path, url);
    return url;
  }
  const imagePath = (sid, name) => `/api/image?session=${encodeURIComponent(sid)}&image=${encodeURIComponent(name)}`;
  const videoPath = (sid, name) => `/api/video?session=${encodeURIComponent(sid)}&name=${encodeURIComponent(name)}`;

  // ---------------------------------------------------------------- state
  const S = {
    info: null, tab: null, showArchived: false, sessions: [], session: null, messages: [],
    generatingSince: null, ours: false, seq: 0, pendingApproval: null, pendingForm: null,
    live: {}, attachments: [], estimate: null, videoStatus: null, pollTimer: null,
  };
  try { S.tab = localStorage.getItem("lllm_tab"); } catch (_) {}

  let noticeTimer = 0;
  function notice(msg) {
    const n = $("notice");
    n.textContent = msg;
    n.hidden = false;
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { n.hidden = true; }, Math.max(5000, String(msg).length * 80));
  }
  $("notice").onclick = () => { $("notice").hidden = true; };
  const guard = (fn) => async (...a) => { try { return await fn(...a); } catch (e) { notice(e.message); } };

  function setState(text, cls) {
    $("state").textContent = text;
    $("dot").className = "dot " + (cls || "");
  }

  // ---------------------------------------------------------------- formatting
  function ago(sec) {
    const s = Math.max(0, Date.now() / 1000 - sec);
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }
  const money = (x) => "$" + Number(x || 0).toFixed(Number(x || 0) < 0.1 ? 3 : 2);
  const engineName = (e) => ({ opencode: "OpenCode", pi: "Pi", image: "Images", video: "Videos", videomaker: "Videomaker", learn: "Learn", builtin: "Chat" })[e] || "Built-in";

  function inline(text, into) {
    const re = /\*\*([^*]+)\*\*|`([^`]+)`/g;
    let pos = 0, m;
    while ((m = re.exec(text))) {
      into.append(text.slice(pos, m.index));
      into.append(m[1] ? el("b", "", m[1]) : el("code", "", m[2]));
      pos = re.lastIndex;
    }
    into.append(text.slice(pos));
  }
  function markdown(text) {
    const root = el("div", "md");
    const blocks = text.split(/^```[^\n]*\n?/m);
    blocks.forEach((block, i) => {
      if (i % 2 === 1) {
        const pre = el("pre");
        pre.append(el("code", "", block.replace(/\n$/, "")));
        root.append(pre);
        return;
      }
      block.split(/\n{2,}/).forEach((para) => {
        if (!para.trim()) return;
        const p = el("p");
        para.split("\n").forEach((line, j) => {
          if (j) p.append(document.createElement("br"));
          const head = /^#+\s+(.*)/.exec(line);
          const bullet = /^(\s*)[-*]\s+(.*)/.exec(line);
          if (head) { const h = el("h"); inline(head[1], h); p.append(h); }
          else if (bullet) { p.append(bullet[1] + "• "); inline(bullet[2], p); }
          else inline(line, p);
        });
        root.append(p);
      });
    });
    return root;
  }
  function toolLabel(name, args) {
    const a = (k) => { const v = String(args[k] || "").split("\n")[0]; return v.length > 80 ? v.slice(0, 77) + "…" : v; };
    switch (name) {
      case "bash": return `Bash(${a("command")})`;
      case "shell": return `Shell(${a("command")})`;
      case "read": case "read_file": return `Read(${a("path")})`;
      case "write": case "write_file": return `Write(${a("path")})`;
      case "edit": case "edit_file": return `Edit(${a("path")})`;
      case "ls": case "list_dir": return `List(${a("path") || "."})`;
      case "grep": return `Grep(${a("pattern")})`;
      case "find": return `Find(${a("pattern")})`;
      case "glob": return `Glob(${a("pattern")})`;
      case "question": return "Question";
      default: { const v = Object.values(args).find((x) => typeof x === "string"); return `${name}(${v ? v.split("\n")[0].slice(0, 60) : "…"})`; }
    }
  }
  const parseArgs = (s) => { try { return typeof s === "string" ? JSON.parse(s) : (s || {}); } catch (_) { return {}; } };

  // ---------------------------------------------------------------- session list
  const inTab = (s) => {
    if (!S.tab) return true;
    const engines = S.info.engines || [];
    const home = engines.includes(s.engine) ? s.engine : engines.find((e) => !["opencode", "image", "video", "videomaker"].includes(e));
    return home === S.tab;
  };

  const tabList = () => [...((S.info && S.info.engines) || []), ...(S.info && S.info.learn && !LEARN_ONLY ? ["learn"] : [])];

  function renderTabs() {
    const tabs = $("tabs");
    const engines = tabList();
    tabs.hidden = engines.length < 2 || !!S.session;
    tabs.replaceChildren(...engines.map((e) => {
      const b = el("button", e === S.tab ? "on" : "", engineName(e));
      // Videomaker is one ongoing conversation, so its tab opens it directly.
      if (e === "videomaker") { b.onclick = guard(() => openSession(e)); return b; }
      b.onclick = () => { S.tab = e; try { localStorage.setItem("lllm_tab", e); } catch (_) {} showList(); };
      return b;
    }));
  }

  function renderList() {
    renderTabs();
    const list = $("list");
    if (S.tab === "learn") return renderSubjects(list);
    const shown = S.sessions.filter((s) => inTab(s) && !!s.archived === S.showArchived);
    const archived = S.sessions.filter((s) => inTab(s) && s.archived).length;
    $("archived").hidden = !S.showArchived && archived === 0;
    $("archived").textContent = S.showArchived ? "← Active" : `Archived ${archived}`;
    $("title").textContent = S.showArchived ? "Archived" : "lllm";
    if (!shown.length) { list.replaceChildren(el("div", "empty", S.showArchived ? "Nothing archived" : "No sessions yet")); return; }
    list.replaceChildren(...shown.map((s) => {
      const row = el("div", "row");
      const main = el("div", "main");
      const t = el("div", "t");
      if (s.generating) t.append(el("span", "gen"));
      t.append(s.title || "(untitled)");
      main.append(t);
      if (s.preview) main.append(el("div", "p", s.preview));
      main.append(el("div", "m", [s.model, s.message_count ? s.message_count + " msgs" : "", ago(s.updated)].filter(Boolean).join(" · ")));
      main.onclick = () => openSession(s.id);
      const acts = el("div", "acts");
      const act = (label, title, fn) => { const b = el("button", "", label); b.title = title; b.onclick = guard(fn); acts.append(b); };
      act("✎", "Rename", async () => {
        const title = prompt("Rename session", s.title || "");
        if (title && title.trim()) { await rpc("update_session", { session: s.id, title }); await loadSessions(); }
      });
      act(s.archived ? "↺" : "▣", s.archived ? "Unarchive" : "Archive", async () => {
        await rpc("update_session", { session: s.id, archived: !s.archived });
        await loadSessions();
      });
      act("✕", "Delete", async () => {
        if (!confirm(`Delete "${s.title || "(untitled)"}"?`)) return;
        await rpc("delete_session", { session: s.id });
        await loadSessions();
      });
      row.append(main, acts);
      return row;
    }));
  }

  async function loadSessions() {
    if (S.tab === "learn") return loadSubjects();
    const data = await rpc("list_sessions");
    S.sessions = data.sessions || [];
    if (data.warning) notice(data.warning);
    if (!S.session) renderList();
  }

  // ---------------------------------------------------------------- views
  function showList() {
    stopPolling();
    S.session = null;
    S.messages = [];
    $("list").hidden = false;
    $("chat").hidden = true;
    $("footer").hidden = true;
    $("learnview").hidden = true;
    $("back").hidden = !S.showArchived;
    $("new").hidden = S.showArchived;
    $("new").textContent = S.tab === "learn" ? "+ New subject" : "+ New session";
    setState(LEARN_ONLY ? "Learn" : `${S.info.host} · ${S.info.engine}`, "ok");
    renderList();
    loadSessions().catch((e) => notice(e.message));
  }

  async function openSession(id, push = true) {
    if (push) history.pushState({ session: id }, "");
    $("list").hidden = true;
    $("tabs").hidden = true;
    $("new").hidden = true;
    $("back").hidden = false;
    $("chat").hidden = false;
    $("footer").hidden = false;
    $("archived").hidden = true;
    Object.assign(S, { pendingApproval: null, pendingForm: null, live: {}, attachments: [], estimate: null, videoStatus: null });
    S.stick = true;
    $("chat").replaceChildren(el("div", "empty", "Loading…"));
    await reload(id);
  }

  function applyDetail(d) {
    S.session = d;
    S.messages = d.messages || [];
    S.pendingApproval = d.pending_approval ? { ...d.pending_approval, session: d.id } : null;
    S.pendingForm = d.pending_form || null;
    if (!S.ours) S.generatingSince = d.generating ? (S.generatingSince || Date.now()) : null;
  }

  async function reload(id) {
    const d = (await rpc("get_session", { session: id })).session;
    if (S.ours) return;
    applyDetail(d);
    if (d.engine === "video") refreshEstimate();
    renderChat();
    if (d.generating || d.engine === "videomaker") startPolling(id); else stopPolling();
  }

  function startPolling(id) {
    stopPolling();
    S.pollTimer = setInterval(guard(async () => {
      if (!S.session || S.session.id !== id || S.ours) return stopPolling();
      const d = (await rpc("get_session", { session: id, known: S.session.version })).session;
      if (d.unchanged || S.ours || !S.session || S.session.id !== id) return;
      applyDetail(d);
      renderChat();
      // Videomaker can go on by itself (its helper answers, a clip is ready), so it is always watched.
      if (!d.generating && d.engine !== "videomaker") { stopPolling(); if (d.engine === "video") refreshEstimate(); }
    }), 2000);
  }
  function stopPolling() { clearInterval(S.pollTimer); S.pollTimer = null; }

  async function refreshEstimate() {
    if (!S.session || S.session.engine !== "video") return;
    try { S.estimate = await rpc("estimate_video", { session: S.session.id }); } catch (e) { S.estimate = null; notice(e.message); }
    renderFooter();
  }

  // ---------------------------------------------------------------- transcript
  const imageSizes = new Map();
  function mediaImage(sid, name, small) {
    const box = el("div", "media");
    const img = el("img");
    img.alt = name;
    const path = imagePath(sid, name);
    // Known sizes keep the layout still when the chat is redrawn; a first load may push the end down.
    if (imageSizes.has(path)) [img.width, img.height] = imageSizes.get(path);
    img.onload = () => {
      imageSizes.set(path, [img.naturalWidth, img.naturalHeight]);
      if (S.stick) $("chat").scrollTop = $("chat").scrollHeight;
    };
    if (blobs.has(path)) img.src = blobs.get(path);
    else blobUrl(path).then((u) => { img.src = u; }).catch((e) => box.replaceChildren(el("span", "tail err", e.message)));
    img.onclick = () => viewImage(sid, name);
    box.append(img);
    if (small) box.classList.add("small");
    return box;
  }

  function renderChat() {
    const d = S.session;
    if (!d) return;
    const log = $("chat");
    $("title").textContent = d.title || "New session";
    const cwd = d.agent && d.cwd ? " · " + d.cwd : "";
    setState(`${S.info.host}${cwd}`, S.generatingSince ? "busy" : "ok");

    const nodes = [];
    const w = el("div", "welcome");
    w.append(el("b", "", "✻ Welcome to lllm"), document.createElement("br"));
    w.append(`  ${d.provider} · ${d.model}`, document.createElement("br"));
    if (d.engine === "videomaker") {
      w.append("  Tell it what you want, with links and pictures. It writes the prompt, tells you the price, and makes the clip after your OK.",
        document.createElement("br"), "  Its clips are not counted in the daily limit of the Videos tab.");
    } else if (d.engine === "image") w.append("  images · describe a picture, or attach one (+) to edit it");
    else if (d.engine === "video") w.append("  videos · describe a clip, optionally with pictures (+); each clip costs money. " +
      "Your words go straight to the video model, which can't open links.");
    else if (d.agent) w.append(`  ${engineName(d.engine)} agent · ${d.permission_mode} · ${d.cwd}`);
    else w.append("  chat only");
    nodes.push(w);

    const results = {};
    S.messages.forEach((m) => { if (m.role === "tool") results[m.tool_call_id] = m; });
    const replyIndex = S.messages.map((m) => m.role).lastIndexOf("assistant");
    S.messages.forEach((m, i) => {
      if (m.role === "tool") return;
      if (m.role === "user") {
        const u = el("div", "user", m.content);
        (m.images || []).forEach((n) => u.append(mediaImage(d.id, n, true)));
        nodes.push(u);
        return;
      }
      const streaming = !!S.generatingSince && i === replyIndex;
      const a = el("div", "asst");
      if (m.thinking) {
        const t = el("div", "think", "▸ ✻ Thinking");
        const body = el("div", "body", m.thinking.trim());
        body.hidden = !(streaming && !m.content);
        t.onclick = () => { body.hidden = !body.hidden; };
        t.append(body);
        a.append(t);
      }
      (m.images || []).forEach((n) => a.append(mediaImage(d.id, n)));
      (m.videos || []).forEach((n) => {
        const p = el("div", "play");
        p.append(el("b", "", "▶"), "Play video", el("span", "hint", n));
        p.onclick = () => playVideo(d.id, n);
        a.append(p);
      });
      const media = (m.images || []).length || (m.videos || []).length;
      const calls = m.tool_calls || [];
      if (m.content || (!streaming && !calls.length && !media && !m.status)) {
        const say = el("div", "say" + (streaming ? " streaming" : ""));
        say.append(el("span", "bullet", "●"), markdown(m.content || " "));
        a.append(say);
      }
      calls.forEach((c) => a.append(toolView(c, results[c.id], S.live[c.id])));
      const note = { cancelled: "Interrupted by user", interrupted: "Interrupted (relay stopped)", error: "Error: " + (m.error || "unknown") }[m.status];
      const st = m.stats || {};
      const stats = [st.eval_count ? st.eval_count + " tokens" : "", st.tokens_per_sec ? st.tokens_per_sec.toFixed(1) + " tok/s" : "",
        st.wall_sec ? st.wall_sec.toFixed(1) + "s" : "", st.cost_usd ? money(st.cost_usd) : ""].filter(Boolean).join(" · ");
      // Clips that failed before the relay told this case apart only have the raw text.
      const blockedSound = m.error_kind === "audio_copyright" || /output audio may be related to copyright/.test(m.error || "");
      if (m.status === "error" && blockedSound) a.append(soundBlocked(m, i === S.messages.length - 1 && !S.generatingSince));
      else if (note) a.append(el("div", "tail err", note));
      else if (stats && !streaming) a.append(el("div", "tail", stats));
      nodes.push(a);
    });
    if (S.generatingSince) {
      const secs = Math.round((Date.now() - S.generatingSince) / 1000);
      const wk = el("div", "working", "✻ Generating… ");
      wk.append(el("span", "", `(${S.videoStatus ? S.videoStatus + " · " : ""}${secs}s · ■ to interrupt)`));
      nodes.push(wk);
    }
    const top = log.scrollTop;
    log.replaceChildren(...nodes);
    log.scrollTop = S.stick ? log.scrollHeight : top;
    renderFooter();
  }

  function soundBlocked(m, last) {
    const c = el("div", "card");
    c.append(el("div", "", "The model's own copyright filter blocked the soundtrack it had just made, so there is no clip. " +
      "It does not count against today's budget."));
    if (last) {
      const btns = el("div", "btns");
      const silent = el("button", "btn", "Try again without sound");
      silent.onclick = guard(() => retryVideo(true));
      const again = el("button", "btn o", "Try again");
      again.onclick = guard(() => retryVideo(false));
      btns.append(silent, again);
      c.append(btns);
    }
    const id = /request (?:ID: )?([\w-]+)\)/.exec(m.error || "");
    if (id) c.append(el("div", "hint", "Request " + id[1]));
    return c;
  }

  /** Sends the last message again; the price is confirmed as usual. */
  async function retryVideo(silent) {
    const user = [...S.messages].reverse().find((m) => m.role === "user");
    if (!user || S.generatingSince) return;
    if (silent) applyUpdate(await rpc("update_session", { session: S.session.id, options: { audio: false } }));
    const typed = { text: $("input").value, attachments: S.attachments };
    $("input").value = user.content;
    S.attachments = (user.images || []).map((ref) => ({ ref }));
    renderFooter();
    autosize();
    await submit();
    if (typed.text.trim() || typed.attachments.length) { $("input").value = typed.text; S.attachments = typed.attachments; renderFooter(); autosize(); }
  }

  function toolView(call, result, live) {
    const fn = call.function || {};
    const args = parseArgs(fn.arguments);
    const v = el("div", "tool");
    const head = el("div", "head");
    const state = !result ? ["○", "wait"] : result.ok ? ["●", "ok"] : ["●", "err"];
    head.append(el("span", "d " + state[1], state[0] + " "), toolLabel(fn.name, args));
    v.append(head);
    const out = ((result && result.content) || live || "").replace(/\s+$/, "");
    if (out) {
      const lines = out.split("\n");
      const o = el("div", "out", lines.length > 4 ? lines.slice(0, 4).join("\n") : out);
      v.append(o);
      if (lines.length > 4) {
        const more = el("div", "more", `… +${lines.length - 4} lines (tap to expand)`);
        v.append(more);
        v.onclick = () => { const open = more.hidden; o.textContent = open ? lines.slice(0, 4).join("\n") : out; more.hidden = !open; };
      }
    }
    const how = { deny: "denied", timeout: "not approved in time", cancelled: "not run" }[result && result.approval];
    if (how) v.append(el("div", "tail err", how));
    return v;
  }

  // ---------------------------------------------------------------- footer: prompt, cards, meta
  function renderFooter() {
    const d = S.session;
    if (!d) return;
    const card = $("card");
    card.replaceChildren();
    $("composer").hidden = false;
    if (S.pendingForm) { card.append(formCard(S.pendingForm)); $("composer").hidden = true; }
    else if (S.pendingApproval) card.append(approvalCard(S.pendingApproval));

    const maker = d.engine === "videomaker";
    const media = d.engine === "image" || d.engine === "video" || maker;
    $("attach").hidden = !media;
    const att = $("attachment");
    const n = S.attachments.length;
    att.hidden = !(media && n);
    if (n) {
      const most = (S.estimate && S.estimate.max_pictures) || 1;
      const label = maker ? (n === 1 ? "1 picture" : `${n} pictures`) : d.engine === "video" ? (n === 1 ? "first frame" : n <= most ? `${n} reference pictures`
        : `${n} pictures · ${d.model} uses only ${most}, you can switch when sending`)
        : (n === 1 ? "edit this image" : `combine ${n} images`);
      const items = S.attachments.map((a, i) => {
        const box = el("span", "thumb");
        const img = el("img");
        if (a.ref) blobUrl(imagePath(d.id, a.ref)).then((u) => { img.src = u; });
        else img.src = a.preview;
        const x = el("button", "", "✕");
        x.title = "Remove";
        x.onclick = () => { S.attachments.splice(i, 1); renderFooter(); };
        box.append(img, x);
        return box;
      });
      att.replaceChildren(el("div", "hint", label), el("div", "thumbs"));
      att.lastChild.append(...items);
    }
    const input = $("input");
    input.placeholder = maker ? "Tell Videomaker what you want…" : d.engine === "image" ? (n ? "How should it change?" : "Describe an image…")
      : d.engine === "video" ? (n ? "What happens next?" : "Describe a video…") : `Message ${d.model}…`;
    const send = $("send");
    send.textContent = S.generatingSince ? "■" : "➤";
    send.classList.toggle("stop", !!S.generatingSince);
    send.setAttribute("aria-label", S.generatingSince ? "Interrupt" : "Send");

    const meta = $("meta");
    const grow = el("div", "grow");
    const model = el("button", "model", d.model + " ▾");
    model.title = "Change model";
    model.onclick = guard(pickModel);
    if (maker) grow.append(el("span", "", `${d.model} · ${d.note} · not in the daily limit`));
    else grow.append(model);
    if (d.engine === "video" && S.estimate) {
      const e = S.estimate;
      const sound = typeof e.audio === "boolean" ? (e.audio ? " · sound" : " · silent") : "";
      const b = el("button", "acc", `· ${e.resolution} · ${e.duration}s${sound} · ~${money(e.cost_usd)}`);
      b.onclick = videoSettings;
      grow.append(b);
    }
    if (d.agent) {
      const b = el("button", d.permission_mode === "auto" ? "red" : "acc", "· " + d.permission_mode);
      b.title = "Tap to cycle ask → auto-read → auto";
      b.onclick = guard(async () => {
        const modes = ["ask", "auto-read", "auto"];
        const next = modes[(modes.indexOf(d.permission_mode) + 1) % modes.length];
        applyUpdate(await rpc("update_session", { session: d.id, permission_mode: next }));
      });
      grow.append(b);
    }
    meta.replaceChildren(grow);
    const locked = d.engine === "pi" && S.messages.length;
    if (d.agent && d.cwd && !locked) {
      const b = el("button", S.generatingSince ? "" : "acc", "edit folder");
      b.disabled = !!S.generatingSince;
      b.onclick = () => pickFolder(d.cwd);
      meta.append(b);
    }
  }

  function applyUpdate(data) {
    const d = data.session;
    S.session = { ...S.session, ...d, messages: S.session.messages };
    renderChat();
  }

  function approvalCard(p) {
    const args = parseArgs(p.arguments);
    const c = el("div", "card");
    c.append(el("div", "h", `Allow ${toolLabel(p.name, args)}?`));
    const diff = (a, b) => "- " + String(a).replace(/\n/g, "\n- ") + "\n+ " + String(b).replace(/\n/g, "\n+ ");
    let detail = JSON.stringify(args, null, 2);
    if (args.command) detail = args.command;
    else if (args.content !== undefined) detail = String(args.content).slice(0, 1500);
    else if (args.oldString !== undefined) detail = diff(args.oldString, args.newString);
    else if (args.old_string !== undefined) detail = diff(args.old_string, args.new_string);
    else if (Array.isArray(args.edits)) detail = args.edits.map((e) => diff(e.oldText, e.newText)).join("\n⋯\n");
    c.append(el("pre", "", detail));
    const note = el("input");
    note.type = "text";
    note.placeholder = "optional note if you deny…";
    c.append(note);
    const btns = el("div", "btns");
    const go = (decision, label, cls) => {
      const b = el("button", "btn " + cls, label);
      b.onclick = guard(async () => {
        S.pendingApproval = null;
        renderFooter();
        await rpc("approve", { session: p.session || S.session.id, call_id: p.call_id, decision, note: decision === "deny" ? note.value.trim() || null : null });
      });
      btns.append(b);
    };
    go("allow", "Allow", "");
    go("allow_session", "Always", "o");
    go("deny", "Deny", "r");
    c.append(btns);
    const save = p.save || [];
    c.append(el("div", "hint", save.length ? `Always = OpenCode remembers this for the whole project: ${p.name} ${save.join(", ")}`
      : `Always = allow ${p.name} for the rest of this session`));
    return c;
  }

  function formCard(f) {
    const c = el("div", "card");
    c.append(el("div", "h", f.title || "Question"));
    const answers = {};
    const fields = (f.fields || []).filter((x) => !x.hidden);
    fields.forEach((x) => {
      if (x.default !== undefined) answers[x.key] = Array.isArray(x.default) ? new Set(x.default) : x.default;
      if (x.type === "external") { c.append(el("div", "hint", `${x.title || x.key}: ${x.url}`)); return; }
      if (x.title) c.append(el("div", "", x.title));
      if (x.description) c.append(el("div", "hint", x.description));
      const group = el("div");
      const redraw = () => group.querySelectorAll(".choice").forEach((b) => {
        const v = b.dataset.v, cur = answers[x.key];
        const on = x.type === "multiselect" ? cur instanceof Set && cur.has(v) : String(cur) === v;
        b.classList.toggle("on", on);
        b.querySelector(".s").textContent = on ? "● " : "○ ";
      });
      const choice = (value, label, desc) => {
        const b = el("button", "choice");
        b.type = "button";
        b.dataset.v = String(value);
        b.append(el("span", "s", "○ "), label);
        if (desc) b.append(el("small", "", desc));
        b.onclick = () => {
          if (x.type === "multiselect") {
            const set = answers[x.key] instanceof Set ? answers[x.key] : new Set();
            set.has(value) ? set.delete(value) : set.add(value);
            answers[x.key] = set;
          } else answers[x.key] = value;
          redraw();
        };
        group.append(b);
      };
      if (x.type === "boolean") { choice(true, "Yes"); choice(false, "No"); }
      else (x.options || []).forEach((o) => choice(o.value, o.label, o.description));
      if (!(x.options || []).length && x.type !== "boolean" || x.custom) {
        const t = el("input");
        t.type = "text";
        t.placeholder = (x.options || []).length ? "or type your own answer…" : (x.placeholder || "");
        t.oninput = () => { answers[x.key] = t.value; redraw(); };
        group.append(t);
      }
      c.append(group);
      redraw();
    });
    const btns = el("div", "btns");
    const send = el("button", "btn", "Send");
    send.onclick = guard(async () => {
      const answer = {};
      fields.forEach((x) => {
        let v = answers[x.key];
        if (v instanceof Set) v = [...v];
        if (x.type === "integer" && typeof v === "string") v = parseInt(v, 10);
        if (x.type === "number" && typeof v === "string") v = parseFloat(v);
        if (v !== undefined && v !== "" && !(Array.isArray(v) && !v.length) && !Number.isNaN(v)) answer[x.key] = v;
      });
      S.pendingForm = null;
      renderFooter();
      await rpc("form_reply", { session: f.sessionID, form_id: f.id, answer });
    });
    const skip = el("button", "btn o", "Skip");
    skip.onclick = guard(async () => { S.pendingForm = null; renderFooter(); await rpc("form_cancel", { session: f.sessionID, form_id: f.id }); });
    btns.append(send, skip);
    c.append(btns);
    return c;
  }

  // ---------------------------------------------------------------- sending and streaming
  /** Price of the next clip, after settling what to do if the model can't take that many pictures.
   *  Returns the accepted estimate, or null. Nothing typed or attached is cleared before that. */
  async function confirmVideo(d) {
    const check = () => rpc("estimate_video", { session: d.id, pictures: S.attachments.length });
    let e = await check();
    if (!e.pictures_ok) {
      const alt = e.alternative;
      const uses = e.max_pictures === 1 ? "only one picture, as the first frame" : `at most ${e.max_pictures} pictures`;
      const buttons = [["Cancel", false, "o"], [e.max_pictures === 1 ? `Keep only the first · ${money(e.cost_usd)}`
        : `Keep the first ${e.max_pictures} · ${money(e.cost_usd)}`, "first", "o"]];
      if (alt && alt.allowed) buttons.push([`Switch to ${alt.model} · ${money(alt.cost_usd)}`, "switch", ""]);
      const choice = await modal(`${S.attachments.length} pictures`, el("div", "",
        `${e.model} uses ${uses}.` + (alt ? `\n\n${alt.model} can combine all of them. A ${alt.duration} s clip at ${alt.resolution} ` +
          `costs ${money(alt.cost_usd)} instead of ${money(e.cost_usd)}` + (alt.allowed ? "." : ", which is over what is left of today's budget.")
          : "\n\nNo model takes that many.")), buttons);
      if (!choice) return null;
      if (choice === "first") S.attachments = S.attachments.slice(0, e.max_pictures);
      else applyUpdate(await rpc("update_session", { session: d.id, model: alt.model,
        options: { resolution: alt.resolution, duration: alt.duration } }));
      e = await check();
    }
    S.estimate = e;
    renderFooter();
    const over = S.info.engine === "guest" ? "\n\nTry again tomorrow, or pick a cheaper model, resolution or length."
      : "\n\nRaise video.daily_cap_usd in the relay config, or pick a cheaper model, resolution or length.";
    const n = S.attachments.length;
    const pictures = (n > 1 ? `, using ${n} pictures` : n === 1 ? ", starting from your picture" : "") +
      (e.audio === false ? ", without sound" : "");
    const link = !/https?:\/\/|www\./i.test($("input").value) ? "" : "Your text has a link. The video model can't open links: it only reads the words." +
      (S.info.engines.includes("videomaker") ? " For that, use the Videomaker tab." : " Describe what is in it instead.") + "\n\n";
    const ok = await modal(e.allowed ? "Generate this video?" : "Daily video budget reached",
      el("div", "", `${link}About ${money(e.cost_usd)}: ${e.duration} s at ${e.resolution} with ${e.model}${pictures}.\n` +
        `Today: ${money(e.spent_today_usd)} of ${money(e.daily_cap_usd)}.` + (e.allowed ? "" : over)),
      e.allowed ? [["Cancel", false, "o"], [`Generate · ${money(e.cost_usd)}`, true, ""]] : [["Close", false, "o"]]);
    return ok ? e : null;
  }

  /** Puts a refused message back in the box, unless something new was typed meanwhile. */
  function restoreDraft(draft) {
    if (!$("input").value) { $("input").value = draft.text; autosize(); }
    if (!S.attachments.length) S.attachments = draft.attachments;
  }

  async function submit() {
    const d = S.session;
    const text = $("input").value.trim();
    if (!d || !text || S.generatingSince) return;
    if (d.engine === "videomaker") return tellVideomaker(d, text);
    if (d.engine === "video" && !await confirmVideo(d)) return;
    const draft = { text, attachments: S.attachments };
    const images = S.attachments.map((a) => (a.ref ? { ref: a.ref } : { data: a.data }));
    S.attachments = [];
    $("input").value = "";
    autosize();
    stopPolling();
    S.messages = [...S.messages, { role: "user", content: text, images: images.filter((i) => i.ref).map((i) => i.ref) },
      { role: "assistant", content: "", partial: true }];
    S.generatingSince = Date.now();
    S.ours = true;
    S.stick = true;
    renderChat();
    let seq;
    try {
      seq = (await post("/api/chat", { session: d.id, text, images })).seq;
    } catch (e) {
      S.ours = false;
      S.generatingSince = null;
      S.messages = S.messages.slice(0, -2);
      restoreDraft(draft);
      renderChat();
      throw e;
    }
    stream(d.id, seq, draft);
  }

  /** Types the message into the Videomaker session on the server; polling then shows what it does. */
  async function tellVideomaker(d, text) {
    const draft = { text, attachments: S.attachments };
    const images = S.attachments.map((a) => (a.ref ? { ref: a.ref } : { data: a.data }));
    S.attachments = [];
    $("input").value = "";
    autosize();
    S.messages = [...S.messages, { role: "user", content: text, images: images.filter((i) => i.ref).map((i) => i.ref) }];
    S.generatingSince = Date.now();
    S.ours = S.stick = true;
    renderChat();
    let sent = null, failed = null;
    try { sent = (await rpc("send_message", { session: d.id, text, images })).session; } catch (e) { failed = e; }
    S.ours = false;
    if (!S.session || S.session.id !== d.id) { if (failed) throw failed; return; }
    if (failed) { restoreDraft(draft); S.generatingSince = null; await reload(d.id).catch(() => {}); throw failed; }
    applyDetail(sent);
    renderChat();
    startPolling(d.id);
  }

  const reply = () => { for (let i = S.messages.length - 1; i >= 0; i--) if (S.messages[i].role === "assistant") return S.messages[i]; return null; };

  async function stream(sid, seq, draft) {
    let finished = false, failures = 0;
    while (!finished && S.session && S.session.id === sid) {
      let batch;
      try {
        const r = await fetch(`/api/events?session=${encodeURIComponent(sid)}&since=${seq}`, { headers: AUTH });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || "HTTP " + r.status);
        batch = await r.json();
        failures = 0;
      } catch (e) {
        if (++failures > 5) { notice("Lost the stream: " + e.message); break; }
        await new Promise((res) => setTimeout(res, 2000));
        continue;
      }
      for (const ev of batch.events) {
        seq = ev.seq;
        const r = reply();
        switch (ev.type) {
          case "delta": if (r) r.content += ev.text; break;
          case "thinking": if (r) r.thinking = (r.thinking || "") + ev.text; break;
          case "tool_call": {
            const known = S.messages.some((m) => (m.tool_calls || []).some((c) => c.id === ev.call_id));
            if (r && !known) r.tool_calls = [...(r.tool_calls || []), { id: ev.call_id, function: { name: ev.name, arguments: JSON.stringify(ev.arguments) } }];
            if (ev.needs_approval) S.pendingApproval = { session: sid, call_id: ev.call_id, name: ev.name, arguments: ev.arguments, save: ev.save || [] };
            break;
          }
          case "tool_output": S.live[ev.call_id] = (S.live[ev.call_id] || "") + ev.text; break;
          case "tool_result":
            S.messages.push({ role: "tool", tool_call_id: ev.call_id, content: ev.output, ok: ev.ok, approval: ev.approval });
            delete S.live[ev.call_id];
            if (S.pendingApproval && S.pendingApproval.call_id === ev.call_id) S.pendingApproval = null;
            break;
          case "approval_resolved": if (S.pendingApproval && S.pendingApproval.call_id === ev.call_id) S.pendingApproval = null; break;
          case "form": S.pendingForm = ev.form; break;
          case "form_resolved": if (S.pendingForm && S.pendingForm.id === ev.form_id) S.pendingForm = null; break;
          case "turn": S.messages.push({ role: "assistant", content: "", partial: true }); break;
          case "progress": S.videoStatus = ev.status; break;
          // Refused before starting: nothing was saved on the server, so give the message back.
          case "error": notice(ev.error); if (S.session && S.session.id === sid) restoreDraft(draft); finished = true; break;
          case "end": finished = true; break; // a failure is shown in the chat
        }
      }
      if (!batch.running) finished = true;
      if (S.session && S.session.id === sid) renderChat();
    }
    S.ours = false;
    S.generatingSince = null;
    S.videoStatus = null;
    S.pendingApproval = null;
    S.live = {};
    if (S.session && S.session.id === sid) await reload(sid).catch((e) => notice(e.message));
  }

  // ---------------------------------------------------------------- learn
  // Subjects with text pages that Fastlearn also reads and writes (docs/LEARN.md). A page saves
  // as you type; changes from elsewhere arrive by long-polling and are merged into the box.
  const L = { s: null, page: "notes", base: {}, dirty: false, saving: null, conflict: false, timer: 0, gen: 0, ta: null };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const learnKey = () => (crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2) + Date.now().toString(36));
  async function learnApi(path, method = "GET", body) {
    const r = await fetch("/api/learn/" + path, { method, headers: { ...AUTH, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body) });
    const j = await r.json().catch(() => ({}));
    if (r.status === 401) throw new Error("This link is not valid (or was revoked).");
    return { status: r.status, body: j };
  }
  async function learnCall(path, method, body) {
    const r = await learnApi(path, method, body);
    if (r.status >= 400) throw new Error(r.body.error || "HTTP " + r.status);
    return r.body;
  }
  const lpage = (id) => L.s && L.s.pages.find((p) => p.id === id);

  async function loadSubjects() {
    S.subjects = (await learnCall("subjects")).subjects;
    if (!S.session && !L.s) renderList();
  }

  function renderSubjects(list) {
    $("archived").hidden = true;
    const subjects = S.subjects || [];
    if (!subjects.length) {
      list.replaceChildren(el("div", "empty", "No subjects yet. Fastlearn's subjects appear here once it is connected, or start one with + New subject."));
      return;
    }
    list.replaceChildren(...subjects.map((s) => {
      const row = el("div", "row");
      const main = el("div", "main");
      main.append(el("div", "t", s.name));
      main.onclick = guard(() => openSubject(s.id));
      const acts = el("div", "acts");
      const act = (label, title, fn) => { const b = el("button", "", label); b.title = title; b.onclick = guard(fn); acts.append(b); };
      act("✎", "Rename", async () => {
        const name = prompt("Rename subject", s.name);
        if (name && name.trim()) { await learnCall(`subjects/${s.id}`, "PUT", { name }); await loadSubjects(); }
      });
      act("✕", "Delete", async () => {
        if (!confirm(`Delete "${s.name}" with all its notes and material? This cannot be undone.`)) return;
        await learnCall(`subjects/${s.id}`, "DELETE");
        await loadSubjects();
      });
      row.append(main, acts);
      return row;
    }));
  }

  async function newSubject() {
    const name = prompt("Name of the new subject");
    if (!name || !name.trim()) return;
    const s = await learnCall("subjects", "POST", { name, key: learnKey() });
    await openSubject(s.id);
  }

  async function openSubject(id, push = true) {
    if (push) history.pushState({ subject: id }, "");
    const s = await learnCall(`subjects/${encodeURIComponent(id)}`);
    Object.assign(L, { s, page: "notes", base: {}, dirty: false, saving: null, conflict: false, gen: L.gen + 1 });
    s.pages.forEach((p) => { L.base[p.id] = { rev: p.rev, text: p.text }; });
    for (const id of ["list", "tabs", "new", "archived", "chat", "footer"]) $(id).hidden = true;
    $("back").hidden = false;
    const v = $("learnview");
    v.hidden = false;
    const ta = el("textarea", "ltext");
    ta.spellcheck = true;
    ta.addEventListener("input", () => { L.dirty = true; learnStatus(); clearTimeout(L.timer); L.timer = setTimeout(guard(learnSave), 800); });
    L.ta = ta;
    v.replaceChildren(el("nav", "lpages"), el("div", "lbar"), ta, buildTutor());
    selectPage("notes", true);
    if (tutorOn()) tutorApi("POST", { op: "opened", subject: id }).catch(() => {}); // other subjects' questions go into their notes
    setState("live · changes from Fastlearn appear here", "ok");
    learnPoll(L.gen);
  }

  async function closeSubject() {
    await learnFlush().catch(() => {});
    L.gen++;
    T.gen++;
    L.s = null;
    showList();
  }

  async function reloadSubject() {
    await learnFlush();
    const d = await learnCall(`subjects/${L.s.id}`);
    applySubject(d);
  }

  async function selectPage(id, first) {
    if (!first) await learnFlush();
    if (id === "tutor" && tutorOn()) {
      L.page = "tutor";
      L.dirty = false;
      showTutor(true);
      learnChrome();
      return;
    }
    showTutor(false);
    const p = lpage(id) || lpage("notes");
    L.page = p.id;
    L.dirty = false;
    L.conflict = false;
    L.base[p.id] = { rev: p.rev, text: p.text };
    L.ta.value = p.text;
    L.ta.placeholder = { notes: "Your notes. Fastlearn adds lines here when you ask it to write something down.",
      learning: "What Fastlearn has learned about how you are doing. It updates this after each session.",
      about: "About you: level, goals, how you like to be taught.", material: "Paste or type material here." }[p.kind];
    L.ta.scrollTop = 0;
    learnChrome();
  }

  function learnChrome() {
    if (!L.s) return;
    $("title").textContent = L.s.name;
    const v = $("learnview");
    const chips = v.querySelector(".lpages");
    const tabs = [...(tutorOn() ? [{ id: "tutor", title: "Tutor" }] : []), ...L.s.pages];
    chips.replaceChildren(...tabs.map((p) => {
      const b = el("button", p.id === L.page ? "on" : "", p.title);
      b.onclick = guard(() => selectPage(p.id));
      return b;
    }));
    const on = chips.querySelector(".on");
    if (on) { // keep the open page's chip on screen
      const row = chips.getBoundingClientRect(), chip = on.getBoundingClientRect();
      if (chip.left < row.left || chip.right > row.right) chips.scrollLeft += chip.left - row.left - 12;
    }
    learnStatus();
  }

  async function addMaterial() {
    const title = prompt("Title of the material (a chapter, an article…)");
    if (!title || !title.trim()) return;
    await learnFlush();
    const p = await learnCall(`subjects/${L.s.id}/pages`, "POST", { title, text: "", key: learnKey() });
    if (!lpage(p.id)) L.s.pages.push(p);
    await selectPage(p.id);
  }

  function learnStatus(error) {
    const bar = $("learnview").querySelector(".lbar");
    if (bar && L.page === "tutor") return tutorBar(bar);
    const p = lpage(L.page);
    if (!bar || !p) return;
    const state = error ? el("span", "grow err", error)
      : el("span", "grow", (L.saving ? "saving…" : L.dirty ? "editing…" : "saved") + ` · ${L.ta.value.length.toLocaleString()} / 240,000`);
    const history = el("button", "", "History");
    history.onclick = guard(learnHistory);
    const add = el("button", "", "+ Material");
    add.onclick = guard(addMaterial);
    bar.replaceChildren(state, history, add);
    if (p.kind === "material") {
      const rename = el("button", "", "Rename");
      rename.onclick = guard(async () => {
        const title = prompt("Title", p.title);
        if (!title || !title.trim()) return;
        await learnCall(`subjects/${L.s.id}/pages/${p.id}`, "PUT", { title });
        p.title = title.trim();
        learnChrome();
      });
      const del = el("button", "", "Delete");
      del.onclick = guard(async () => {
        if (!confirm(`Delete the material "${p.title}"?`)) return;
        L.dirty = false;
        await learnCall(`subjects/${L.s.id}/pages/${p.id}`, "DELETE");
        L.s.pages = L.s.pages.filter((x) => x.id !== p.id);
        await selectPage("notes", true);
      });
      bar.append(rename, del);
    }
  }

  /** Puts text in the box without moving the cursor when what is before it did not change. */
  function setBoxText(t) {
    const ta = L.ta;
    if (ta.value === t) return;
    const focused = document.activeElement === ta, a = ta.selectionStart, b = ta.selectionEnd, top = ta.scrollTop;
    const keep = t.startsWith(ta.value.slice(0, a));
    ta.value = t;
    if (focused) { if (keep) ta.setSelectionRange(a, b); else ta.setSelectionRange(t.length, t.length); }
    ta.scrollTop = top;
  }

  /** A page as the server has it now: update the cache and, for the open page, the box. */
  function mergeRemote(sp) {
    const p = lpage(sp.id);
    if (!p) return;
    p.title = sp.title;
    if (sp.text === undefined || sp.rev <= (L.base[sp.id] || { rev: 0 }).rev) return; // nothing new, or our own save
    p.rev = sp.rev;
    p.text = sp.text;
    const base = L.base[sp.id];
    L.base[sp.id] = { rev: sp.rev, text: sp.text };
    if (sp.id !== L.page) return;
    if (L.saving && L.saving.text === sp.text) return; // the save on its way: ours
    if (!L.dirty) { setBoxText(sp.text); learnStatus(); return; }
    // Typing here, and it changed elsewhere too.
    if (sp.text.startsWith(base.text)) setBoxText(L.ta.value + sp.text.slice(base.text.length)); // e.g. a line from the phone
    else { L.conflict = true; notice("This page was also changed elsewhere. Your version is kept; the other one is in History."); }
    clearTimeout(L.timer);
    L.timer = setTimeout(guard(learnSave), 300);
  }

  function applySubject(d) {
    if (!L.s || d.id !== L.s.id) return;
    L.s.name = d.name;
    L.s.rev = d.rev;
    const known = new Map(L.s.pages.map((p) => [p.id, p]));
    L.s.pages = d.pages.map((sp) => known.get(sp.id) || { ...sp, text: sp.text || "" });
    d.pages.forEach((sp) => { if (!L.base[sp.id]) L.base[sp.id] = { rev: sp.rev, text: sp.text || "" }; else mergeRemote(sp); });
    if (L.page !== "tutor" && !lpage(L.page)) { notice("This page was deleted elsewhere."); L.dirty = false; selectPage("notes", true); return; }
    learnChrome();
  }

  async function learnSave() {
    if (!L.s || L.saving || !L.dirty) return;
    clearTimeout(L.timer);
    const pid = L.page, sid = L.s.id, gen = L.gen, text = L.ta.value, base = L.base[pid];
    L.saving = { text };
    learnStatus();
    let r;
    try {
      r = await learnApi(`subjects/${sid}/pages/${pid}`, "PUT", { base: base.rev, text, keep_previous: L.conflict || undefined });
    } catch (e) {
      L.saving = null;
      if (gen === L.gen) { learnStatus("not saved: " + e.message + " · retrying"); L.timer = setTimeout(guard(learnSave), 3000); }
      return;
    }
    L.saving = null;
    if (gen !== L.gen) return;
    const p = lpage(pid);
    if (r.status === 200) {
      L.conflict = false;
      if (p) { p.rev = Math.max(p.rev, r.body.rev); p.text = text; }
      L.base[pid] = { rev: r.body.rev, text };
      if (pid === L.page) {
        if (L.ta.value === text) L.dirty = false;
        else L.timer = setTimeout(guard(learnSave), 300); // typed while saving
      }
      learnStatus();
    } else if (r.status === 409 && r.body.page) {
      mergeRemote(r.body.page); // takes in the other change, then saves again
    } else if (r.status === 404) {
      notice(r.body.error || "Gone");
      L.dirty = false;
      await reloadSubject().catch(() => closeSubject());
    } else {
      learnStatus("not saved: " + (r.body.error || "HTTP " + r.status));
    }
  }

  async function learnFlush() {
    while (L.saving) await sleep(100);
    if (L.dirty) await learnSave();
    while (L.saving) await sleep(100);
  }

  // The tutor: a typed chat with Fastlearn's tutor about the open subject (web/tutor.py). It reads
  // the pages fresh for every question and writes on My notes when asked to.
  const T = { v: null, view: null, gen: 0, box: null, list: null, input: null, send: null, stick: true, error: null };
  const tutorOn = () => !LEARN_ONLY && !!(S.info && S.info.tutor);
  async function tutorApi(method, body, query = "") {
    const r = await fetch("/api/tutor" + query, { method, headers: { ...AUTH, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined });
    return { status: r.status, body: await r.json().catch(() => ({})) };
  }
  function tutorLanguage() {
    try { return new Intl.DisplayNames(["en"], { type: "language" }).of((navigator.language || "en").split("-")[0]) || "English"; }
    catch (_) { return "English"; }
  }

  function buildTutor() {
    const box = el("div", "tchat");
    box.hidden = true;
    const list = el("div", "log tmsgs");
    const form = el("form", "composer tcompose");
    const input = el("textarea");
    input.rows = 1;
    input.placeholder = "Ask the tutor…";
    input.enterKeyHint = "send";
    const send = el("button", "send", "➤");
    send.type = "submit";
    send.setAttribute("aria-label", "Send");
    form.append(input, send);
    form.onsubmit = (e) => { e.preventDefault(); guard(tutorSend)(); };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !matchMedia("(pointer: coarse)").matches) { e.preventDefault(); guard(tutorSend)(); }
    });
    list.addEventListener("scroll", () => { T.stick = list.scrollHeight - list.scrollTop - list.clientHeight < 40; });
    box.append(list, form);
    Object.assign(T, { box, list, input, send, view: null, v: null, error: null });
    return box;
  }

  function showTutor(on) {
    if (!T.box) return;
    T.box.hidden = !on;
    L.ta.hidden = on;
    T.gen++;
    if (on) { T.stick = true; T.v = null; renderTutor(); tutorPoll(T.gen); }
  }

  async function tutorPoll(gen) {
    let failures = 0;
    while (L.s && gen === T.gen) {
      let r;
      try {
        r = await tutorApi("GET", null, `?subject=${L.s.id}&wait=20` + (T.v === null ? "" : `&v=${T.v}`));
        failures = 0;
      } catch (e) {
        if (gen !== T.gen) return;
        T.error = "reconnecting…";
        renderTutor();
        await sleep(Math.min(10000, 1000 * ++failures));
        continue;
      }
      if (gen !== T.gen) return;
      if (r.status >= 400) { T.error = r.body.error || "HTTP " + r.status; renderTutor(); await sleep(5000); continue; }
      const was = T.error;
      T.error = null;
      if (r.body.unchanged) { if (was) renderTutor(); continue; }
      T.v = r.body.v;
      if (!T.view || r.body.v >= T.view.v) T.view = r.body;
      renderTutor();
    }
  }

  function renderTutor() {
    if (!T.box || T.box.hidden || !L.s) return;
    const d = T.view || { messages: [], busy: false };
    const nodes = [];
    if (!d.messages.length && !d.busy) {
      nodes.push(el("div", "welcome", `Ask anything about ${L.s.name}. The tutor reads your material, About me, Learning notes and My notes, `
        + "and writes on My notes when you ask it to. What you ask here goes into the Learning notes, so Fastlearn knows it too."));
    }
    const say = (text, streaming) => {
      const s = el("div", "say" + (streaming ? " streaming" : ""));
      s.append(el("span", "bullet", "●"), markdown(text));
      return s;
    };
    d.messages.forEach((m) => {
      if (m.role === "user") return nodes.push(el("div", "user", m.shown));
      if (m.role === "error") return nodes.push(el("div", "tail err", m.shown));
      const a = el("div", "asst");
      if (m.shown) a.append(say(m.shown));
      (m.writes || []).forEach((w) => a.append(el("div", "tail" + (w.ok ? "" : " err"),
        w.ok ? (w.kind === "note" ? "Written on My notes" : "Changed on My notes") : "My notes not changed: " + w.why)));
      const end = { stopped: "Stopped", cut: "The answer was too long and was cut off here.", refused: "Claude declined to answer this." }[m.end];
      if (end) a.append(el("div", "tail err", end));
      nodes.push(a);
    });
    if (d.busy) { const a = el("div", "asst"); a.append(say(d.partial || "…", true)); nodes.push(a); }
    if (T.error) nodes.push(el("div", "tail err", T.error));
    T.list.replaceChildren(...nodes);
    if (T.stick) T.list.scrollTop = T.list.scrollHeight;
    T.send.textContent = d.busy ? "■" : "➤";
    T.send.classList.toggle("stop", !!d.busy);
    T.send.setAttribute("aria-label", d.busy ? "Stop" : "Send");
    learnStatus();
  }

  function tutorBar(bar) {
    const d = T.view || {};
    const info = el("span", "grow", d.busy ? "answering…" : d.pending
      ? `${d.pending} question${d.pending > 1 ? "s" : ""} not yet in Learning notes` : "writes on My notes when you ask");
    const fresh = el("button", "", "New chat");
    fresh.onclick = guard(async () => {
      if (!confirm("Start a new chat? What you asked so far goes into the Learning notes first.")) return;
      const r = await tutorApi("POST", { op: "new", subject: L.s.id });
      if (r.status >= 400) throw new Error(r.body.error || "HTTP " + r.status);
    });
    bar.replaceChildren(info, fresh);
  }

  async function tutorSend() {
    if (T.view && T.view.busy) {
      await tutorApi("POST", { op: "cancel", subject: L.s.id });
      return;
    }
    const text = T.input.value.trim();
    if (!text) return;
    const body = { op: "ask", subject: L.s.id, text, language: tutorLanguage(), key: learnKey() };
    let r;
    for (let i = 0; ; i++) { // the same key: a question resent after a lost answer isn't asked twice
      try { r = await tutorApi("POST", body); break; } catch (e) { if (i >= 2) throw e; await sleep(1500); }
    }
    if (r.status >= 400) throw new Error(r.body.error || "HTTP " + r.status);
    T.input.value = "";
    T.stick = true;
    if (!T.view || r.body.v > T.view.v) T.view = r.body; // the live connection may already have newer
    renderTutor();
  }

  async function learnPoll(gen) {
    let failures = 0;
    while (L.s && gen === L.gen) {
      let r;
      try {
        r = await learnApi(`subjects/${L.s.id}?since=${L.s.rev}&wait=20`);
        failures = 0;
      } catch (e) {
        if (gen !== L.gen) return;
        setState("reconnecting…", "err");
        await sleep(Math.min(10000, 1000 * ++failures));
        continue;
      }
      if (gen !== L.gen) return;
      if (r.status === 404) { notice("This subject was deleted."); L.dirty = false; return closeSubject(); }
      if (r.status >= 400) { setState(r.body.error || "HTTP " + r.status, "err"); await sleep(5000); continue; }
      setState("live · changes from Fastlearn appear here", "ok");
      if (r.body.unchanged) L.s.rev = r.body.rev;
      else applySubject(r.body);
    }
  }

  async function learnHistory() {
    await learnFlush();
    const p = lpage(L.page);
    const { versions } = await learnCall(`subjects/${L.s.id}/pages/${p.id}/history`);
    const body = el("div");
    if (!versions.length) body.append(el("div", "hint", "No earlier versions yet. One is kept every couple of minutes while you type, and whenever Fastlearn changes the page."));
    let chosen = null;
    const picked = new Promise((resolve) => {
      versions.forEach((v) => {
        const b = el("button", "choice");
        const who = (v.writer || "").startsWith("learn:") ? "Fastlearn" : v.writer === "web:tutor" ? "Tutor" : "web";
        b.append(el("span", "s", `${ago(v.at)} · ${who} · ${v.chars.toLocaleString()} chars`), document.createElement("br"),
          (v.preview || "(empty)").slice(0, 160));
        b.onclick = () => { chosen = v; $("modal").hidden = true; resolve(); };
        body.append(b);
      });
    });
    modal(`History · ${p.title}`, body, [["Close", false, "o"]]);
    await picked;
    if (!chosen || !await modal("Restore this version?", el("div", "", "The current text is kept in History, so you can go back."),
      [["Cancel", false, "o"], ["Restore", true, ""]])) return;
    await learnCall(`subjects/${L.s.id}/pages/${p.id}/restore`, "POST", { version: chosen.version });
    await reloadSubject();
    L.ta.value = lpage(p.id).text;
    L.base[p.id] = { rev: lpage(p.id).rev, text: L.ta.value };
    learnStatus();
  }

  // ---------------------------------------------------------------- dialogs
  function modal(title, body, buttons, full) {
    return new Promise((resolve) => {
      const m = $("modal"), box = m.querySelector(".box");
      m.classList.toggle("full", !!full);
      const done = (v) => { m.hidden = true; resolve(v); };
      const h = el("h3", "", title);
      const scroll = el("div", "scroll");
      scroll.style.whiteSpace = "pre-wrap";
      scroll.append(body);
      const btns = el("div", "btns");
      buttons.forEach(([label, value, cls]) => {
        const b = el("button", "btn " + (cls || ""), label);
        b.onclick = () => done(typeof value === "function" ? value() : value);
        btns.append(b);
      });
      box.replaceChildren(h, scroll, btns);
      m.onclick = (e) => { if (e.target === m) done(false); };
      m.hidden = false;
    });
  }

  async function pickModel() {
    const d = S.session;
    const provider = d.provider;
    const { models, details } = await rpc("list_models", provider ? { provider } : {});
    const body = el("div");
    let chosen = null;
    const p = new Promise((res) => {
      models.forEach((name) => {
        const b = el("button", "choice" + (name === d.model ? " on" : ""));
        b.append(el("span", "s", name === d.model ? "● " : "○ "), name);
        const info = details && details[name];
        if (info) b.append(el("small", "", `${money(info.rate_usd * 5)} for 5 s at ${info.resolution} · ` +
          (info.max_pictures > 1 ? `up to ${info.max_pictures} pictures` : "one picture")));
        b.onclick = () => { chosen = name; $("modal").hidden = true; res(); };
        body.append(b);
      });
    });
    modal("Model", body, [["Close", false, "o"]]);
    await p;
    if (!chosen) return;
    applyUpdate(await rpc("update_session", { session: d.id, model: chosen }));
    notice("Model set to " + chosen);
    if (d.engine === "video") refreshEstimate();
  }

  async function pickFolder(start) {
    let path = start;
    const body = el("div");
    const field = el("input");
    field.type = "text";
    field.style.width = "100%";
    const list = el("div");
    const open = guard(async (target) => {
      list.replaceChildren(el("div", "hint", "Loading…"));
      const r = await rpc("list_dirs", { path: target });
      path = r.path;
      field.value = r.path;
      const items = [];
      if (r.parent) { const up = el("button", "folder", "↑ .."); up.onclick = () => open(r.parent); items.push(up); }
      r.dirs.forEach((n) => { const b = el("button", "folder", n + "/"); b.onclick = () => open(r.path.replace(/\/$/, "") + "/" + n); items.push(b); });
      if (!r.dirs.length) items.push(el("div", "hint", "No subfolders"));
      list.replaceChildren(...items);
    });
    field.onkeydown = (e) => { if (e.key === "Enter") open(field.value.trim()); };
    body.append(field, list);
    open(start);
    const use = await modal("Working folder", body, [["Cancel", false, "o"], ["Use this folder", () => field.value.trim() || path, ""]]);
    if (!use) return;
    try {
      applyUpdate(await rpc("update_session", { session: S.session.id, cwd: use }));
      notice("Folder: " + S.session.cwd);
    } catch (e) { notice(e.message); }
  }

  async function videoSettings() {
    const e = S.estimate;
    if (!e) return;
    let resolution = e.resolution, duration = e.duration, audio = e.audio;
    const body = el("div");
    const group = (label, values, get, set, fmt) => {
      body.append(el("div", "hint", label));
      const bs = values.map((v) => {
        const b = el("button", "choice");
        b.onclick = () => { set(v); bs.forEach((x, i) => { const on = values[i] === get(); x.classList.toggle("on", on); x.querySelector(".s").textContent = on ? "● " : "○ "; }); };
        b.append(el("span", "s", v === get() ? "● " : "○ "), fmt(v));
        b.classList.toggle("on", v === get());
        body.append(b);
        return b;
      });
    };
    group("Resolution", e.resolutions, () => resolution, (v) => { resolution = v; }, (v) => v);
    group("Length", [5, 10], () => duration, (v) => { duration = v; }, (v) => v + " seconds");
    if (typeof e.audio === "boolean") group("Sound", [true, false], () => audio, (v) => { audio = v; }, (v) => (v ? "On" : "Off"));
    else body.append(el("div", "hint", `${e.model} makes silent clips; the 2.x models add sound.`));
    body.append(el("div", "hint", "Change the model by tapping its name."));
    if (!await modal("Video settings", body, [["Cancel", false, "o"], ["Apply", true, ""]])) return;
    try {
      const options = typeof audio === "boolean" ? { resolution, duration, audio } : { resolution, duration };
      applyUpdate(await rpc("update_session", { session: S.session.id, options }));
      await refreshEstimate();
    } catch (err) { notice(err.message); }
  }

  function viewImage(sid, name) {
    const box = el("div", "media");
    const img = el("img");
    blobUrl(imagePath(sid, name)).then((u) => { img.src = u; });
    box.append(img);
    modal(name, box, [
      ["Save", () => { saveBlob(imagePath(sid, name), `lllm-${sid}-${name}`); return false; }, ""],
      ["Use in next message", () => {
        if (!S.attachments.some((a) => a.ref === name)) S.attachments.push({ ref: name });
        renderFooter();
        return false;
      }, "o"],
      ["Close", false, "o"],
    ], true);
  }

  function playVideo(sid, name) {
    const box = el("div", "media");
    box.append(el("div", "hint", "Loading video…"));
    blobUrl(videoPath(sid, name)).then((u) => {
      const v = el("video");
      v.src = u; v.controls = true; v.autoplay = true; v.loop = true; v.playsInline = true;
      box.replaceChildren(v);
    }).catch((e) => box.replaceChildren(el("div", "tail err", e.message)));
    modal(name, box, [["Save", () => { saveBlob(videoPath(sid, name), `lllm-${sid}-${name}`); return false; }, ""], ["Close", false, "o"]], true);
  }

  async function saveBlob(path, filename) {
    try {
      const a = el("a");
      a.href = await blobUrl(path);
      a.download = filename;
      document.body.append(a);
      a.click();
      a.remove();
    } catch (e) { notice(e.message); }
  }

  // ---------------------------------------------------------------- attachments
  function shrink(file) {
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => {
        const scale = Math.min(1, 1600 / Math.max(img.width, img.height));
        const c = document.createElement("canvas");
        c.width = Math.round(img.width * scale);
        c.height = Math.round(img.height * scale);
        c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
        URL.revokeObjectURL(url);
        const dataUrl = c.toDataURL("image/jpeg", 0.9);
        resolve({ preview: dataUrl, data: dataUrl.split(",")[1] });
      };
      img.onerror = () => reject(new Error("Not an image"));
      img.src = url;
    });
  }
  // Follow the end of the chat until the user scrolls up. Content that grows or is redrawn also
  // fires scroll events, so only a move up without the content shrinking counts.
  let lastTop = 0, lastHeight = 0;
  $("chat").addEventListener("scroll", () => {
    const log = $("chat");
    if (log.scrollHeight - log.scrollTop - log.clientHeight < 80) S.stick = true;
    else if (log.scrollTop < lastTop && log.scrollHeight >= lastHeight) S.stick = false;
    lastTop = log.scrollTop;
    lastHeight = log.scrollHeight;
  });
  new ResizeObserver(() => { if (S.stick) $("chat").scrollTop = $("chat").scrollHeight; }).observe($("chat"));
  $("attach").onclick = () => $("file").click();
  $("file").onchange = guard(async () => {
    const files = [...$("file").files];
    $("file").value = "";
    const failed = [];
    for (const f of files) {
      try { S.attachments.push(await shrink(f)); } catch (_) { failed.push(f.name || "a picture"); }
      renderFooter();
    }
    if (failed.length) notice("Cannot read " + failed.join(", "));
  });

  // ---------------------------------------------------------------- wiring
  function autosize() {
    const t = $("input");
    t.style.height = "auto";
    t.style.height = Math.min(t.scrollHeight, innerHeight * 0.4) + "px";
  }
  $("input").addEventListener("input", autosize);
  $("input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !matchMedia("(pointer: coarse)").matches) { e.preventDefault(); $("composer").requestSubmit(); }
  });
  $("composer").onsubmit = guard(async (e) => {
    e.preventDefault();
    if (S.generatingSince) { await rpc("cancel", { session: S.session.id }); return; }
    await submit();
  });
  $("back").onclick = () => {
    if (S.session || L.s) history.back();
    else if (S.showArchived) { S.showArchived = false; showList(); }
  };
  window.onpopstate = () => { if (L.s) closeSubject(); else if (S.session) showList(); };
  $("archived").onclick = () => { S.showArchived = !S.showArchived; showList(); };
  $("refresh").onclick = guard(async () => { if (L.s) await reloadSubject(); else if (S.session) await reload(S.session.id); else await loadSessions(); });
  $("new").onclick = guard(async () => {
    if (S.tab === "learn") return newSubject();
    const d = (await rpc("new_session", S.tab ? { engine: S.tab } : {})).session;
    history.pushState({ session: d.id }, "");
    await openSession(d.id, false);
  });
  // iOS keeps the page's height when the keyboard opens, which would hide the message box behind it.
  if (window.visualViewport) {
    visualViewport.addEventListener("resize", () => {
      if (visualViewport.scale > 1.01) return; // pinch zoom, not the keyboard
      document.body.style.height = visualViewport.height + "px";
      scrollTo(0, 0);
    });
  }
  setInterval(() => { if (S.generatingSince && S.session) renderChat(); }, 1000);
  setInterval(() => { if (!S.session && !L.s) loadSessions().catch(() => {}); }, 20000);
  addEventListener("beforeunload", (e) => { if (L.dirty) e.preventDefault(); });

  (async () => {
    if (!TOKEN) {
      setState("no access token: open the link you were given (…/#t=…)", "err");
      $("list").replaceChildren(el("div", "empty", "This page needs its private link."));
      return;
    }
    try {
      S.info = LEARN_ONLY ? { host: "lllm", engine: "learn", engines: [], learn: true } : await rpc("info");
      if (LEARN_ONLY) S.tab = "learn";
    } catch (e) {
      setState(e.message, "err");
      $("list").replaceChildren(el("div", "empty", e.message));
      return;
    }
    const engines = tabList();
    if (LEARN_ONLY) S.tab = "learn";
    else if (engines.length > 1 && !engines.includes(S.tab)) S.tab = engines.includes(S.info.engine) ? S.info.engine : engines[0];
    if (engines.length < 2 && !LEARN_ONLY) S.tab = null;
    showList();
    if (START) openSession(START).catch((e) => notice(e.message));
  })();
})();
