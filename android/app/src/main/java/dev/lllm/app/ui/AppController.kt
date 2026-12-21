package dev.lllm.app.ui

import android.app.Application
import android.graphics.Bitmap
import android.net.Uri
import android.util.Base64
import android.util.LruCache
import dev.lllm.app.data.ImageInput
import dev.lllm.app.data.Images
import dev.lllm.app.RelayService
import dev.lllm.app.data.Profile
import dev.lllm.app.data.ProfileStore
import dev.lllm.app.relay.ChatMessage
import dev.lllm.app.relay.FolderListing
import dev.lllm.app.relay.Hello
import dev.lllm.app.relay.PendingApproval
import dev.lllm.app.relay.PendingForm
import dev.lllm.app.relay.RelayClient
import dev.lllm.app.relay.RelayException
import dev.lllm.app.relay.SessionDetail
import dev.lllm.app.relay.SessionSummary
import dev.lllm.app.relay.ToolCall
import dev.lllm.app.relay.VideoEstimate
import java.io.File
import dev.lllm.app.relay.argumentsText
import dev.lllm.app.relay.str
import dev.lllm.app.relay.strings
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

enum class Screen { Setup, Sessions, Chat }

sealed interface Conn {
    data object Idle : Conn
    data object Connecting : Conn
    data class Up(val hello: Hello) : Conn
    /** [retrying]: a reconnect is scheduled. */
    data class Down(val reason: String, val retrying: Boolean = false) : Conn
}

data class UiState(
    val screen: Screen = Screen.Sessions,
    val profile: Profile? = null,
    val conn: Conn = Conn.Idle,
    val sessions: List<SessionSummary> = emptyList(),
    val session: SessionDetail? = null,
    val messages: List<ChatMessage> = emptyList(),
    /** Epoch millis when the reply in progress started, or null when idle. */
    val generatingSince: Long? = null,
    val models: List<String>? = null,
    val notice: String? = null,
    /** The session list shows archived sessions instead of active ones. */
    val showArchived: Boolean = false,
    /** Sessions swiped away whose delete can still be undone. */
    val pendingDelete: Set<String> = emptySet(),
    /** A tool call in the open session waiting for Allow/Deny. */
    val pendingApproval: PendingApproval? = null,
    /** A question from the agent waiting for an answer. */
    val pendingForm: PendingForm? = null,
    /** Bash output streaming in, by tool call id, until its result arrives. */
    val liveOutput: Map<String, String> = emptyMap(),
    /** The app is on screen (otherwise approvals also raise a notification). */
    val appVisible: Boolean = true,
    /** Engines the server offers for new sessions. */
    val engines: List<String> = emptyList(),
    /** The engine chosen at the top of the session list; null when there is no choice. */
    val engineTab: String? = null,
    /** Image and video sessions: pictures for the next message (to edit or combine; for a video the
     *  first frame, or with several, reference pictures). */
    val attachments: List<ImageInput> = emptyList(),
    /** Video sessions: cost of the next clip and today's budget. */
    val videoEstimate: VideoEstimate? = null,
    /** Video sessions: a prompt waiting for the user to accept its cost. */
    val videoPrompt: String? = null,
    /** A message that could not be sent, to put back in the prompt. */
    val returnedPrompt: String? = null,
    /** Video sessions: the provider's status of the clip being made (starting, processing). */
    val videoStatus: String? = null,
) {
    val connected get() = conn is Conn.Up
    val generating get() = generatingSince != null
    /** Each session belongs to the tab of its engine; ones whose engine has no tab (older built-in
     *  chats) go with the local agent's tab. */
    private fun inTab(s: SessionSummary): Boolean {
        if (engineTab == null) return true
        val home = if (s.engine in engines) s.engine else engines.firstOrNull { it !in setOf("opencode", "image", "video", SessionDetail.VIDEOMAKER) }
        return home == engineTab
    }
    val visibleSessions get() = sessions.filter { it.archived == showArchived && it.id !in pendingDelete && inTab(it) }
    val archivedCount get() = sessions.count { it.archived && it.id !in pendingDelete && inTab(it) }
}

/**
 * App state and the relay connection. It lives as long as the process (see [dev.lllm.app.LllmApp]),
 * not the screen, so the connection survives the app going to the background; [RelayService]
 * keeps the process alive meanwhile.
 */
class AppController(private val app: Application) {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val store = ProfileStore(app)
    private val uiPrefs = app.getSharedPreferences("ui", android.content.Context.MODE_PRIVATE)
    private val _state = MutableStateFlow(UiState())
    val state: StateFlow<UiState> = _state.asStateFlow()

    private var client: RelayClient? = null
    private var connectJob: Job? = null
    private var pollJob: Job? = null
    private var chatId: Long? = null
    private val deleteJobs = mutableMapOf<String, Job>()

    /** The user wants to be connected: keep the service up and reconnect after drops. */
    private var wantConnection = false
    private var reconnectJob: Job? = null
    private var reconnectAttempts = 0

    init {
        val profile = store.load()
        _state.update {
            it.copy(profile = profile, screen = if (profile?.isComplete == true) Screen.Sessions else Screen.Setup)
        }
        if (profile?.isComplete == true) connect()
    }

    private val s get() = _state.value

    private fun notice(msg: String) = _state.update { it.copy(notice = msg) }

    fun dismissNotice() = _state.update { it.copy(notice = null) }

    // ------------------------------------------------------------------ navigation

    fun goTo(screen: Screen) {
        if (screen != Screen.Chat) pollJob?.cancel()
        if (screen == Screen.Sessions) refreshSessions()
        _state.update { it.copy(screen = screen) }
    }

    fun back() {
        when (s.screen) {
            Screen.Chat -> goTo(Screen.Sessions)
            Screen.Setup -> if (s.profile?.isComplete == true) goTo(Screen.Sessions)
            Screen.Sessions -> if (s.showArchived) showArchived(false)
        }
    }

    fun onResume() {
        if (s.profile?.isComplete == true && (s.conn is Conn.Idle || s.conn is Conn.Down)) connect()
    }

    // ------------------------------------------------------------------ connection

    fun saveProfile(profile: Profile) {
        val hostChanged = profile.host != s.profile?.host || profile.port != s.profile?.port
        val p = if (hostChanged && profile.hostKeyFingerprint == s.profile?.hostKeyFingerprint) {
            profile.copy(hostKeyFingerprint = "") // new server: pin its key on next connect
        } else profile
        store.save(p)
        _state.update { it.copy(profile = p, screen = Screen.Sessions, sessions = emptyList(), session = null) }
        connect()
    }

    /** Connects now, from the UI. Resets the reconnect backoff. */
    fun connect() {
        reconnectAttempts = 0
        open()
    }

    private fun open() {
        val profile = s.profile?.takeIf { it.isComplete } ?: return
        wantConnection = true
        RelayService.start(app)
        reconnectJob?.cancel()
        connectJob?.cancel()
        client?.close()
        client = null
        _state.update { it.copy(conn = Conn.Connecting) }
        connectJob = scope.launch {
            val c = RelayClient(profile)
            val hello = try {
                withContext(Dispatchers.IO) { c.connect() }
            } catch (e: CancellationException) {
                c.close()
                throw e
            } catch (e: Exception) {
                // RelayExceptions are our own diagnoses (key rejected, host key changed, relay
                // missing): retrying will not fix them. Network errors usually go away.
                val retry = e !is RelayException
                _state.update { it.copy(conn = Conn.Down(describe(e), retrying = retry)) }
                if (retry) scheduleReconnect()
                return@launch
            }
            reconnectAttempts = 0
            c.newHostKey?.let { fp ->
                val pinned = profile.copy(hostKeyFingerprint = fp)
                store.save(pinned)
                _state.update { it.copy(profile = pinned) }
                notice("Trusted host key $fp")
            }
            client = c
            val saved = uiPrefs.getString("engineTab", null)
            val tab = when {
                hello.engines.size < 2 -> null
                saved in hello.engines -> saved
                hello.engine in hello.engines -> hello.engine
                else -> hello.engines.first()
            }
            _state.update { it.copy(conn = Conn.Up(hello), engines = hello.engines, engineTab = tab) }
            launch {
                val reason = c.closed.await()
                if (client === c) {
                    client = null
                    _state.update { it.copy(conn = Conn.Down(reason, retrying = wantConnection), generatingSince = null) }
                    if (wantConnection) scheduleReconnect()
                }
            }
            refreshSessions()
            s.session?.let { reloadSession(it.id) }
        }
    }

    private fun scheduleReconnect() {
        if (!wantConnection) return
        val delayMs = minOf(60_000L, 2_000L shl minOf(reconnectAttempts, 5))
        reconnectAttempts++
        reconnectJob?.cancel()
        reconnectJob = scope.launch {
            delay(delayMs)
            open()
        }
    }

    /** Closes the connection and stops the background service until the next [connect]. */
    fun disconnect() {
        wantConnection = false
        reconnectJob?.cancel()
        connectJob?.cancel()
        client?.close()
        client = null
        _state.update { it.copy(conn = Conn.Down("Disconnected"), generatingSince = null) }
        RelayService.stop(app)
    }

    private fun describe(e: Exception): String = when {
        e is java.net.UnknownHostException -> "Unknown host: ${e.message}"
        e is java.net.ConnectException -> "Cannot connect: ${e.message}"
        e is java.net.SocketTimeoutException -> "Connection timed out"
        else -> e.message ?: e.javaClass.simpleName
    }

    /** Runs [block] against the live connection, turning failures into a notice. */
    private fun withClient(block: suspend (RelayClient) -> Unit) = scope.launch {
        val c = client ?: return@launch notice("Not connected")
        try {
            block(c)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            notice(describe(e))
        }
    }

    // ------------------------------------------------------------------ sessions

    fun refreshSessions() = withClient { c ->
        val data = c.call("list_sessions")
        val list = SessionSummary.listFrom(data)
        _state.update { it.copy(sessions = list) }
        data.str("warning")?.let(::notice)
    }

    fun selectEngine(engine: String) {
        // Videomaker is one ongoing conversation, so its tab opens it directly.
        if (engine == SessionDetail.VIDEOMAKER) return openSession(engine)
        uiPrefs.edit().putString("engineTab", engine).apply()
        _state.update { it.copy(engineTab = engine) }
    }

    suspend fun listFolders(path: String?): FolderListing {
        val c = client ?: throw RelayException("Not connected")
        return FolderListing.from(c.call("list_dirs", mapOf("path" to path)))
    }

    fun setFolder(path: String) = updateSession(mapOf("cwd" to path)) { "Folder: ${it.cwd}" }

    fun setVisible(visible: Boolean) = _state.update { it.copy(appVisible = visible) }

    fun openSession(id: String) {
        _state.update {
            it.copy(screen = Screen.Chat, session = null, messages = emptyList(), generatingSince = null,
                    pendingApproval = null, pendingForm = null, liveOutput = emptyMap(), attachments = emptyList())
        }
        reloadSession(id)
    }

    fun newSession() = withClient { c ->
        val detail = SessionDetail.from(c.call("new_session", s.engineTab?.let { mapOf("engine" to it) } ?: emptyMap()))
        _state.update {
            it.copy(screen = Screen.Chat, session = detail, messages = emptyList(), generatingSince = null,
                    attachments = emptyList())
        }
        if (detail.engine == "video") refreshVideoEstimate()
    }

    // ------------------------------------------------------------------ images

    private val imageCache = object : LruCache<String, Bitmap>(32 * 1024 * 1024) {
        override fun sizeOf(key: String, value: Bitmap) = value.byteCount
    }

    fun cachedImage(session: String, name: String): Bitmap? = imageCache.get("$session/$name")

    private suspend fun imageBytes(session: String, name: String): Pair<ByteArray, String> {
        val c = client ?: throw RelayException("Not connected")
        val data = c.call("get_image", mapOf("session" to session, "image" to name), timeoutMs = 120_000)
        val bytes = withContext(Dispatchers.Default) { Base64.decode(data.getString("data"), Base64.DEFAULT) }
        return bytes to data.optString("mime", "image/png")
    }

    /** An image of a session, fetched from the relay once and then cached. */
    suspend fun image(session: String, name: String): Bitmap {
        cachedImage(session, name)?.let { return it }
        val (bytes, _) = imageBytes(session, name)
        val bitmap = withContext(Dispatchers.Default) { Images.decode(bytes) }
            ?: throw RelayException("Cannot show $name")
        imageCache.put("$session/$name", bitmap)
        return bitmap
    }

    fun saveImage(session: String, name: String) = withClient { _ ->
        val (bytes, mime) = imageBytes(session, name)
        val saved = withContext(Dispatchers.IO) {
            Images.saveToGallery(app.contentResolver, bytes, "lllm-$session-$name", mime)
        }
        notice(if (saved) "Saved to Pictures/lllm" else "Saving needs Android 10 or newer")
    }

    fun attachPhotos(uris: List<Uri>) = scope.launch {
        for (uri in uris) {
            try {
                val jpeg = withContext(Dispatchers.IO) { Images.shrinkForUpload(app.contentResolver, uri) }
                _state.update { it.copy(attachments = it.attachments + ImageInput(jpeg = jpeg)) }
            } catch (e: Exception) {
                if (e is CancellationException) throw e
                notice("Cannot use that image: ${e.message}")
            }
        }
    }

    /** Use an image already in the session in the next message. */
    fun attachImage(name: String) = _state.update {
        if (it.attachments.any { a -> a.ref == name }) it else it.copy(attachments = it.attachments + ImageInput(ref = name))
    }

    fun removeAttachment(index: Int) = _state.update {
        it.copy(attachments = it.attachments.filterIndexed { i, _ -> i != index })
    }

    // ------------------------------------------------------------------ video

    fun refreshVideoEstimate() = withClient { c ->
        val id = s.session?.takeIf { it.engine == "video" }?.id ?: return@withClient
        val estimate = VideoEstimate.from(c.call("estimate_video", mapOf("session" to id)))
        _state.update { it.copy(videoEstimate = estimate) }
    }

    /** Sends the last message again (the price is confirmed as usual), optionally with the sound off. */
    fun retryVideo(silent: Boolean) = withClient { c ->
        val id = s.session?.id ?: return@withClient
        val user = s.messages.lastOrNull { it.isUser } ?: return@withClient
        if (s.generating) return@withClient
        if (silent) c.call("update_session", mapOf("session" to id, "options" to mapOf("audio" to false)))
        _state.update { it.copy(attachments = user.images.map { name -> ImageInput(ref = name) }) }
        requestVideo(id, user.content)
    }

    fun setVideoOptions(resolution: String, duration: Int, audio: Boolean?) = withClient { c ->
        val id = s.session?.id ?: return@withClient
        val options = mapOf("resolution" to resolution, "duration" to duration) +
            (if (audio != null) mapOf("audio" to audio) else emptyMap())
        val detail = SessionDetail.from(c.call("update_session", mapOf("session" to id, "options" to options)))
        val estimate = VideoEstimate.from(c.call("estimate_video", mapOf("session" to id)))
        _state.update { it.copy(session = detail, videoEstimate = estimate) }
    }

    /** Every clip costs money: show its price first ([videoPrompt]), send only after [confirmVideo]. */
    private fun requestVideo(sessionId: String, text: String) = withClient { c ->
        val estimate = estimateWithPictures(c, sessionId)
        _state.update { it.copy(videoEstimate = estimate, videoPrompt = text) }
    }

    private suspend fun estimateWithPictures(c: RelayClient, sessionId: String) = VideoEstimate.from(
        c.call("estimate_video", mapOf("session" to sessionId, "pictures" to s.attachments.size))
    )

    /** More pictures than the model takes: switch to the model that takes them, or keep the first ones. */
    fun settlePictures(switchModel: Boolean) = withClient { c ->
        val id = s.session?.id ?: return@withClient
        val estimate = s.videoEstimate ?: return@withClient
        if (switchModel) {
            val other = estimate.alternative ?: return@withClient
            val options = mapOf("resolution" to other.resolution, "duration" to other.duration)
            val detail = SessionDetail.from(
                c.call("update_session", mapOf("session" to id, "model" to other.model, "options" to options))
            )
            _state.update { it.copy(session = detail) }
        } else {
            _state.update { it.copy(attachments = it.attachments.take(estimate.maxPictures)) }
        }
        val updated = estimateWithPictures(c, id)
        _state.update { it.copy(videoEstimate = updated) }
    }

    fun confirmVideo(): Boolean {
        val text = s.videoPrompt ?: return false
        val session = s.session ?: return false
        val images = s.attachments
        _state.update { it.copy(videoPrompt = null, attachments = emptyList()) }
        send(session.id, text, images)
        return true
    }

    fun dismissVideoPrompt() = _state.update { it.copy(videoPrompt = null) }

    /** Downloads a clip from the relay in chunks (once; then it is cached on the phone). */
    suspend fun videoFile(session: String, name: String, onProgress: (Float) -> Unit): File {
        val dir = File(app.cacheDir, "videos").apply { mkdirs() }
        val file = File(dir, "$session-$name")
        if (file.exists()) return file
        val c = client ?: throw RelayException("Not connected")
        val part = File(dir, "$session-$name.part")
        withContext(Dispatchers.IO) {
            part.outputStream().use { out ->
                var offset = 0L
                var size = -1L
                while (size < 0 || offset < size) {
                    val chunk = c.call("get_file", mapOf("session" to session, "name" to name, "offset" to offset),
                                       timeoutMs = 120_000)
                    size = chunk.getLong("size")
                    val bytes = Base64.decode(chunk.getString("data"), Base64.DEFAULT)
                    if (bytes.isEmpty()) break
                    out.write(bytes)
                    offset += bytes.size
                    onProgress(if (size > 0) offset.toFloat() / size else 1f)
                }
            }
        }
        if (!part.renameTo(file)) throw RelayException("Cannot store the video")
        return file
    }

    fun saveVideo(session: String, name: String) = withClient { _ ->
        val file = videoFile(session, name) {}
        val saved = withContext(Dispatchers.IO) {
            Images.saveVideoToGallery(app.contentResolver, file, "lllm-$session-$name")
        }
        notice(if (saved) "Saved to Movies/lllm" else "Saving needs Android 10 or newer")
    }

    fun showArchived(show: Boolean) = _state.update { it.copy(showArchived = show) }

    fun renameSession(id: String, title: String) = withClient { c ->
        val saved = SessionDetail.from(c.call("update_session", mapOf("session" to id, "title" to title))).title
        _state.update { st ->
            st.copy(
                sessions = st.sessions.map { if (it.id == id) it.copy(title = saved) else it },
                session = st.session?.let { if (it.id == id) it.copy(title = saved) else it },
            )
        }
    }

    fun setArchived(id: String, archived: Boolean) {
        _state.update { st -> st.copy(sessions = st.sessions.map { if (it.id == id) it.copy(archived = archived) else it }) }
        withClient { c ->
            try {
                c.call("update_session", mapOf("session" to id, "archived" to archived))
            } catch (e: Exception) {
                refreshSessions() // undo the optimistic change
                throw e
            }
        }
    }

    /** Hides the session now and deletes it on the server unless [undoDelete] comes first. */
    fun deleteSoon(id: String) {
        _state.update { it.copy(pendingDelete = it.pendingDelete + id) }
        deleteJobs[id] = scope.launch {
            try {
                delay(UNDO_MS)
                val c = client ?: throw RelayException("Not connected, so the session was kept")
                c.call("delete_session", mapOf("session" to id))
                _state.update { st -> st.copy(sessions = st.sessions.filterNot { it.id == id }) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                notice(describe(e))
            } finally {
                deleteJobs.remove(id)
                _state.update { it.copy(pendingDelete = it.pendingDelete - id) }
            }
        }
    }

    fun undoDelete(id: String) {
        deleteJobs.remove(id)?.cancel()
    }

    private fun reloadSession(id: String) = withClient { c ->
        val detail = SessionDetail.from(c.call("get_session", mapOf("session" to id)))
        if (chatId != null) return@withClient // a live stream owns the transcript
        _state.update {
            it.copy(
                session = detail,
                messages = detail.messages,
                generatingSince = if (detail.generating) (it.generatingSince ?: System.currentTimeMillis()) else null,
                pendingApproval = detail.pendingApproval,
                pendingForm = detail.pendingForm,
                liveOutput = emptyMap(),
            )
        }
        if (detail.engine == "video") refreshVideoEstimate()
        if (detail.generating || detail.engine == SessionDetail.VIDEOMAKER) pollWhileGenerating(id)
    }

    /** A reply started by an earlier connection is still being written on the server: watch it.
     *  Videomaker can go on by itself (its helper answers, a clip is ready), so it is always watched. */
    private fun pollWhileGenerating(id: String) {
        pollJob?.cancel()
        pollJob = withClient { c ->
            while (true) {
                delay(if (id == SessionDetail.VIDEOMAKER) 2500 else 1500)
                val known = s.session?.version?.let { mapOf("known" to it) } ?: emptyMap()
                val data = c.call("get_session", mapOf("session" to id) + known)
                if (s.session?.id != id || chatId != null) return@withClient
                if (data.getJSONObject("session").optBoolean("unchanged")) continue
                val detail = SessionDetail.from(data)
                _state.update {
                    it.copy(
                        session = detail,
                        messages = detail.messages,
                        generatingSince = if (detail.generating) it.generatingSince ?: System.currentTimeMillis() else null,
                        pendingApproval = detail.pendingApproval,
                        pendingForm = detail.pendingForm,
                    )
                }
                if (!detail.generating && id != SessionDetail.VIDEOMAKER) {
                    refreshSessions()
                    return@withClient
                }
            }
        }
    }

    fun loadModels() = withClient { c ->
        _state.update { it.copy(models = null) }
        val provider = s.session?.provider
        val data = c.call("list_models", if (provider != null) mapOf("provider" to provider) else emptyMap())
        _state.update { it.copy(models = data.getJSONArray("models").strings()) }
    }

    fun closeModels() = _state.update { it.copy(models = null) }

    fun setModel(model: String) = withClient { c ->
        val id = s.session?.id ?: return@withClient
        val detail = SessionDetail.from(c.call("update_session", mapOf("session" to id, "model" to model)))
        _state.update { it.copy(session = detail) }
        notice("Model set to $model")
        if (detail.engine == "video") refreshVideoEstimate()
    }

    // ------------------------------------------------------------------ chat

    /** Handles text from the prompt: a slash command, or a message to the model. */
    fun submit(text: String): Boolean {
        val t = text.trim()
        if (t.isEmpty()) return false
        if (t.startsWith("/")) return command(t)
        val session = s.session ?: return false
        if (s.generating || !s.connected) return false
        if (session.engine == "video") {
            requestVideo(session.id, t)
            return false // the prompt stays until the cost is accepted
        }
        val images = s.attachments
        _state.update { it.copy(attachments = emptyList()) }
        if (session.engine == SessionDetail.VIDEOMAKER) tellVideomaker(t, images) else send(session.id, t, images)
        return true
    }

    fun promptReturned() = _state.update { it.copy(returnedPrompt = null) }

    private fun encode(images: List<ImageInput>) = images.map { image ->
        image.ref?.let { mapOf("ref" to it) } ?: mapOf("data" to Base64.encodeToString(image.jpeg, Base64.NO_WRAP))
    }

    /** Types the message into the Videomaker session on the server; polling then shows what it does. */
    private fun tellVideomaker(text: String, images: List<ImageInput>) = withClient { c ->
        val id = SessionDetail.VIDEOMAKER
        pollJob?.cancel()
        val before = s.messages
        _state.update {
            it.copy(messages = it.messages + ChatMessage("user", text, images = images.mapNotNull { i -> i.ref }),
                    generatingSince = System.currentTimeMillis())
        }
        try {
            val data = c.call("send_message", mapOf("session" to id, "text" to text, "images" to encode(images)),
                              timeoutMs = 120_000)
            val detail = SessionDetail.from(data)
            if (s.session?.id != id) return@withClient
            _state.update {
                it.copy(session = detail, messages = detail.messages,
                        generatingSince = if (detail.generating) it.generatingSince else null)
            }
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            if (s.session?.id == id) {
                _state.update {
                    it.copy(messages = before, generatingSince = null, returnedPrompt = text,
                            attachments = it.attachments.ifEmpty { images })
                }
            }
            throw e
        } finally {
            if (s.session?.id == id && s.screen == Screen.Chat) pollWhileGenerating(id)
        }
    }

    private fun command(t: String): Boolean {
        val name = t.substringBefore(' ').lowercase()
        val arg = t.substringAfter(' ', "").trim()
        when (name) {
            "/new", "/clear" -> newSession()
            "/sessions", "/resume" -> goTo(Screen.Sessions)
            "/model" -> if (arg.isNotEmpty()) setModel(arg) else loadModels()
            "/settings" -> goTo(Screen.Setup)
            "/agent" -> {
                val on = when (arg.lowercase()) {
                    "on" -> true
                    "off" -> false
                    else -> !(s.session?.agent ?: false)
                }
                updateSession(mapOf("agent" to on)) { if (it.agent) "Agent mode on: ${it.permissionMode}" else "Chat only" }
            }
            "/mode" -> {
                val mode = arg.lowercase().ifEmpty { nextMode(s.session?.permissionMode) }
                if (mode !in MODES) {
                    notice("Modes: ${MODES.joinToString(", ")}")
                    return false
                }
                updateSession(mapOf("permission_mode" to mode)) { "Permission mode: ${it.permissionMode}" }
            }
            "/cd" -> {
                if (arg.isEmpty()) return false.also { notice("cwd: ${s.session?.cwd}") }
                updateSession(mapOf("cwd" to arg)) { "cwd: ${it.cwd}" }
            }
            "/help" -> notice(COMMANDS.joinToString("\n") { "${it.first}  ${it.second}" })
            else -> {
                notice("Unknown command $name. Try /help")
                return false
            }
        }
        return true
    }

    fun cycleMode() = updateSession(mapOf("permission_mode" to nextMode(s.session?.permissionMode))) {
        "Permission mode: ${it.permissionMode}"
    }

    private fun nextMode(mode: String?) = MODES[(MODES.indexOf(mode) + 1).mod(MODES.size)]

    /** Changes session settings on the relay; [message] turns the updated session into a notice. */
    private fun updateSession(fields: Map<String, Any?>, message: (SessionDetail) -> String?) = withClient { c ->
        val id = s.session?.id ?: return@withClient
        val detail = SessionDetail.from(c.call("update_session", mapOf("session" to id) + fields))
        _state.update { it.copy(session = detail) }
        message(detail)?.let(::notice)
    }

    private fun send(sessionId: String, text: String, images: List<ImageInput> = emptyList()) = withClient { c ->
        pollJob?.cancel()
        val stream = c.chat(sessionId, text, encode(images))
        chatId = stream.id
        val user = ChatMessage("user", text, images = images.mapNotNull { it.ref })
        _state.update {
            it.copy(
                messages = it.messages + user + ChatMessage("assistant", "", partial = true),
                generatingSince = System.currentTimeMillis(),
            )
        }
        try {
            for (ev in stream.events) {
                when (ev.optString("type")) {
                    "delta" -> updateReply { it.copy(content = it.content + ev.optString("text")) }
                    "thinking" -> updateReply { it.copy(thinking = it.thinking + ev.optString("text")) }
                    "tool_call" -> {
                        val call = ToolCall(ev.optString("call_id"), ev.optString("name"), ev.argumentsText("arguments"))
                        // OpenCode announces a call again when it starts waiting for approval.
                        if (s.messages.none { m -> m.toolCalls.any { it.id == call.id } }) {
                            updateReply { it.copy(toolCalls = it.toolCalls + call) }
                        }
                        if (ev.optBoolean("needs_approval")) {
                            val save = ev.optJSONArray("save")?.strings().orEmpty()
                            _state.update {
                                it.copy(pendingApproval = PendingApproval(sessionId, call.id, call.name, call.arguments, save))
                            }
                        }
                    }
                    "tool_output" -> _state.update { st ->
                        val id = ev.optString("call_id")
                        st.copy(liveOutput = st.liveOutput + (id to st.liveOutput[id].orEmpty() + ev.optString("text")))
                    }
                    "tool_result" -> _state.update { st ->
                        val id = ev.optString("call_id")
                        val result = ChatMessage(
                            "tool", ev.optString("output"),
                            toolCallId = id, ok = ev.optBoolean("ok"), approval = ev.str("approval"),
                        )
                        st.copy(
                            messages = st.messages + result,
                            liveOutput = st.liveOutput - id,
                            pendingApproval = st.pendingApproval?.takeIf { it.callId != id },
                        )
                    }
                    "approval_resolved" -> _state.update { st ->
                        st.copy(pendingApproval = st.pendingApproval?.takeIf { it.callId != ev.optString("call_id") })
                    }
                    "form" -> ev.optJSONObject("form")?.let { form ->
                        _state.update { it.copy(pendingForm = PendingForm.from(form)) }
                    }
                    "form_resolved" -> _state.update { st ->
                        st.copy(pendingForm = st.pendingForm?.takeIf { it.id != ev.optString("form_id") })
                    }
                    "progress" -> _state.update { it.copy(videoStatus = ev.optString("status")) }
                    "turn" -> _state.update { it.copy(messages = it.messages + ChatMessage("assistant", "", partial = true)) }
                    "end" -> {
                        val final = ev.optJSONObject("message")?.let(ChatMessage::from)
                        updateReply { final ?: it.copy(partial = false, status = ev.optString("status")) }
                    }
                    "error" -> {
                        // Rejected before starting (e.g. busy): nothing was saved, so undo.
                        _state.update { it.copy(messages = it.messages.dropLast(2)) }
                        notice(ev.optString("error"))
                    }
                }
            }
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            // The connection dropped; the relay keeps generating and we resync on reconnect.
            updateReply { it.copy(status = "disconnected") }
            throw e
        } finally {
            chatId = null
            _state.update {
                it.copy(generatingSince = null, pendingApproval = null, pendingForm = null, liveOutput = emptyMap(),
                        videoStatus = null)
            }
        }
        refreshSessions()
        // The server's copy is canonical (full tool outputs, final statuses, title).
        val detail = SessionDetail.from(c.call("get_session", mapOf("session" to sessionId)))
        if (s.session?.id == sessionId && chatId == null) {
            _state.update { it.copy(session = detail, messages = detail.messages) }
        }
        if (detail.engine == "video") refreshVideoEstimate()
    }

    /** Applies [f] to the reply being written: the last assistant message. */
    private fun updateReply(f: (ChatMessage) -> ChatMessage) = _state.update {
        val i = it.messages.indexOfLast { m -> m.role == "assistant" }
        if (i < 0) it else it.copy(messages = it.messages.toMutableList().also { list -> list[i] = f(list[i]) })
    }

    /** Stops the reply in the open session, whichever connection started it. */
    fun stop() {
        val id = s.session?.id ?: return
        withClient { it.call("cancel", mapOf("session" to id)) }
    }

    /** Sends the answers to the agent's question ([answer] maps field keys to values). */
    fun replyForm(form: PendingForm, answer: Map<String, Any?>) = answerForm(form) { c ->
        c.call("form_reply", mapOf("session" to form.session, "form_id" to form.id, "answer" to answer))
    }

    /** Dismisses the agent's question without answering. */
    fun cancelForm(form: PendingForm) = answerForm(form) { c ->
        c.call("form_cancel", mapOf("session" to form.session, "form_id" to form.id))
    }

    private fun answerForm(form: PendingForm, send: suspend (RelayClient) -> Unit) {
        _state.update { it.copy(pendingForm = it.pendingForm?.takeIf { p -> p.id != form.id }) }
        withClient { c ->
            try {
                send(c)
            } catch (e: Exception) {
                if (e is CancellationException) throw e
                _state.update { it.copy(pendingForm = form) } // still waiting: show it again
                throw e
            }
        }
    }

    /** decision: allow, allow_session or deny. [note] is passed to the model with a denial. */
    fun approve(decision: String, note: String? = null) {
        val pending = s.pendingApproval ?: return
        approve(pending, decision, note)
    }

    fun approve(pending: PendingApproval, decision: String, note: String? = null) {
        _state.update { it.copy(pendingApproval = it.pendingApproval?.takeIf { p -> p.callId != pending.callId }) }
        withClient { c ->
            try {
                c.call("approve", mapOf("session" to pending.session, "call_id" to pending.callId,
                                        "decision" to decision, "note" to note))
            } catch (e: Exception) {
                if (e is CancellationException) throw e
                _state.update { it.copy(pendingApproval = pending) } // still pending: show it again
                throw e
            }
        }
    }

    companion object {
        /** How long a swiped-away session can be restored; a bit longer than the snackbar. */
        const val UNDO_MS = 5_000L

        val MODES = listOf("ask", "auto-read", "auto")

        val COMMANDS = listOf(
            "/new" to "start a new session",
            "/model" to "pick a model (or /model NAME)",
            "/sessions" to "browse and resume sessions",
            "/settings" to "connection and key",
            "/agent" to "tools on/off (or /agent on|off)",
            "/mode" to "approvals: ask · auto-read · auto",
            "/cd" to "change working directory",
            "/help" to "list commands",
        )
    }
}
