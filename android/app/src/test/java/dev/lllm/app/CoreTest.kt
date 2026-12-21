package dev.lllm.app

import dev.lllm.app.data.SshKeys
import dev.lllm.app.relay.ChatMessage
import dev.lllm.app.relay.SessionDetail
import dev.lllm.app.relay.SessionSummary
import dev.lllm.app.relay.toolLabel
import dev.lllm.app.ui.UiState
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CoreTest {

    @Test
    fun generatedKeyIsReadableOpenSsh() {
        val key = SshKeys.generateEd25519("test@lllm")
        assertTrue(key.privateKey.startsWith("-----BEGIN OPENSSH PRIVATE KEY-----"))
        // sshj must parse it back to the same public key we advertise.
        val parsed = SshKeys.publicKeyLine(key.privateKey, "")
        assertEquals(key.publicKey.substringBeforeLast(' '), parsed)
        assertTrue(parsed.startsWith("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5"))
    }

    @Test
    fun parsesSessionFromRelay() {
        // Shape produced by relay/lllm_relay.py (get_session).
        val data = JSONObject(
            """{"session": {"id": "20261025-1-abc", "title": "hi", "provider": "ollama", "model": "qwen",
               "system": null, "generating": false, "messages": [
                 {"role": "user", "content": "hi", "ts": 1.0},
                 {"role": "assistant", "content": "yo", "thinking": "hmm", "status": "cancelled",
                  "stats": {"eval_count": 7, "tokens_per_sec": 10.0, "wall_sec": 0.5}}]}}"""
        )
        val s = SessionDetail.from(data)
        assertEquals("qwen", s.model)
        assertEquals(2, s.messages.size)
        val reply = s.messages[1]
        assertEquals(ChatMessage("assistant", "yo", "hmm", "cancelled", null, false, 7, 10.0, 0.5), reply)
        assertNull(s.messages[0].status)
    }

    @Test
    fun parsesSessionList() {
        val data = JSONObject(
            """{"sessions": [{"id": "a", "title": null, "updated": 5.0, "provider": "ollama", "model": "m",
               "message_count": 2, "preview": "p", "generating": true}]}"""
        )
        val list = SessionSummary.listFrom(data)
        assertEquals("", list[0].title)
        assertTrue(list[0].generating)
        assertEquals(false, list[0].archived)
    }

    @Test
    fun parsesAgentSession() {
        // Shape produced by the relay for an agent turn waiting on approval.
        val data = JSONObject(
            """{"session": {"id": "s1", "title": "t", "provider": "p", "model": "m", "generating": true,
               "agent": true, "permission_mode": "ask", "cwd": "/home/rod",
               "pending_approval": {"call_id": "c2", "name": "bash", "arguments": {"command": "rm -rf build"}},
               "messages": [
                 {"role": "user", "content": "clean up"},
                 {"role": "assistant", "content": "", "tool_calls": [
                   {"id": "c1", "type": "function", "function": {"name": "list_dir", "arguments": "{}"}},
                   {"id": "c2", "type": "function", "function": {"name": "bash", "arguments": "{\"command\": \"rm -rf build\"}"}}]},
                 {"role": "tool", "tool_call_id": "c1", "name": "list_dir", "content": "build/", "ok": true, "approval": "auto"}]}}"""
        )
        val s = SessionDetail.from(data)
        assertTrue(s.agent)
        assertEquals("ask", s.permissionMode)
        assertEquals("Bash(rm -rf build)", s.pendingApproval?.label)
        assertEquals("s1", s.pendingApproval?.session)
        val calls = s.messages[1].toolCalls
        assertEquals(listOf("List(.)", "Bash(rm -rf build)"), calls.map { it.label })
        val result = s.messages[2]
        assertTrue(result.isTool)
        assertEquals("c1", result.toolCallId)
        assertEquals(true, result.ok)
        assertEquals("auto", result.approval)
    }

    @Test
    fun parsesVideoEstimateAndMessages() {
        val e = dev.lllm.app.relay.VideoEstimate.from(JSONObject(
            """{"model": "1-pro-fast", "resolution": "480p", "duration": 5, "rate_usd": 0.015, "cost_usd": 0.075,
               "spent_today_usd": 0.6, "daily_cap_usd": 1.0, "allowed": true, "resolutions": ["480p", "720p"]}"""))
        assertEquals(0.075, e.costUsd, 1e-9)
        assertEquals(listOf("480p", "720p"), e.resolutions)
        assertTrue(e.allowed)
        assertTrue(e.picturesOk) // older relays do not send it
        val several = dev.lllm.app.relay.VideoEstimate.from(JSONObject(
            """{"model": "1-pro-fast", "pictures_ok": false, "max_pictures": 1, "alternative":
               {"model": "2.0-mini", "resolution": "480p", "duration": 5, "cost_usd": 0.2, "allowed": true}}"""))
        assertEquals(false, several.picturesOk)
        assertEquals("2.0-mini", several.alternative?.model)
        assertNull(several.audio)
        val maker = dev.lllm.app.relay.SessionDetail.from(JSONObject(
            """{"session": {"id": "videomaker", "engine": "videomaker", "note": "ready", "version": "a:1"}}"""))
        assertEquals("ready", maker.note)
        assertEquals("a:1", maker.version)
        assertEquals(false, dev.lllm.app.relay.VideoEstimate.from(JSONObject("""{"audio": false}""")).audio)
        val m = ChatMessage.from(JSONObject("""{"role": "assistant", "content": "", "videos": ["vid-1.mp4"]}"""))
        assertEquals(listOf("vid-1.mp4"), m.videos)
    }

    @Test
    fun parsesImageMessages() {
        val m = ChatMessage.from(JSONObject("""{"role": "assistant", "content": "", "images": ["img-2.png"]}"""))
        assertEquals(listOf("img-2.png"), m.images)
        assertEquals(emptyList<String>(), ChatMessage.from(JSONObject("""{"role": "user", "content": "hi"}""")).images)
    }

    @Test
    fun engineTabFiltersSessions() {
        fun s(id: String, engine: String, archived: Boolean = false) =
            SessionSummary(id, id, 0.0, "p", "m", 0, "", false, archived, engine)
        val all = listOf(s("oc", "opencode"), s("pi", "pi"), s("old", "builtin"), s("img", "image"),
                         s("vid", "video"), s("gone", "opencode", archived = true))
        fun tab(engine: String) =
            UiState(sessions = all, engines = listOf("opencode", "pi", "image", "video"), engineTab = engine)
        assertEquals(listOf("oc"), tab("opencode").visibleSessions.map { it.id })
        assertEquals(1, tab("opencode").archivedCount)
        assertEquals(listOf("pi", "old"), tab("pi").visibleSessions.map { it.id })
        assertEquals(0, tab("pi").archivedCount)
        assertEquals(listOf("img"), tab("image").visibleSessions.map { it.id })
        assertEquals(listOf("vid"), tab("video").visibleSessions.map { it.id })
    }

    @Test
    fun parsesOpenCodeApprovalAndQuestion() {
        val data = JSONObject(
            """{"session": {"id": "ses_1", "title": "t", "provider": "opencode", "model": "opencode/m",
               "engine": "opencode", "agent": true, "generating": true, "messages": [],
               "pending_approval": {"call_id": "c1", "name": "shell", "arguments": {"command": "git push"},
                                    "save": ["git push *"]},
               "pending_form": {"id": "frm_1", "sessionID": "ses_child", "title": "Questions",
                 "metadata": {"kind": "question"}, "fields": [
                   {"key": "q0", "type": "string", "title": "Color", "custom": true,
                    "options": [{"value": "Red", "label": "Red", "description": "warm"}]},
                   {"key": "gone", "type": "string", "hidden": true}]}}}"""
        )
        val s = SessionDetail.from(data)
        assertEquals("Shell(git push)", s.pendingApproval?.label)
        assertEquals(listOf("git push *"), s.pendingApproval?.save)
        val form = s.pendingForm!!
        assertEquals("ses_child", form.session)
        assertTrue(form.isQuestion)
        assertEquals(listOf("q0"), form.fields.map { it.key })
        assertEquals("warm", form.fields[0].options[0].description)
        assertTrue(form.fields[0].custom)
    }

    @Test
    fun toolLabelsAreShortOneLiners() {
        assertEquals("Edit(src/a.py)", toolLabel("edit_file", """{"path": "src/a.py", "old_string": "x"}"""))
        assertEquals("Bash(echo one)", toolLabel("bash", """{"command": "echo one\necho two"}"""))
        assertEquals(78, toolLabel("bash", """{"command": "${"x".repeat(200)}"}""").length - "Bash()".length)
        assertEquals("mystery(…)", toolLabel("mystery", "not json"))
        // Pi's tool names
        assertEquals("Edit(a.kt)", toolLabel("edit", """{"path": "a.kt", "edits": [{"oldText": "x", "newText": "y"}]}"""))
        assertEquals("List(.)", toolLabel("ls", "{}"))
        assertEquals("Glob(*.kt)", toolLabel("glob", """{"pattern": "*.kt"}"""))
        assertEquals("Find(*.py)", toolLabel("find", """{"pattern": "*.py"}"""))
        assertEquals("mcp__web__fetch(https://x.y)", toolLabel("mcp__web__fetch", """{"url": "https://x.y"}"""))
    }

    @Test
    fun sessionListHidesArchivedAndPendingDeletes() {
        fun s(id: String, archived: Boolean = false) = SessionSummary(id, id, 0.0, "p", "m", 0, "", false, archived)
        val state = UiState(sessions = listOf(s("a"), s("b"), s("c", archived = true), s("d", archived = true)),
                            pendingDelete = setOf("b", "d"))
        assertEquals(listOf("a"), state.visibleSessions.map { it.id })
        assertEquals(1, state.archivedCount)
        assertEquals(listOf("c"), state.copy(showArchived = true).visibleSessions.map { it.id })
    }
}
