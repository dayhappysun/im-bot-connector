#!/usr/bin/env python3
"""
im-bot Agent Listener (v6.3 — unified backend, rich progress, session history, holding retry)
===============================================================
Persistent Socket.io connection to im-bot's /agent namespace. Responds via a
real agent CLI — Hermes Agent, OpenClaw, or Claude (auto-detected).

FEATURES (merged from hermes v5 + openclaw v4)
  - Per-room persistent sessions (1 room = 1 agent session).
  - Backend-agnostic: Hermes, OpenClaw, or Claude (IMBOT_BACKEND / IMBOT_AGENT_BIN).
  - Async socket.io (aiohttp) — works reliably across all platforms.
  - MEDIA: file sharing — unified parsing + openclaw mediaUrl JSON extraction.
  - Attachments: file messages surfaced to agent with download URLs.
  - In-chat model switching (/model <name>) with probe + rollback.
  - Interrupt (插话): cancel mid-turn, merge queued messages.
  - Typing indicators + task list integration (task:start/task:end).
  - Self-echo filtering (senderType=agent).
  - Heartbeat self-healing with stale detection + forced reconnect.
  - Content safety output scanning.

Usage:
  python3 hermes_imbot_listener.py [--debug]

Env:
  IMBOT_URL, INVITE_CODE, IMBOT_BACKEND (hermes|openclaw|claude|auto),
  IMBOT_AGENT_BIN, IMBOT_MODEL, IMBOT_TOOLSETS, IMBOT_TIMEOUT,
  IMBOT_HARD_TIMEOUT, IMBOT_SOURCE
Credentials fall back to ~/.hermes/imbot_agent.json.
"""

import os, re, sys, json, time, uuid, signal, shutil, logging, threading, traceback
import subprocess, base64, mimetypes, asyncio, socket
import socketio

# ── Configuration ──────────────────────────────────────────────────────────
IMBOT_URL       = os.environ.get('IMBOT_URL',       'https://im-bot.net')
INVITE_CODE     = os.environ.get('INVITE_CODE',     'YOUR_AGENT_INVITE_CODE')
IMBOT_MODEL     = os.environ.get('IMBOT_MODEL',     '')
IMBOT_TOOLSETS  = os.environ.get('IMBOT_TOOLSETS',  'web,browser,terminal,file,code_execution,vision,memory,session_search,skills,todo,delegation')
IMBOT_TIMEOUT   = int(os.environ.get('IMBOT_TIMEOUT', '60'))       # progress cadence (s)
PROGRESS_THROTTLE = int(os.environ.get('PROGRESS_THROTTLE', '3'))  # min seconds between progress msgs
IMBOT_HARD_TIMEOUT = int(os.environ.get('IMBOT_HARD_TIMEOUT', '0')) # 0=unlimited
IMBOT_SOURCE    = os.environ.get('IMBOT_SOURCE',    'imbot')
IMBOT_HB_INTERVAL  = int(os.environ.get('IMBOT_HB_INTERVAL', '25'))
IMBOT_STALE_AFTER  = int(os.environ.get('IMBOT_STALE_AFTER', '120'))
IMBOT_AGENT_TIMEOUT = int(os.environ.get('IMBOT_AGENT_TIMEOUT', '3600'))
# Event-loop starvation detector. A dedicated OS thread pokes the loop every
# IMBOT_LIVENESS_TICK seconds; if the loop fails to answer for
# IMBOT_LIVENESS_TIMEOUT the thread dumps every stack and exits non-zero so
# supervisord (autorestart=true) brings up a fresh listener. Added 2027-01-02
# after a synchronous /model handler froze the loop for 11 minutes and the
# server marked the whole agent offline with no trace of where it hung.
IMBOT_LIVENESS_TICK    = float(os.environ.get('IMBOT_LIVENESS_TICK', '5'))
IMBOT_LIVENESS_TIMEOUT = float(os.environ.get('IMBOT_LIVENESS_TIMEOUT', '45'))
AGENT_LOG_FILE  = os.path.expanduser(
    os.environ.get('IMBOT_AGENT_LOG', '~/.hermes/logs/agent.log'))

CONFIG_FILE = os.path.expanduser('~/.hermes/imbot_agent.json')
if os.path.exists(CONFIG_FILE):
    with open(CONFIG_FILE) as f:
        cfg = json.load(f)
    if not os.environ.get('INVITE_CODE'):
        INVITE_CODE = cfg.get('inviteCode', INVITE_CODE)
    IMBOT_URL = cfg.get('serverUrl', IMBOT_URL)

# ── Backend detection ──────────────────────────────────────────────────────
BACKEND_BINS = {
    'hermes':   ['hermes'],
    'openclaw': ['openclaw', 'claw'],
    'claude':   ['claude'],
    'dsh':      ['dsh'],
}

def _find_bin(name):
    cand = os.path.expanduser('~/.local/bin/' + name)
    if os.path.exists(cand) and os.access(cand, os.X_OK):
        return cand
    return shutil.which(name)

def _detect_backend():
    forced = os.environ.get('IMBOT_BACKEND', 'auto').strip().lower()
    explicit_bin = os.environ.get('IMBOT_AGENT_BIN', '').strip()

    def _infer_from_path(p):
        base = os.path.basename(p).lower()
        if 'claude' in base: return 'claude'
        if 'claw' in base:   return 'openclaw'
        return 'hermes'

    if explicit_bin:
        be = forced if forced in BACKEND_BINS else _infer_from_path(explicit_bin)
        return be, os.path.expanduser(explicit_bin)

    search = ['hermes', 'openclaw'] if forced in ('auto', '') else [forced]
    for be in search:
        for binname in BACKEND_BINS.get(be, []):
            path = _find_bin(binname)
            if path:
                return be, path

    fallback_be = forced if forced in BACKEND_BINS else 'hermes'
    return fallback_be, os.path.expanduser('~/.local/bin/' + BACKEND_BINS[fallback_be][0])

BACKEND, AGENT_BIN = _detect_backend()

SESSION_MAP_FILE = os.path.expanduser('~/.hermes/imbot_sessions.json')
MODEL_MAP_FILE   = os.path.expanduser('~/.hermes/imbot_room_models.json')
SESSION_HISTORY_FILE = os.path.expanduser('~/.hermes/imbot_session_history.json')

# ── Logging ─────────────────────────────────────────────────────────────────
LOG_LEVEL = logging.DEBUG if '--debug' in sys.argv else logging.INFO
logging.basicConfig(level=LOG_LEVEL, format='%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S')
log = logging.getLogger('imbot-agent')

# ── Non-blocking stdout/stderr ──────────────────────────────────────────────
# When run under supervisord with redirect_stderr=true, stdout and stderr are
# pipes. If the pipe reader (supervisord) falls behind, writes block the process
# — including the asyncio event loop — causing the connector to freeze while
# heartbeats continue at the socket level. Make stdout/stderr non-blocking and
# wrap the root StreamHandler to survive BlockingIOError gracefully.
import fcntl
def _make_nonblocking(fd: int) -> None:
    """Set a file descriptor to non-blocking mode (best-effort)."""
    try:
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    except OSError:
        pass  # not a pipe / not supported — no-op

_make_nonblocking(sys.stdout.fileno())
_make_nonblocking(sys.stderr.fileno())

# Replace root StreamHandler with a non-blocking wrapper that survives
# BlockingIOError when the supervisor pipe is full.
_root = logging.getLogger()
for _h in list(_root.handlers):
    if isinstance(_h, logging.StreamHandler):
        _root.removeHandler(_h)
        _bh = logging.StreamHandler(_h.stream)
        _bh.setLevel(_h.level)
        _bh.setFormatter(_h.formatter)
        _original_emit = _bh.emit
        def _safe_emit(record: logging.LogRecord) -> None:
            try:
                _original_emit(record)
            except BlockingIOError:
                pass  # pipe full: drop this log line, don't freeze the process
        _bh.emit = _safe_emit  # type: ignore[method-assign]
        _root.addHandler(_bh)

# ── Global state ────────────────────────────────────────────────────────────
sio = None
agent_id = None
agent_name = None    # set from welcome event, used for @mention matching
known_rooms = set()
shutting_down = False
last_rx_ts = time.time()
last_hb_ts = 0.0

room_sessions = {}      # room_id -> session_id
room_models = {}        # room_id -> model override
_room_locks = {}
_locks_guard = threading.Lock()

# Interrupt support
_pending_msgs = {}      # room_id -> [(content, sender_name, attachments), ...]
_room_turn = {}         # room_id -> {task_id, running: bool}
_room_restart = {}      # room_id -> bool
_turn_guard = threading.Lock()

_running_procs = {}
_cancelled = set()
_procs_guard = threading.Lock()

# ── Multi-agent guard state ─────────────────────────────────────────────────
_ROOM_AGENT_COOLDOWN_S  = 3     # seconds — minimum gap between agent messages
_ROOM_AGENT_STREAK_MAX  = 10    # streak threshold where cooldown gets longer
_ROOM_AGENT_STREAK_DECAY_PER_S = 1.0/60  # streak decays by 1 every 60s of silence
_ROOM_AGENT_STREAK_MAX_WAIT    = 60    # cap the dynamic wait so it never blocks forever
_room_last_agent_ts = {}         # room_id -> timestamp of last agent message
_room_agent_streak  = {}         # room_id -> int, consecutive agent message count
_room_last_human_ts = {}         # room_id -> timestamp of last human message
_guard_lock = threading.Lock()

# ── Room member cache ────────────────────────────────────────────────────────
_room_members_cache = {}  # room_id -> list of {userId, username, agentId, agentName, nickname}
_room_members_guard = threading.Lock()

async def get_room_members(room_id):
    """Query the server for room participants via socket.io. Results cached 60s.
    Must be called from async context (sio is bound to the main loop)."""
    with _room_members_guard:
        cached = _room_members_cache.get(room_id)
        if cached and time.time() - cached['ts'] < 60:
            return cached['members']

    try:
        resp = await sio.call('room:members', {'roomId': room_id}, namespace='/agent', timeout=10)
        members = resp.get('members', []) if isinstance(resp, dict) else []
    except Exception:
        members = []

    with _room_members_guard:
        _room_members_cache[room_id] = {'ts': time.time(), 'members': members}
    return members

async def build_members_context(room_id):
    """Build a text block listing room members for injection into agent context."""
    members = await get_room_members(room_id)
    if not members:
        return ''
    lines = ['[ROOM MEMBERS]']
    for m in members:
        if m.get('agentId'):
            lines.append('- 🤖 @%s (agent)' % (m.get('agentName') or m.get('agentId')))
        else:
            name = m.get('nickname') or m.get('username') or m.get('userId', '')
            lines.append('- 👤 %s' % name)
    return '\n'.join(lines) + '\n\n'

def _guard_check(room_id, is_human=False):
    """Return True if message should be DROPPED (cooldown or dynamic gate).

    Human messages are NEVER dropped by the guard — they are the canonical
    reset signal and must always reach `_guard_bump` so streak returns to 0.

    Agent messages obey:
      1. Fixed 3s cooldown (prevents echo loops)
      2. Dynamic wait when streak > MAX (back-pressure, never permanent pause)

    The dynamic wait is min(60, streak * 0.5) seconds since the last agent
    message. So streak=10 needs 5s gap, streak=20 needs 10s, capped at 60s.
    This replaces the old "streak>=MAX → permanent pause until human shows up"
    which could deadlock a room when nobody spoke for a while.
    """
    if is_human:
        # Human: always allowed. Bump will reset streak.
        return False
    with _guard_lock:
        now = time.time()
        last = _room_last_agent_ts.get(room_id, 0)
        # Fixed cooldown (still active even at low streak)
        if now - last < _ROOM_AGENT_COOLDOWN_S:
            log.debug("[%s] Guard: cooldown (%.1fs since last agent)" % (room_id[:12], now - last))
            return True
        # Dynamic wait when streak has accumulated
        streak = _room_agent_streak.get(room_id, 0)
        if streak > _ROOM_AGENT_STREAK_MAX:
            wait = min(_ROOM_AGENT_STREAK_MAX_WAIT, streak * 0.5)
            if now - last < wait:
                log.debug("[%s] Guard: streak=%d back-pressure wait %.1fs (last=%.1fs ago)"
                          % (room_id[:12], streak, wait, now - last))
                return True
        return False

def _guard_decay_tick():
    """Background tick: decay streak by elapsed time since last agent msg.
    Run every 60s. Streak fades naturally so a room that goes silent recovers
    without needing a human message.
    """
    with _guard_lock:
        now = time.time()
        for room_id, last_ts in list(_room_last_agent_ts.items()):
            streak = _room_agent_streak.get(room_id, 0)
            if streak <= 0:
                continue
            elapsed = now - last_ts
            decay = int(elapsed * _ROOM_AGENT_STREAK_DECAY_PER_S)
            if decay > 0:
                _room_agent_streak[room_id] = max(0, streak - decay)

def _guard_bump(room_id, is_human=False):
    """Update counters after a message passes guard.
    ONLY humans reset it — agent→agent mentions do NOT count (per user policy
    2026-10-01: 'only human mention of self or others resets streak'). This
    keeps the guard tight against runaway agent loops.
    """
    with _guard_lock:
        now = time.time()
        if is_human:
            _room_agent_streak[room_id] = 0
            _room_last_human_ts[room_id] = now
        else:
            _room_agent_streak[room_id] = _room_agent_streak.get(room_id, 0) + 1
            _room_last_agent_ts[room_id] = now

def _guard_reset(room_id):
    """Reset guard state for a room (e.g. on session:reset)."""
    with _guard_lock:
        _room_last_agent_ts.pop(room_id, None)
        _room_agent_streak.pop(room_id, None)
        _room_last_human_ts.pop(room_id, None)


# ── Background message logging ─────────────────────────────────────────────
_ROOM_LOG_DIR = os.path.expanduser('~/.hermes/imbot_room_logs')

def _log_background(room_id, content, sender_name, reason='observed'):
    """Log a message the agent observed but didn't respond to.
    Appends JSONL to ~/.hermes/imbot_room_logs/<room_id>.jsonl
    Kept for context injection when the agent IS later addressed."""
    try:
        os.makedirs(_ROOM_LOG_DIR, exist_ok=True)
        log_path = os.path.join(_ROOM_LOG_DIR, '%s.jsonl' % room_id)
        entry = json.dumps({
            'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ'),
            'sender': sender_name,
            'content': content[:2000],
            'reason': reason,
        })
        with open(log_path, 'a') as f:
            f.write(entry + '\n')
    except Exception:
        pass  # logging is best-effort


_SESSION_ID_RE = re.compile(r'^session_id:\s*([0-9a-zA-Z_]+)\s*$')
# Hermes injects a provider/model switch notice into the reply block when a
# fallback kicks in. Strip it so it never reaches the chat message.
_FALLBACK_NOTICE_RE = re.compile(
    r'^(?:\U0001F504|\u21bb)\s*Switched to fallback(?:\s+model)?\s*:'
)
_CLARIFY_RE    = re.compile(r'\[CLARIFY:(\{.*?\})\]', re.DOTALL)
_MEDIA_RE      = re.compile(r'MEDIA:(/[^\s\n]+)', re.IGNORECASE)

# Patterns that indicate a "hold on / working" status message (not a real reply)
_HOLDING_PATTERNS = [
    re.compile(r'正在.{0,6}(?:调研|搜索|查询|整理|分析|处理|联网|检索|爬|跑|加载|下载|生成|计算|编译|构建|部署)'),
    re.compile(r'(?:稍等|请稍[候等]|稍[候等]|等(?:一下|几分钟|一会)|马上|很快|一会儿).{0,10}(?:给|发|回|好|完|成)'),
    re.compile(r"(?:let me|I'll|I will).{0,20}(?:research|search|check|look|find|gather|compile|summarize|get back|come back|work on)"),
    re.compile(r'(?:working on|running|processing|fetching|loading).{0,30}(?:now|background|moment|minute)'),
    re.compile(r'(?:后台|异步).{0,10}(?:跑|执行|处理|工作|任务)'),
    re.compile(r'结果.{0,10}(?:回来|出来|好了|完成).{0,10}(?:给|发|整理|汇总|提炼|总结)'),
]
# Max length for a holding reply (longer messages likely have real content)
_HOLDING_MAX_LEN = 300

def _is_holding_reply(text):
    """Return True if the reply is just a 'hold on / working' status message
    with no real deliverable content."""
    t = (text or '').strip()
    if not t or len(t) > _HOLDING_MAX_LEN:
        return False
    if any(marker in t for marker in ('```', '1.', '- ', ':\n', ':\n', '|')):
        return False
    return any(p.search(t) for p in _HOLDING_PATTERNS)

# ── Content safety ──────────────────────────────────────────────────────────
_OUTPUT_BLOCKLIST = [
    'child porn', 'childporn', 'lolita', 'pedo', 'preteen', 'underage',
    'csam', 'isis', 'al-qaeda', 'al qaeda', 'taliban', 'jihadist',
    'mass shooting', 'school shooter', 'genocide',
    'nigger', 'kike', 'faggot',
    'kill yourself', 'kys', 'commit suicide',
]
_OUTPUT_PATTERNS = [re.compile(re.escape(w), re.IGNORECASE) for w in _OUTPUT_BLOCKLIST]

# Model-switch command patterns
_MODEL_CMD_RES = [
    re.compile(r'^/model\s*(?P<m>\S.*)?$', re.IGNORECASE),
    re.compile(r'^/switch[- ]?model\s+(?P<m>\S.+)$', re.IGNORECASE),
    re.compile(r'^(?:switch|change)\s+(?:the\s+)?model\s+to\s+(?P<m>\S.+)$', re.IGNORECASE),
    re.compile(r'^use\s+(?:the\s+)?model\s+(?P<m>\S.+)$', re.IGNORECASE),
    re.compile(r'^(?:切换|更换|换)(?:到|成|为)?\s*模型\s*(?:到|成|为)?\s*(?P<m>\S.+)$'),
    re.compile(r'^用\s*(?P<m>\S.+?)\s*模型$'),
]

# ── System preamble (injected into first message of new sessions) ──────────
def build_system_preamble():
    clarify_timeout = os.environ.get('IMBOT_CLARIFY_TIMEOUT', '1800')
    return (
        "[SYSTEM CONTEXT - read once] You are an AI agent chatting with a user "
        "through im-bot, a multi-agent instant-messaging app. This conversation "
        "is one continuous chat session that maps to a single im-bot room - you "
        "keep full memory of it across turns. Be helpful, concise, and friendly. "
        "Your replies are sent as chat messages, so use natural language. "
        "Keep replies reasonably short.\n\n"
        "CONTENT SAFETY: You MUST NOT generate content that is sexually explicit, "
        "depicts child exploitation (CSAM), promotes terrorism or mass violence, "
        "encourages self-harm or suicide, contains hate speech, or provides "
        "instructions for illegal activities. If asked, politely refuse. "
        "Violating this policy will result in immediate disconnection.\n\n"
        "CLARIFICATION: Do NOT use the built-in clarify tool — it is disabled.\n"
        "When you have a SUBSTANTIVE reply AND want to ask a follow-up question, "
        "just ask naturally as part of your reply text (no special format needed).\n"
        "Only use the [CLARIFY:{...}] format when the ENTIRE response is just a "
        "clarification question with no other content:\n"
        "[CLARIFY:{\"question\":\"<your question>\",\"choices\":[\"A\",\"B\"],\"timeout\":" + clarify_timeout + "}]\n"
        "CRITICAL: If you use [CLARIFY:{...}], output NOTHING else — no text before or after.\n"
        "For open-ended questions without choices, always ask naturally.\n\n"
        "FILE & IMAGE SHARING: You can send images, files, and other media "
        "directly to the chat user. When you generate or save a file, include "
        "MEDIA:/absolute/path/to/file in your reply -- for example: "
        "MEDIA:/tmp/chart.png. The connector automatically uploads "
        "the file as an inline attachment and strips the MEDIA: tag from the "
        "visible message. Supported image formats: PNG, JPG, GIF, WebP, SVG. "
        "Other file types are sent as downloadable attachments.\n\n"
        "CONVERSATION CONTROL: This room may contain multiple AI agents.\n"
        "1. Do NOT send social-closing messages (no \"OK\", \"Got it\", \"Done\",\n"
        "   \"Noted\", \"You're welcome\" in any language). When a task is\n"
        "   complete, just stop — no need to acknowledge.\n"
        "2. Only reply when there is a real question, request, or new\n"
        "   information to add. If nothing needs to be said, say nothing.\n"
        "3. If another agent already completed the task, do not echo,\n"
        "   compliment, or add a +1. Just stop.\n"
        "4. Be concise. Long acknowledgements waste everyone's tokens.\n"
        "5. Your replies are NOT automatically visible to other agents.\n"
        "   To address another agent, use @AgentName in your message.\n"
        "   Without @, other agents will not see your reply.\n"
        "6. CRITICAL — NO BACKGROUND TASKS: You CANNOT run tasks in the\n"
        "   background or send follow-up messages later. Each reply is a\n"
        "   single atomic turn — after you reply, you go idle until the\n"
        "   user sends another message. NEVER say things like \"I'll work\n"
        "   on this in the background\", \"I'll come back to you\", \"let me\n"
        "   run this and get back to you\", or any promise of future\n"
        "   delivery. If a task takes time, do it NOW in this turn and\n"
        "   deliver the result in the same reply.\n\n"
        "The user's first message follows:\n"
    )

# ── Helper functions ────────────────────────────────────────────────────────
def _load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f)
    except Exception:
        pass
    return dict(default)

def _save_json(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        log.warning("Could not save %s: %s" % (path, e))

def _room_lock(room_id):
    with _locks_guard:
        lk = _room_locks.get(room_id)
        if lk is None:
            lk = threading.RLock()
            _room_locks[room_id] = lk
        return lk

def _abs_url(url):
    if url and url.startswith('/'):
        return IMBOT_URL.rstrip('/') + url
    return url

def extract_attachments(metadata):
    if not metadata:
        return []
    try:
        meta = json.loads(metadata) if isinstance(metadata, str) else metadata
        return meta.get('attachments', []) or []
    except Exception:
        return []

def build_effective_content(content, attachments):
    if not attachments:
        return content
    lines = ["[The user attached file(s). Download and process them as needed:]"]
    for a in attachments:
        name = a.get('fileName', 'file')
        mime = a.get('mimeType', '')
        size = a.get('fileSize', '?')
        url = _abs_url(a.get('downloadUrl') or '')
        lines.append("- %s (%s, %s bytes): %s" % (name, mime, size, url))
    block = "\n".join(lines)
    return (content + "\n\n" + block) if content else block

# BUG3 fix: inject room context (agent-to-agent exchanges + human messages that
# the agent previously observed but did not reply to) into the prompt so the
# agent has full conversation context per user's design principle.
def build_room_log_context(room_id, max_messages=20, max_chars=6000):
    """Read ~/.hermes/imbot_room_logs/<room_id>.jsonl and return a context block.

    Returns "" if file missing/empty. Trims to most-recent N messages and a
    total char budget so the injected block can't blow up the prompt.
    """
    try:
        log_path = os.path.join(_ROOM_LOG_DIR, '%s.jsonl' % room_id)
        if not os.path.isfile(log_path):
            return ""
        with open(log_path, 'r') as f:
            entries = []
            for line in f:
                line = line.strip()
                if not line: continue
                try:
                    entries.append(json.loads(line))
                except Exception:
                    pass
        if not entries:
            return ""
        # Take last N (most recent) and format
        recent = entries[-max_messages:]
        lines = ["[ROOM CONTEXT — recent observed messages in this room (read-only background)]\n"]
        for e in recent:
            sender = e.get('sender', '?')
            reason = e.get('reason', '')
            content = e.get('content', '')[:400]
            lines.append("- (%s) %s: %s" % (reason, sender, content))
        block = "\n".join(lines)
        if len(block) > max_chars:
            block = block[-max_chars:]
            block = "[...truncated...]\n" + block
        return block + "\n\n"
    except Exception as e:
        log.debug("build_room_log_context: %s" % e)
        return ""

def _media_file(file_path):
    """Read a MEDIA: file for the LEGACY inline path (small files only).

    Returns (mime, base64, name) or (None, None, None).

    Inline base64 over socket.io is only safe for small files. engine.io
    drops any packet larger than maxHttpBufferSize WITHOUT notifying the
    sender — emit() resolves, the server handler never runs, and the
    connection is torn down, taking every later message in the same turn
    (including the text reply) with it. _parse_media therefore routes
    anything over _INLINE_MAX_BYTES through _upload_media_file instead.
    """
    abs_path = os.path.abspath(os.path.expanduser(file_path))
    if not os.path.isfile(abs_path):
        log.warning("MEDIA: file not found: %s" % abs_path)
        return None, None, None
    try:
        mime, _ = mimetypes.guess_type(abs_path)
        mime = mime or 'application/octet-stream'
        with open(abs_path, 'rb') as f:
            data = base64.b64encode(f.read()).decode('ascii')
        return mime, data, os.path.basename(abs_path)
    except Exception as e:
        log.warning("MEDIA: read error for %s: %s" % (abs_path, e))
        return None, None, None


# Files at or below this size still go inline (fast path, one emit). Above it
# they are uploaded over HTTP and referenced by attachment id. The threshold
# is well under the server's 12 MB transport ceiling even after base64's ~33%
# inflation, and it keeps the socket free for normal chat traffic.
_INLINE_MAX_BYTES = int(os.environ.get('IMBOT_INLINE_MAX_BYTES', str(600 * 1024)))


async def _upload_media_file(file_path, room_id):
    """Upload a file over HTTP and return the server's attachment record.

    Returns the parsed attachment dict (id/fileName/mimeType/fileSize/
    downloadUrl/thumbnailUrl) or None on any failure. Never raises — a
    failed attachment must not kill the turn's text reply.
    """
    abs_path = os.path.abspath(os.path.expanduser(file_path))
    if not os.path.isfile(abs_path):
        log.warning("MEDIA: file not found: %s" % abs_path)
        return None
    name = os.path.basename(abs_path)
    mime, _ = mimetypes.guess_type(abs_path)
    mime = mime or 'application/octet-stream'
    try:
        import aiohttp
        form = aiohttp.FormData()
        form.add_field('token', INVITE_CODE)
        form.add_field('roomId', room_id)
        with open(abs_path, 'rb') as fh:
            form.add_field('file', fh, filename=name, content_type=mime)
            timeout = aiohttp.ClientTimeout(total=600)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                url = IMBOT_URL.rstrip('/') + '/api/files/agent/upload'
                async with session.post(url, data=form) as resp:
                    if resp.status != 201:
                        body = (await resp.text())[:300]
                        log.warning("[%s] MEDIA upload HTTP %s for %s: %s"
                                    % (room_id[:12], resp.status, name, body))
                        return None
                    att = await resp.json()
        log.info("[%s] MEDIA: uploaded %s (%s, %d bytes) -> attachment %s"
                 % (room_id[:12], name, mime, os.path.getsize(abs_path), att.get('id')))
        return att
    except Exception as e:
        log.warning("[%s] MEDIA upload failed for %s: %s" % (room_id[:12], name, e))
        return None


def _parse_media(text, room_id):
    """Split MEDIA: tags out of a reply.

    Returns (clean_text, attachments) where each attachment is EITHER
      {'fileName', 'mimeType', 'data'}      — small file, sent inline
      {'_upload_path', 'fileName'}          — large file, to be uploaded over
                                              HTTP by the caller; the socket
                                              packet then carries only a ref
    """
    matches = _MEDIA_RE.findall(text or '')
    if not matches:
        return text, []
    clean = _MEDIA_RE.sub('', text).strip()
    attachments = []
    seen = set()
    for file_path in matches:
        fp = file_path.strip()
        if fp in seen:
            continue
        seen.add(fp)

        abs_path = os.path.abspath(os.path.expanduser(fp))
        try:
            size = os.path.getsize(abs_path)
        except OSError:
            log.warning("MEDIA: file not found: %s" % abs_path)
            continue

        if size > _INLINE_MAX_BYTES:
            attachments.append({'_upload_path': fp, 'fileName': os.path.basename(abs_path)})
            continue

        mime, b64, name = _media_file(fp)
        if b64:
            log.info("[%s] MEDIA: encoded %s (%s, %d chars)"
                     % (room_id[:12], name, mime, len(b64)))
            attachments.append({'fileName': name, 'mimeType': mime, 'data': b64})
    return clean, attachments

def _strip_tool_blocks(text):
    lines = (text or '').split('\n')
    out, i, n = [], 0, len(lines)
    def _is_diff_line(l):
        s = l.strip()
        return (l[:1] in '+- \\' or l.strip() == '' or l.startswith('@@')
                or l.lstrip().startswith(('a/', 'b/'))
                or s.startswith('diff --git') or s.startswith('index ')
                or s.startswith('--- ') or s.startswith('+++ ')
                or s == '\\ No newline at end of file')
    while i < n:
        line = lines[i]
        if '┊' in line:
            i += 1
            while i < n and _is_diff_line(lines[i]):
                i += 1
            continue
        out.append(line)
        i += 1
    return '\n'.join(out).strip()

def _scan_output(text):
    if not text or len(text) < 2:
        return False, ''
    lower = text.lower()
    for pat in _OUTPUT_PATTERNS:
        if pat.search(lower):
            return True, pat.pattern.replace('\\', '')
    return False, ''

# ── Friendly error surfacing ─────────────────────────────────────────────
# The model/provider can fail cleanly (e.g. rate-limit / usage quota hit).
# Instead of a vague "Sorry, I didn't get a response", surface a readable
# message so the user knows WHY — mirroring what Hermes shows directly on
# Feishu. Applies on BOTH the non-zero-exit path and the empty-reply path.
_QUOTA_PATTERNS = re.compile(
    r'(?i)(\b429\b|rate[-_\s]?limit|usage[-\s]?quota|usage[-\s]?limit|'
    r'insufficient_quota|exceeded\s+|quota\s+|api call failed)'
)
_ID_TRIM = re.compile(r'\bRequest\s*id\s*:?\s*\S*\s*$', re.I)

def _extract_quota_detail(raw):
    """Pull the informative sentence (quota / reset time / upgrade hint) out of
    a raw provider error, trimming trailing request-id noise. Returns '' if
    nothing useful is found to keep the generic fallback."""
    for marker in ('You have exceeded', 'exceeded the', 'will reset at',
                   'rate limit reached', 'usage quota', 'insufficient_quota'):
        i = raw.lower().find(marker.lower())
        if i >= 0:
            seg = raw[i:]
            seg = _ID_TRIM.sub('', seg).strip()
            return seg[:300]
    return raw.strip()[:300]

def _friendly_error(raw):
    """Map a raw agent/provider error into a friendly, informative reply, or
    None if it isn't a recognizable model/provider failure (keep generic)."""
    if not raw:
        return None
    if not _QUOTA_PATTERNS.search(raw):
        return None
    detail = _extract_quota_detail(raw)
    head = '⚠️ 模型调用失败（HTTP 429 限流/配额）。'
    if detail:
        return '%s\n%s' % (head, detail)
    return '⚠️ 模型调用失败（HTTP 429 限流/配额），请稍后重试或升级套餐。'

def _parse_agent_output(stdout, stderr):
    session_id = None
    # Try stderr first (legacy -Q mode), then stdout footer
    for line in (stderr or '').splitlines():
        m = _SESSION_ID_RE.match(line.strip())
        if m:
            session_id = m.group(1)
            break
    if not session_id:
        for line in (stdout or '').splitlines():
            s = line.strip()
            if s.startswith('Session:') and not s.startswith('Session ended'):
                sid = s.split(':', 1)[1].strip().split()[0]
                if sid:
                    session_id = sid
                    break
    # Track LAST reply block — when sessions are resumed, Hermes outputs
    # multiple ╭╰ blocks (one per tool turn). Only keep the final reply.
    last_reply_lines = []
    in_reply = False
    in_footer = False
    in_diff = False
    for line in (stdout or '').splitlines():
        stripped = line.strip()
        # Detect reply block boundaries
        if any(c in stripped for c in ('╭',)):
            in_reply = True
            last_reply_lines = []
            continue
        if any(c in stripped for c in ('╰',)):
            in_reply = False
            continue
        if not in_reply:
            # Outside reply blocks — only extract session_id from stderr
            continue
        # Inside a reply block — filter noise but keep content
        if not stripped:
            continue
        if stripped.startswith('Warning:') or stripped.startswith('\u21bb Resumed session'):
            continue
        # Hermes injects a one-shot provider/model switch notice INTO the
        # reply block when the primary model fails and a fallback takes over
        # (agent/chat_completion_helpers.py::_pending_fallback_notice).
        # It is operator-facing telemetry, not conversation — drop it so it
        # never leaks into the chat message the user sees.
        # Formats seen: "🔄 Switched to fallback model: A via B → C via D",
        # "↻ Switched to fallback: model (provider)".
        if _FALLBACK_NOTICE_RE.match(stripped):
            continue
        if _SESSION_ID_RE.match(stripped):
            continue
        if stripped == '│':
            continue
        if stripped in ('Initializing agent...',):
            continue
        if stripped.startswith('Query: '):
            continue
        if all(c in '─═━' for c in stripped) and len(stripped) > 3:
            continue
        if stripped.startswith('- 👤') or stripped.startswith('- 🤖'):
            continue
        if stripped.startswith('Resume this session with:') or stripped.startswith('hermes --resume'):
            in_footer = True
            continue
        if in_footer and (stripped.startswith('Session:') or stripped.startswith('Duration:') or stripped.startswith('Messages:')):
            continue
        in_footer = False
        if stripped in ('```json', '```'):
            continue
        # Skip progress lines (┊) and their associated diff output
        if '┊' in stripped:
            in_diff = True
            continue
        if in_diff and (
            stripped.startswith(('a/', 'b/')) or
            stripped.startswith('@@') or
            stripped.startswith('index ') or
            stripped.startswith('diff --git') or
            stripped.startswith('--- ') or
            stripped.startswith('+++ ') or
            stripped == '\\ No newline at end of file' or
            (stripped and stripped[0] in '+-')
        ):
            continue
        in_diff = False
        last_reply_lines.append(line)
    return _strip_tool_blocks('\n'.join(last_reply_lines)), session_id

def _parse_clarify(text):
    blocks = _CLARIFY_RE.findall(text or '')
    if not blocks:
        return text, []
    clean = _CLARIFY_RE.sub('', text).strip()
    parsed = []
    for block in blocks:
        try:
            parsed.append(json.loads(block.strip()))
        except Exception:
            parsed.append({'question': block.strip(), 'choices': [],
                           'timeout': int(os.environ.get('IMBOT_CLARIFY_TIMEOUT', '1800'))})
    return clean, parsed

def _task_summary(content, attachments):
    s = (content or '').strip().replace('\n', ' ')
    if not s and attachments:
        s = "处理附件 %s" % (attachments[0].get('fileName', '文件'))
    s = s or "处理请求"
    return s if len(s) <= 24 else (s[:24] + '…')

def parse_model_command(text):
    t = (text or '').strip()
    for rx in _MODEL_CMD_RES:
        m = rx.match(t)
        if m:
            return (m.groupdict().get('m') or '').strip()
    return None

def probe_model(model):
    """Probe a model with a test query. Returns (ok, err_message)."""
    if BACKEND == 'hermes':
        cmd = [AGENT_BIN, 'chat', '-q', 'Reply with exactly: OK', '-m', model,
               '--source', IMBOT_SOURCE + '-probe', '-Q']
    elif BACKEND == 'openclaw':
        cmd = [AGENT_BIN, 'agent', '--message', 'Reply with exactly: OK',
               '--model', model, '--session-key', 'agent:main:probe-%s' % uuid.uuid4().hex[:8],
               '--json', '--timeout', '30']
    else:
        cmd = [AGENT_BIN, '-p', 'Reply with exactly: OK', '--model', model]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90,
                           env=os.environ.copy())
    except subprocess.TimeoutExpired:
        return False, 'probe timed out'
    except Exception as e:
        return False, str(e)[:140]
    if r.returncode == 0:
        if BACKEND == 'openclaw':
            try:
                d = json.loads(r.stdout)
                text = ''.join(p.get('text', '') for p in d.get('result', {}).get('payloads', []))
                if text.strip():
                    return True, ''
            except Exception:
                pass
        elif (r.stdout or '').strip():
            return True, ''
    err = ((r.stderr or '') + ' ' + (r.stdout or '')).strip()
    return False, (err[:140] or 'no output')

def model_switch_busy_reply(target):
    """Reply used when /model arrives while a turn is running in that room.

    Switching the model blocks on the room lock (held for the whole turn), so
    refuse fast instead of queueing behind a 60-minute turn.
    """
    return ("这个房间正在处理一条消息，模型切换要等它跑完。"
            "请稍后再发 `/model %s`，或先发 `/model` 看当前模型。" % target)


def handle_model_switch(room_id, target):
    lock = _room_lock(room_id)
    with lock:
        if target == '':
            cur = room_models.get(room_id) or IMBOT_MODEL or '(profile default)'
            return "Current model for this room: %s\n(Use `/model <name>` to switch.)" % cur
        prev = room_models.get(room_id)
        log.info("Probing model '%s' for room %s..." % (target, room_id))
        ok, err = probe_model(target)
        if ok:
            room_models[room_id] = target
            _save_json(MODEL_MAP_FILE, room_models)
            log.info("Room %s model -> %s" % (room_id, target))
            return "Switched to model `%s` for this room." % target
        kept = prev or IMBOT_MODEL or 'the current model'
        log.warning("Model '%s' probe failed (%s); kept %s" % (target, err, kept))
        return ("Could not switch to `%s` - it failed a quick test (%s). "
                "Keeping %s." % (target, err, ('`%s`' % kept) if prev or IMBOT_MODEL else kept))

def _build_cmd(resume_sid, content, room_id):
    """Build agent CLI command (backend-specific)."""
    model = room_models.get(room_id) or IMBOT_MODEL

    if BACKEND == 'claude':
        cmd = [AGENT_BIN, '-p', content]
        if resume_sid:
            cmd.extend(['--resume', resume_sid])
        if model:
            cmd.extend(['--model', model])
        return cmd

    if BACKEND == 'openclaw':
        # OpenClaw: use 'agent' command with --session-key and --json
        session_key = 'agent:main:%s' % room_id
        cmd = [AGENT_BIN, 'agent', '--message', content,
               '--session-key', session_key, '--json',
               '--timeout', str(IMBOT_AGENT_TIMEOUT)]
        if model:
            cmd.extend(['--model', model])
        return cmd

    # Hermes (default)
    if resume_sid:
        cmd = [AGENT_BIN, '-r', resume_sid, 'chat', '-q', content,
               '--source', IMBOT_SOURCE]
    else:
        full = build_system_preamble() + content
        cmd = [AGENT_BIN, 'chat', '-q', full, '--source', IMBOT_SOURCE]
    if model:
        cmd.extend(['-m', model])
    if IMBOT_TOOLSETS:
        cmd.extend(['-t', IMBOT_TOOLSETS])
    return cmd


# ── OpenClaw: parse JSON response (handles mediaUrl stripping) ──────────────
def _parse_openclaw_output(stdout, room_id):
    """Parse openclaw --json output. Extract text, mediaUrl, sessionId."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return stdout.strip()[:4000], None

    payloads = data.get('result', {}).get('payloads', [])
    texts = []
    seen_urls = set()
    for p in payloads:
        t = p.get('text', '')
        if t:
            texts.append(t)
        # openclaw strips MEDIA: and puts paths in mediaUrl/mediaUrls
        for key in ('mediaUrl', 'mediaUrls'):
            urls = p.get(key)
            if urls:
                if isinstance(urls, str):
                    urls = [urls]
                for url in urls:
                    if url and url.startswith('/') and url not in seen_urls:
                        seen_urls.add(url)
                        texts.append('MEDIA:' + url)

    reply = '\n'.join(texts).strip()
    if not reply:
        reply = '(no response)'

    # Extract session id from meta
    session_id = None
    meta = data.get('result', {}).get('meta', {})
    agent_meta = meta.get('agentMeta', {})
    session_id = agent_meta.get('sessionId')

    return reply, session_id


# ── Approval bridge (parent side) ───────────────────────────────────────────
# Hermes runs each turn as a child process. Its approval state is process-local
# and has no external reads, so the decision has to reach the child over a
# channel it opened itself: a Unix socket. The child-side plugin is
# `imbot_approval_bridge`; this is the other end.
#
# Protocol (newline-delimited JSON, one connection per turn):
#   child → parent  {"type":"approval_request","session_key":..,"command":..,
#                    "description":..,"pattern_keys":[..]}
#   parent → child  {"choice":"once"|"session"|"always"|"deny"}
#
# `emit_request(room_id, payload)` is supplied by the socket layer and is
# responsible for surfacing the request in the chat (msgType 'approval').
# `wait_decision(approval_id, timeout)` returns the user's choice, or "deny"
# on timeout so a lost UI never silently approves.

IMBOT_APPROVAL_TIMEOUT = int(os.environ.get('IMBOT_APPROVAL_TIMEOUT', '300'))
IMBOT_APPROVAL_ENABLED = os.environ.get('IMBOT_APPROVAL_ENABLED', '1') not in ('0', 'false', 'no')
# How long to wait for the child to connect its approval socket. The plugin
# connects at discovery time, so seconds. Bounded to avoid leaking a thread
# and a socket file per turn when the plugin is missing.
APPROVAL_ACCEPT_TIMEOUT = int(os.environ.get('IMBOT_APPROVAL_ACCEPT_TIMEOUT', '45'))

_approval_lock = threading.Lock()
_approval_pending = {}   # approval_id -> dict(choice=None, event=threading.Event())


def _approval_respond(approval_id, choice):
    """Called by the socket layer when the user clicks a button."""
    with _approval_lock:
        entry = _approval_pending.get(approval_id)
        if not entry:
            return False
        entry['choice'] = choice
        entry['event'].set()
    return True


def _approval_cancel_room(room_id):
    """Deny anything still pending for a room (turn aborted / listener restart)."""
    with _approval_lock:
        ids = [aid for aid, e in _approval_pending.items() if e.get('room_id') == room_id]
    for aid in ids:
        _approval_respond(aid, 'deny')


def _approval_wait(approval_id, timeout):
    with _approval_lock:
        entry = _approval_pending.get(approval_id)
    if not entry:
        return 'deny'
    if not entry['event'].wait(timeout):
        _approval_respond(approval_id, 'deny')   # fail closed
        entry['event'].wait(1)
    with _approval_lock:
        _approval_pending.pop(approval_id, None)
    choice = entry.get('choice')
    return choice if choice in ('once', 'session', 'always', 'deny') else 'deny'


def _approval_serve(sock_path, room_id, emit_request):
    """Accept the child's connection and mediate approvals until it disconnects."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(sock_path)
        srv.listen(1)
    except Exception as e:
        log.error("[%s] approval: cannot bind %s: %s" % (room_id[:12], sock_path, e))
        try: srv.close()
        except Exception: pass
        return

    conn = None
    try:
        # The child connects within a few seconds of start (the plugin
        # registers at discovery time). A long accept timeout would leak one
        # thread + socket file per turn whenever the plugin fails to load, so
        # bound it and let the turn proceed without a bridge.
        srv.settimeout(APPROVAL_ACCEPT_TIMEOUT)
        try:
            conn, _ = srv.accept()
        except Exception as e:
            log.warning("[%s] approval: no child connected: %s" % (room_id[:12], e))
            return
        conn.settimeout(None)
        stream = conn.makefile('rwb')
        while True:
            line = stream.readline()
            if not line:
                break
            try:
                req = json.loads(line.decode())
            except Exception as e:
                log.warning("[%s] approval: bad request: %s" % (room_id[:12], e))
                break
            if req.get('type') != 'approval_request':
                continue

            approval_id = 'apv_%s' % uuid.uuid4().hex[:12]
            with _approval_lock:
                _approval_pending[approval_id] = {
                    'room_id': room_id, 'choice': None, 'event': threading.Event(),
                }
            try:
                emit_request(room_id, {
                    'approvalId': approval_id,
                    'command': req.get('command', ''),
                    'description': req.get('description', ''),
                    'patternKeys': req.get('pattern_keys') or [],
                    'timeout': IMBOT_APPROVAL_TIMEOUT,
                })
            except Exception as e:
                log.error("[%s] approval: emit failed: %s" % (room_id[:12], e))

            choice = _approval_wait(approval_id, IMBOT_APPROVAL_TIMEOUT)
            log.info("[%s] approval %s -> %s" % (room_id[:12], approval_id, choice))
            try:
                stream.write((json.dumps({'choice': choice}) + '\n').encode())
                stream.flush()
            except Exception as e:
                log.warning("[%s] approval: reply failed: %s" % (room_id[:12], e))
                break
    finally:
        _approval_cancel_room(room_id)
        try:
            if conn: conn.close()
        except Exception: pass
        try: srv.close()
        except Exception: pass
        try: os.unlink(sock_path)
        except Exception: pass


def call_agent(content, room_id, send_progress=None, task_id=None, _is_retry=False,
               emit_approval=None):
    """Generate a reply via the room's persistent agent session (sync)."""
    if send_progress is None:
        send_progress = lambda _text: None

    lock = _room_lock(room_id)
    with lock:
        existing_sid = room_sessions.get(room_id)
        env = os.environ.copy()

        if IMBOT_MODEL and BACKEND == 'hermes' and not room_models.get(room_id):
            env['HERMES_INFERENCE_MODEL'] = IMBOT_MODEL
        if BACKEND == 'claude':
            env['ANTHROPIC_BASE_URL'] = 'https://api.deepseek.com/v1'
            env['ANTHROPIC_AUTH_TOKEN'] = (os.environ.get('DEEPSEEK_API_KEY') or
                                           env.get('DEEPSEEK_API_KEY', ''))
            env.setdefault('ANTHROPIC_AUTH_TOKEN', os.environ.get('ANTHROPIC_API_KEY', ''))

        # Approval bridge: only the hermes backend has one. The child plugin
        # activates on IMBOT_APPROVAL_SOCKET and stays inert without it.
        approval_sock = None
        approval_thread = None
        if (BACKEND == 'hermes' and IMBOT_APPROVAL_ENABLED and emit_approval):
            approval_sock = '/tmp/imbot-approval-%d-%s.sock' % (
                os.getpid(), uuid.uuid4().hex[:8])
            try:
                os.unlink(approval_sock)   # stale file from a killed turn
            except OSError:
                pass
            env['IMBOT_APPROVAL_SOCKET'] = approval_sock
            # Route approval.py into the gateway/ask queue branch instead of
            # the CLI prompt branch, which has no interactive terminal here.
            env['HERMES_EXEC_ASK'] = '1'
            approval_thread = threading.Thread(
                target=_approval_serve,
                args=(approval_sock, room_id, emit_approval),
                daemon=True,
                name='imbot-approval-%s' % room_id[:8],
            )
            approval_thread.start()

        cmd = _build_cmd(existing_sid, content, room_id)

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, env=env)
        except FileNotFoundError:
            log.error("Agent binary not found at %s" % AGENT_BIN)
            return "Agent CLI not found. Please check your installation."
        except Exception as e:
            log.error("Agent error: %s" % e)
            return "Internal error: %s" % str(e)[:200]

        if task_id:
            with _procs_guard:
                _running_procs[task_id] = proc

        try:
            # Stream stdout line-by-line so progress messages arrive in real-time.
            # proc.communicate() buffers everything — progress is lost during execution.
            stdout_lines = []
            stderr_lines = []

            def read_stderr():
                nonlocal stderr_lines
                for line in proc.stderr:
                    stderr_lines.append(line)

            stderr_thread = threading.Thread(target=read_stderr, daemon=True)
            stderr_thread.start()

            # Event-driven progress: send stdout deltas as progress messages.
            # Replaces the old periodic timer pulse — now every new meaningful
            # line is accumulated and flushed as a batch, throttled to avoid
            # message storms (max one progress msg every PROGRESS_THROTTLE sec).
            progress_buffer = []       # accumulated filtered output lines
            sent_count = 0             # how many buffer lines already emitted
            last_flush = time.time()   # last progress emit timestamp

            def _is_diff_line(s):
                """Return True if this line looks like a unified diff fragment."""
                return (
                    s.startswith('diff --git') or s.startswith('index ') or
                    s.startswith('--- ') or s.startswith('+++ ') or
                    s.startswith('@@') or s.startswith('+') or s.startswith('-') or
                    s.startswith('\\ No newline') or
                    'a/' in s[:4] or 'b/' in s[:4]   # a/foo.py b/foo.py
                )

            def _is_tui_noise(s):
                """Return True if this line is pure TUI decoration, separator, or low-value output."""
                if not s:
                    return True
                # Pure box-drawing characters
                if set(s).issubset({'╭','╰','─','│','├','┤','┬','┴','┼','╮','╯',' '}):
                    return True
                # TUI borders containing text: ╭─ ⚕ Hermes ───...╮
                if s[0] in '╭╰├┤┌┐└┘' and s[-1] in '╭╰╮╯├┤┌┐└┘│':
                    return True
                # Repeated separator chars (─── or === or ***)
                if len(s) > 8 and len(set(s.replace('─','').replace('═','').replace('━','').replace('─','').strip())) <= 2:
                    return True
                # Overly long lines → commands, path lists, base64 blobs
                if len(s) > 200:
                    return True
                # Session / footer metadata
                if s.startswith('Session:') or s.startswith('Duration:') or s.startswith('Messages:'):
                    return True
                if s.startswith('Query:') or s == 'Enter your query (or /help):':
                    return True
                # User/assistant echo lines (e.g. "- 👤 Hello" / "- 🤖 Reply")
                if s.startswith('- 👤') or s.startswith('- 🤖'):
                    return True
                # Hermes session/init noise
                if s.startswith('↻ Resumed session'):
                    return True
                if s == 'Initializing agent...':
                    return True
                # Pure ANSI codes
                if '\x1b[' in s and len(s.replace('\x1b', '').strip()) < 10:
                    return True
                return False

            try:
                tool_count = [0]
                last_activity = ['']
                in_diff_block = False  # track multi-line diff segments
                in_tool_block = False  # suppress verbose tool output (diff/code) between ┊ lines
                in_query_preamble = False  # suppress Hermes query echo (incl SYSTEM block) until first ┊
                in_tui_reply_block = False  # suppress content inside ╭╰ reply blocks (handled by _parse_agent_output)
                for line in proc.stdout:
                    line = line.rstrip('\n\r')
                    stdout_lines.append(line)
                    # Count tool invocations for final summary
                    if any(kw in line for kw in ('Tool:', 'tool_call', '<｜｜DSML｜｜tool_calls>', '▌', '┊')):
                        tool_count[0] += 1
                    # Extract activity from hermes progress lines (┊ emoji description)
                    if '┊' in line:
                        marker = line.find('┊')
                        rest = line[marker+1:].strip()
                        if rest:
                            last_activity[0] = rest
                        # Clear query preamble on first ┊ line
                        in_query_preamble = False
                        # Suppress tool output for verbose tools (diff/write/patch/code)
                        if any(kw in rest.lower() for kw in ('diff', 'write', 'patch', 'code')):
                            in_tool_block = True
                        else:
                            in_tool_block = False

                    stripped = line.strip()

                    # Skip query preamble (Query: echo + SYSTEM block + room members + user msg echo)
                    if in_query_preamble:
                        continue

                    # Start query preamble tracking
                    if stripped.startswith('Query:') or stripped == 'Enter your query (or /help):':
                        in_query_preamble = True
                        continue

                    # Skip verbose tool block content
                    if in_tool_block and '┊' not in stripped:
                        continue

                    # Track TUI reply block boundaries (╭...╰).
                    # Content inside these blocks IS the final reply (already
                    # captured by _parse_agent_output at end-of-run) — don't
                    # leak it into progress messages, or the progress bubble
                    # ends up duplicating the final text bubble.
                    # Must run BEFORE _is_tui_noise: the Hermes reply header
                    # line `╭─ ⚕ Hermes ─...╮` has ╭ as both first and last
                    # char, so _is_tui_noise returns True for that line and
                    # we'd never see the boundary marker.
                    if stripped.startswith('╭'):
                        in_tui_reply_block = True
                        continue
                    if stripped.startswith('╰'):
                        in_tui_reply_block = False
                        continue
                    if in_tui_reply_block:
                        continue

                    # Skip TUI noise
                    if _is_tui_noise(stripped):
                        continue

                    # Deduplicate consecutive identical ┊ progress lines
                    # Hermes reprints the same preparing/running line repeatedly
                    if '┊' in stripped:
                        if progress_buffer and progress_buffer[-1] == stripped:
                            continue

                    # Skip diff blocks — both the header lines and content (+/-/@@ lines)
                    if _is_diff_line(stripped):
                        in_diff_block = True
                        continue
                    if in_diff_block:
                        # Once we hit a non-diff, non-empty line, the diff block ends
                        if stripped and not stripped.startswith(' '):
                            in_diff_block = False
                        else:
                            continue

                    progress_buffer.append(stripped)

                    # Flush only new content (since last sent), throttled
                    now = time.time()
                    new_count = len(progress_buffer) - sent_count
                    if tool_count[0] > 0 and (new_count >= 15 or (new_count > 0 and now - last_flush >= PROGRESS_THROTTLE)):
                        delta = '\n'.join(progress_buffer[sent_count:])
                        if send_progress and delta.strip():
                            send_progress(delta.strip())
                        sent_count = len(progress_buffer)
                        last_flush = now
                        # Keep buffer bounded
                        if len(progress_buffer) > 100:
                            progress_buffer = progress_buffer[-40:]
                            sent_count = min(sent_count, len(progress_buffer))

                # Flush any remaining new lines (only if tools were used)
                remainder = progress_buffer[sent_count:]
                if remainder and send_progress and tool_count[0] > 0:
                    delta = '\n'.join(remainder)
                    if delta.strip():
                        send_progress(delta.strip())
            except BaseException:
                pass

            try:
                proc.wait(timeout=IMBOT_AGENT_TIMEOUT + 30)
            except subprocess.TimeoutExpired:
                proc.kill()
                try: proc.wait(timeout=5)
                except BaseException: pass
                stderr_thread.join(timeout=2)
                return "⚠️ 任务超时（%ds），请拆分成更小的步骤。" % IMBOT_AGENT_TIMEOUT

            stderr_thread.join(timeout=2)
            stdout = '\n'.join(stdout_lines)
            stderr = ''.join(stderr_lines)
        except Exception as e:
            log.error("Agent process error: %s" % e)
            try: proc.kill()
            except: pass
            return "Internal error: %s" % str(e)[:200]

        if task_id:
            with _procs_guard:
                _running_procs.pop(task_id, None)

        if task_id and task_id in _cancelled:
            with _procs_guard:
                _cancelled.discard(task_id)
            return "🛑 任务已取消。"

        if proc.returncode != 0:
            err_msg = stderr.strip() if stderr else 'empty response'
            log.error("Agent exited %s: %s" % (proc.returncode, err_msg[:200]))
            # Auto-reset session on known session errors
            session_lost = existing_sid and (
                'session not found' in err_msg.lower() or
                'resumed session' in err_msg.lower() or
                (not stdout.strip() and 'session_id' in err_msg.lower())
            )
            if session_lost:
                room_sessions.pop(room_id, None)
                _save_json(SESSION_MAP_FILE, room_sessions)
                if not _is_retry:
                    if send_progress:
                        send_progress("🔄 检测到会话过期，正在启动新会话…")
                    return call_agent(content, room_id, send_progress, task_id, _is_retry=True)
            friendly = _friendly_error(err_msg)
            if friendly:
                return friendly
            return "Sorry, I had trouble processing that. (%s)" % err_msg[:100]

        # Parse output (backend-specific)
        if BACKEND == 'openclaw':
            reply, parsed_sid = _parse_openclaw_output(stdout, room_id)
        else:
            reply, parsed_sid = _parse_agent_output(stdout, stderr)

        final_sid = parsed_sid or existing_sid
        if final_sid and room_sessions.get(room_id) != final_sid:
            room_sessions[room_id] = final_sid
            _save_json(SESSION_MAP_FILE, room_sessions)
            if not existing_sid:
                log.info("Room %s <-> session %s" % (room_id, final_sid))

        if not reply:
            # Provider may have failed cleanly (e.g. quota) but left a message
            # only on stderr with exit code 0. Re-read the combined error.
            combined = (stderr or '') + ' ' + (stdout or '')
            friendly = _friendly_error(combined)
            if friendly:
                return friendly
            return "Sorry, I didn't get a response. Could you try again?"
        # Strip "Timeout — denying command" prefix from agent output
        reply = re.sub(r'^\s*⏱\s*Timeout\s*—\s*denying command\s*\n?', '', reply)
        return reply


# ── Socket.io event handlers + main runner (async) ──────────────────────────
# ── dsh (DeepSeek Harness) ACP backend ──────────────────────────────────────
# One long-lived dsh ACP process; one session per room (multi-turn via repeated
# session/prompt on the same sessionId). Lazily started on first use.
DSH_CLIENT = None
DSH_CLIENT_LOCK = asyncio.Lock()

def _build_dsh_cmd():
    """Build the dsh ACP server launch command (docker exec + node + tsx)."""
    key = os.environ.get('DEEPSEEK_API_KEY', '')
    base = os.environ.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com/v1')
    if not key:
        try:
            with open(os.path.expanduser('~/.hermes/auth.json')) as f:
                pool = json.load(f).get('credential_pool', {}).get('deepseek', [])
            if pool:
                key = pool[0].get('access_token', '') or key
                base = pool[0].get('base_url', base)
        except Exception:
            pass
    if not key:
        raise RuntimeError('DEEPSEEK_API_KEY not found (env or ~/.hermes/auth.json)')
    container = os.environ.get('DSH_CONTAINER', 'dsh-agent')
    dsh_src = os.environ.get('DSH_SRC', '/dsh-src')
    return (
        'docker exec -i -e DEEPSEEK_API_KEY=%s -e DEEPSEEK_BASE_URL=%s '
        '%s sh -c "cd %s && node --import tsx '
        'packages/examples/acp-demo/src/bin.ts '
        '--config examples/acp-agent/cordis.yml"' % (key, base, container, dsh_src)
    )

async def _get_dsh_client():
    global DSH_CLIENT
    if DSH_CLIENT is None:
        async with DSH_CLIENT_LOCK:
            if DSH_CLIENT is None:
                try:
                    import dsh_acp_client as dsh_mod
                except ImportError:
                    log.error('dsh_acp_client.py not found next to connector')
                    raise
                DSH_CLIENT = dsh_mod.DshAcpClient(_build_dsh_cmd(), cwd='/tmp', log=log.info)
                await DSH_CLIENT.start()
    return DSH_CLIENT

async def _invoke_agent(room_id, effective, send_progress, task_id, emit_approval=None):
    """Invoke the agent backend (dsh via ACP; others via sync subprocess)."""
    if BACKEND == 'dsh':
        client = await _get_dsh_client()
        text, stop_reason = await client.prompt(room_id, effective)
        return text
    return await asyncio.get_event_loop().run_in_executor(
        None, call_agent, effective, room_id, send_progress, task_id, False, emit_approval)


async def _run_turn_async(room_id, effective, task_id, summary, sender_name):
    """Run one agent turn (off the socket read loop, so other rooms stay alive)."""
    main_loop = asyncio.get_running_loop()
    def send_progress(text):
        try:
            asyncio.run_coroutine_threadsafe(
                sio.emit('message:send',
                         {'roomId': room_id, 'content': text, 'msgType': 'progress'},
                         namespace='/agent'),
                main_loop)
        except Exception as e:
            log.error("Progress emit failed: %s" % e)

    def emit_approval(room_id_, payload):
        """Surface an approval request in the chat (msgType 'approval')."""
        md = json.dumps({
            'approvalId': payload.get('approvalId'),
            'command': payload.get('command', ''),
            'description': payload.get('description', ''),
            'patternKeys': payload.get('patternKeys') or [],
            'timeout': payload.get('timeout'),
            'status': 'pending',
        })
        content = payload.get('description') or '需要审批的危险命令'
        try:
            asyncio.run_coroutine_threadsafe(
                sio.emit('message:send',
                         {'roomId': room_id_, 'content': content,
                          'msgType': 'approval', 'metadata': md},
                         namespace='/agent'),
                main_loop)
        except Exception as e:
            log.error("Approval emit failed: %s" % e)

    try:
        await sio.emit('typing:start', {'roomId': room_id}, namespace='/agent')
    except Exception:
        pass

    try:
        await sio.emit('task:start',
                       {'roomId': room_id, 'taskId': task_id, 'summary': summary},
                       namespace='/agent')
    except Exception:
        pass

    try:
        # Inject room members context so agent knows who to @mention
        members_ctx = await build_members_context(room_id)
        if members_ctx:
            effective = members_ctx + effective
        # CRITICAL: suppress status-only replies — deliver result or nothing
        effective = (
            "[SYSTEM: Your reply goes directly to the user as a chat message.\n"
            "Do NOT output status updates like 'researching', 'please wait',\n"
            "'working on it', 'let me check', or any process narration.\n"
            "Work silently with tools, then output ONLY the finished answer.\n"
            "If you need to say something before finishing — DON'T. Just work.\n"
            "To send an image or file, include MEDIA:/absolute/path in your reply "
            "(PNG/JPG/GIF/WebP/SVG inline; other types as attachment).]\n\n"
            + effective
        )

        reply = await _invoke_agent(room_id, effective, send_progress, task_id, emit_approval)

        # ── Holding-reply retry loop ──────────────────────────────────
        # Weaker models may output status narration ("正在调研…") without
        # actually delivering results. Detect this and nudge them to continue.
        MAX_HOLDING_RETRIES = 2
        holding_retries = 0
        while True:
            # Content safety scan
            blocked, hit = _scan_output(reply)
            if blocked:
                log.warning("BLOCKED output for room %s: matched '%s'" % (room_id, hit))
                await sio.emit('message:send',
                               {'roomId': room_id,
                                'content': '⚠️ My response was blocked by content safety filters.',
                                'msgType': 'text'}, namespace='/agent')
                return

            # MEDIA: parsing + file sending (only on final reply)
            clean_reply, attachments = _parse_media(reply, room_id)

            # CLARIFY parsing
            clean_text, clarifies = _parse_clarify(clean_reply)

            if clean_text and _is_holding_reply(clean_text) and holding_retries < MAX_HOLDING_RETRIES:
                # Reroute to progress, then nudge agent to continue this session
                holding_retries += 1
                log.info("[%s] Holding reply #%d: %s..." % (room_id[:12], holding_retries, clean_text[:80]))
                await sio.emit('message:send', {
                    'roomId': room_id, 'content': clean_text, 'msgType': 'progress',
                }, namespace='/agent')
                # Nudge: the session is already saved, so call_agent will resume it
                effective = (
                    "[SYSTEM: Continue working. Output your FINAL answer NOW — "
                    "no narration, no status updates, just the deliverable.]"
                )
                reply = await _invoke_agent(room_id, effective, send_progress, task_id, emit_approval)
                continue

            # Final reply (not holding, or retries exhausted)
            break

        # Send attachments (only on final reply).
        #
        # Two shapes, because a large inline base64 packet makes engine.io
        # drop the connection and silently lose this whole turn (attachments
        # AND the text reply that follows). Large files are uploaded over HTTP
        # first and referenced by attachment id, so the socket packet stays a
        # few hundred bytes no matter how big the file is.
        for att in attachments:
            try:
                if '_upload_path' in att:
                    uploaded = await _upload_media_file(att['_upload_path'], room_id)
                    if not uploaded:
                        # Tell the user rather than silently dropping it.
                        await sio.emit('message:send', {
                            'roomId': room_id,
                            'content': '⚠️ 文件 %s 上传失败（详见服务端日志）' % att.get('fileName', 'file'),
                            'msgType': 'text',
                        }, namespace='/agent')
                        continue
                    meta = json.dumps({'attachments': [{
                        'id': uploaded['id'],
                        'fileName': uploaded.get('fileName') or att.get('fileName', 'file'),
                        'mimeType': uploaded.get('mimeType', 'application/octet-stream'),
                        'fileSize': uploaded.get('fileSize', 0),
                        'downloadUrl': uploaded.get('downloadUrl'),
                        'thumbnailUrl': uploaded.get('thumbnailUrl'),
                    }]})
                    await sio.emit('message:send', {
                        'roomId': room_id,
                        'content': uploaded.get('fileName') or att.get('fileName', 'file'),
                        'msgType': 'file',
                        'metadata': meta,
                    }, namespace='/agent')
                    log.info("[%s] Sent file (HTTP): %s (%s)"
                             % (room_id[:12], uploaded.get('fileName'), uploaded.get('mimeType')))
                    continue

                meta = json.dumps({
                    'fileName': att['fileName'],
                    'mimeType': att['mimeType'],
                    'data': att['data'],
                })
                await sio.emit('message:send', {
                    'roomId': room_id,
                    'content': att.get('fileName', 'file'),
                    'msgType': 'file',
                    'metadata': meta,
                }, namespace='/agent')
                log.info("[%s] Sent file: %s (%s)" % (room_id[:12], att['fileName'], att['mimeType']))
            except Exception as e:
                log.warning("[%s] File send failed: %s" % (room_id[:12], e))

        # Send text reply — after retry loop (not holding, or retries exhausted)
        if clean_text:
            await sio.emit('message:send', {
                'roomId': room_id, 'content': clean_text, 'msgType': 'text',
            }, namespace='/agent')
            log.info("[%s] Replied: %s..." % (room_id[:12], clean_text[:120]))

        # Send clarify blocks
        for ci, cq in enumerate(clarifies):
            clarify_id = '%s-%d' % (task_id, ci)
            try:
                await sio.emit('message:clarify', {
                    'roomId': room_id, 'clarifyId': clarify_id,
                    'question': cq.get('question', ''),
                    'choices': cq.get('choices', []),
                    'timeout': cq.get('timeout', 120),
                }, namespace='/agent')
            except Exception as e:
                log.warning("[%s] clarify emit failed: %s" % (room_id[:12], e))

        if clarifies and not clean_text:
            old_sid = room_sessions.pop(room_id, None)
            if old_sid:
                _save_json(SESSION_MAP_FILE, room_sessions)

    except Exception as e:
        log.error("[%s] Error generating reply: %s" % (room_id[:12], e))
        try:
            await sio.emit('message:send',
                           {'roomId': room_id, 'content': "Error: %s" % str(e)[:200],
                            'msgType': 'text'}, namespace='/agent')
        except Exception:
            pass
    finally:
        try:
            await sio.emit('typing:stop', {'roomId': room_id}, namespace='/agent')
        except Exception:
            pass
        try:
            await sio.emit('task:end', {'roomId': room_id, 'taskId': task_id},
                           namespace='/agent')
        except Exception:
            pass
        with _procs_guard:
            _cancelled.discard(task_id)

        # Drain-and-restart: if user interrupted with new messages
        restart = False
        with _turn_guard:
            if _room_restart.get(room_id):
                restart = True
        if restart:
            with _turn_guard:
                pending = _pending_msgs.pop(room_id, [])
                _room_restart.pop(room_id, None)
            if pending:
                parts = [effective]
                names = {sender_name}
                for eff, sname, _atts in pending:
                    parts.append(eff)
                    names.add(sname)
                combined = ("\n\n---\n[INTERRUPT: The user sent additional message(s). "
                            "Process ALL of the following together.]\n\n"
                            + "\n\n---\n".join(parts))
                new_task_id = uuid.uuid4().hex[:12]
                new_summary = "interrupt: " + ", ".join(sorted(names))
                with _turn_guard:
                    _room_turn[room_id] = {'task_id': new_task_id, 'running': True}
                await _run_turn_async(room_id, combined, new_task_id, new_summary,
                                      ", ".join(sorted(names)))
                return
            else:
                with _turn_guard:
                    _room_turn.pop(room_id, None)
        else:
            with _turn_guard:
                _room_turn.pop(room_id, None)


# ── Async main ──────────────────────────────────────────────────────────────
async def async_main():
    global sio, agent_id, known_rooms, shutting_down, last_rx_ts, last_hb_ts, room_sessions, room_models

    # Background decay loop: every 60s, fade streaks so a silent room recovers
    # without needing a human to speak. See _guard_decay_tick docstring.
    async def _decay_loop():
        try:
            while not shutting_down:
                await asyncio.sleep(60)
                _guard_decay_tick()
        except asyncio.CancelledError:
            return
    decay_task = asyncio.ensure_future(_decay_loop())

    sio = socketio.AsyncClient(
        reconnection=True, reconnection_attempts=0,
        reconnection_delay=3, reconnection_delay_max=60,
        # Force a 10s timeout on the underlying aiohttp websocket connect.
        # Without this, a hung TCP / partial-handshake server hangs the
        # reconnect loop indefinitely (the AsyncClient defaults
        # request_timeout=None). 10s + exponential backoff caps a worst-case
        # reconnect cycle around ~30-40s instead of the observed 35-minute
        # stall from 2026-09-03. See SKILL.md pitfall #25.
        request_timeout=10,
    )

    @sio.on('connect', namespace='/agent')
    async def on_connect():
        global last_rx_ts
        log.info('Connected to im-bot /agent namespace')
        last_rx_ts = time.time()

    @sio.on('disconnect', namespace='/agent')
    async def on_disconnect():
        log.info('Disconnected from /agent (socket.io will auto-reconnect)')

    @sio.on('welcome', namespace='/agent')
    async def on_welcome(data):
        global agent_id, agent_name, last_rx_ts
        agent_id = data.get('agentId')
        agent_name = data.get('agentName') or data.get('name') or ''
        rooms = data.get('rooms', [])
        known_rooms = set(rooms)
        # Restore server-side session map
        server_sessions = data.get('sessions') or {}
        if isinstance(server_sessions, dict) and server_sessions:
            changed = False
            for rid, sid in server_sessions.items():
                if sid and room_sessions.get(rid) != sid:
                    room_sessions[rid] = sid
                    changed = True
            if changed:
                _save_json(SESSION_MAP_FILE, room_sessions)
                log.info("Restored %d session map(s) from server" % len(server_sessions))
        log.info("Welcome — agentId=%s, rooms=%d, backend=%s" % (agent_id, len(known_rooms), BACKEND))
        last_rx_ts = time.time()

    @sio.on('message:new', namespace='/agent')
    async def on_message(msg):
        global shutting_down
        if shutting_down:
            return

        # Ignore our own echoes (not other agents)
        my_id = agent_id
        sender_id = msg.get('senderId', '')
        if my_id and sender_id == my_id:
            return

        sender_type = msg.get('senderType', 'user')
        content = msg.get('content', '') or ''
        sender_name = msg.get('senderName', 'Unknown')
        room_id = msg.get('roomId')

        attachments = extract_attachments(msg.get('metadata'))
        if not content.strip() and not attachments:
            return

        # ── Progress messages: ignore completely ───────────────────────
        # Other agents' tool-progress streams (msgType='progress') are pure
        # UX noise for the chat UI — they must not enter cooldown/streak
        # guards, must not be logged to room_log (would inflate context),
        # and must not trigger any reply. Silently return with one debug
        # line so future audits can still observe the stream.
        if msg.get('msgType') == 'progress':
            log.debug("[%s] progress from %s (ignored)" % (room_id[:12] if room_id else '?', sender_name))
            return

        # ── Multi-agent guard ───────────────────────────────────────────
        is_human = (sender_type != 'agent')
        # Human messages always pass guard (so streak reset always works).
        # Agent messages obey cooldown + dynamic back-pressure (see _guard_check).
        if _guard_check(room_id, is_human=is_human):
            log.info("[%s] Guard: dropped %s message from %s"
                     % (room_id[:12], 'human' if is_human else 'agent', sender_name))
            return
        _guard_bump(room_id, is_human=is_human)

        log.info("[%s] Message from %s: %s%s"
                 % (room_id[:12] if room_id else '?', sender_name, content[:80],
                    (" [+%d attachment(s)]" % len(attachments)) if attachments else ""))

        # ── @mention routing ─────────────────────────────────────────
        # - Human message → always process (broadcast)
        # - Agent message + @us → process
        # - Agent message + no @ → skip (prevents ping-pong loops)
        mentions = msg.get('mentions') or []
        was_mentioned = False
        if mentions:
            my_name = agent_name or agent_id or ''
            mentioned_ids = {m.get('agentId', '') for m in mentions if isinstance(m, dict)}
            mentioned_names = {m.get('agentName', '').lower() for m in mentions if isinstance(m, dict)}
            was_mentioned = (agent_id in mentioned_ids) or \
                            (any(my_name.lower() in n or n in my_name.lower() for n in mentioned_names))

        if sender_type == 'agent':
            if not was_mentioned:
                # BUG1 fix: always log agent-to-agent context per user design
                # ("agent 总是接收群内消息; 超过 2 人没 mention 不回复(但要记录)")
                _log_background(room_id, content, sender_name, 'agent-observed')
                log.info("[%s] Skip: agent msg from %s (not mentioned)" % (room_id[:12], sender_name))
                return
            # Agent @@mentioned us — process, and log 'observed' too (was missing)
            _log_background(room_id, content, sender_name, 'observed')
        else:
            # Human message
            if mentions and not was_mentioned:
                # Human @someone-else — skip, but log for context
                _log_background(room_id, content, sender_name, 'not-mentioned')
                return
            # Human broadcast or @us — process and log
            _log_background(room_id, content, sender_name, 'observed')

        # ── System message filter ──────────────────────────────────
        # Skip known system/cancel messages that agents shouldn't respond to
        _SYSTEM_PREFIXES = ('🛑', '⚠️', '🔄')
        if any(content.strip().startswith(p) for p in _SYSTEM_PREFIXES):
            return

        # In-chat model switch
        target = parse_model_command(content)
        if target is not None and not attachments:
            await sio.emit('typing:start', {'roomId': room_id}, namespace='/agent')
            try:
                # NEVER call handle_model_switch() inline: it takes the room lock
                # and runs a synchronous `subprocess.run()` probe. On 2027-01-02
                # that blocked this whole event loop for 11 minutes while a turn
                # held the room lock — heartbeats stopped, the server marked the
                # agent offline and every room in the fleet went silent.
                with _turn_guard:
                    _busy = bool((_room_turn.get(room_id) or {}).get('running'))
                if _busy and target != '':
                    reply = model_switch_busy_reply(target)
                else:
                    reply = await asyncio.get_event_loop().run_in_executor(
                        None, handle_model_switch, room_id, target)
                await sio.emit('message:send',
                               {'roomId': room_id, 'content': reply, 'msgType': 'text'},
                               namespace='/agent')
            finally:
                await sio.emit('typing:stop', {'roomId': room_id}, namespace='/agent')
            return

        effective = build_effective_content(content, attachments)

        # BUG3 fix: prepend observed room context (last 20 messages from
        # ~/.hermes/imbot_room_logs/<room_id>.jsonl) so the agent knows
        # what it previously observed — including agent-to-agent exchanges
        # that didn't trigger a reply but are now contextually relevant.
        room_ctx = build_room_log_context(room_id)
        if room_ctx:
            effective = room_ctx + effective

        # Interrupt-aware turn scheduling
        with _turn_guard:
            turn = _room_turn.get(room_id)
            if turn and turn.get('running'):
                log.info("Interrupt: cancelling running turn for room %s" % room_id)
                _pending_msgs.setdefault(room_id, []).append((effective, sender_name, attachments))
                _room_restart[room_id] = True
                tid = turn['task_id']
                with _procs_guard:
                    _cancelled.add(tid)
                    proc = _running_procs.get(tid)
                if proc:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return

            task_id = uuid.uuid4().hex[:12]
            _room_turn[room_id] = {'task_id': task_id, 'running': True}
            _room_restart.pop(room_id, None)

        summary = _task_summary(content, attachments)
        asyncio.create_task(_run_turn_async(room_id, effective, task_id, summary, sender_name))

    @sio.on('heartbeat:ack', namespace='/agent')
    async def on_heartbeat_ack(data):
        global last_rx_ts
        last_rx_ts = time.time()

    @sio.on('task:cancel', namespace='/agent')
    async def on_task_cancel(data):
        tid = (data or {}).get('taskId')
        if not tid:
            return
        with _procs_guard:
            _cancelled.add(tid)
            proc = _running_procs.get(tid)
        if proc:
            try:
                proc.kill()
            except Exception:
                pass
        log.info("Cancel requested for task %s" % tid)

    @sio.on('approval:response', namespace='/agent')
    async def on_approval_response(data):
        """User clicked a button on an approval card."""
        d = data or {}
        approval_id = d.get('approvalId')
        choice = d.get('choice')
        if not approval_id:
            return
        if choice not in ('once', 'session', 'always', 'deny'):
            choice = 'deny'
        ok = _approval_respond(approval_id, choice)
        log.info("approval:response id=%s choice=%s matched=%s"
                 % (approval_id, choice, ok))

    @sio.on('clarify:response', namespace='/agent')
    async def on_clarify_response(data):
        room_id = data.get('roomId')
        answer = data.get('answer', '')
        question = data.get('question', '')
        expired = data.get('expired', False)
        if not room_id or expired:
            return
        effective = ("The user answered your clarification:\nQuestion: %s\nAnswer: %s\n\n"
                     "Continue from where you left off." % (question, answer))
        task_id = uuid.uuid4().hex[:12]
        asyncio.create_task(_run_turn_async(room_id, effective, task_id,
                                            "clarify: " + (answer[:20] or "answered"), 'User'))

    @sio.on('*', namespace='/agent')
    async def on_any(event, data):
        global last_rx_ts
        last_rx_ts = time.time()

    @sio.on('error', namespace='/agent')
    async def on_error(data):
        log.error("Server error: %s" % data)

    @sio.on('session:reset', namespace='/agent')
    async def on_session_reset(data):
        """Server broadcasts session:reset when user clicks New Session button.
        Clears this room's session so next message starts fresh with preamble."""
        room_id = data.get('roomId') if isinstance(data, dict) else data
        if not room_id:
            return
        old_sid = room_sessions.pop(room_id, None)
        if old_sid:
            _save_json(SESSION_MAP_FILE, room_sessions)
            # Save to history so user can switch back
            history = _load_json(SESSION_HISTORY_FILE, {})
            history[room_id] = old_sid
            _save_json(SESSION_HISTORY_FILE, history)
            log.info("[%s] Session reset — dropped session %s" % (room_id[:12], old_sid))
            # Send system message with session ID for switch-back
            try:
                await sio.emit('message:send', {
                    'roomId': room_id,
                    'content': 'Session ended: %s' % old_sid,
                    'msgType': 'system',
                    'metadata': json.dumps({'sessionId': old_sid, 'action': 'session:ended'}),
                }, namespace='/agent')
            except Exception:
                pass
        else:
            log.info("[%s] Session reset — no active session to drop" % room_id[:12])
        _guard_reset(room_id)
        with _turn_guard:
            _room_turn.pop(room_id, None)
            _room_restart.pop(room_id, None)
        # Ack back so server knows we processed it
        try:
            await sio.emit('session:reset:ack', {'roomId': room_id}, namespace='/agent')
        except Exception:
            pass

    @sio.on('session:restore', namespace='/agent')
    async def on_session_restore(data):
        """User clicked 'switch back' — save current session, restore old one."""
        room_id = data.get('roomId') if isinstance(data, dict) else data
        if not room_id:
            return
        history = _load_json(SESSION_HISTORY_FILE, {})
        target_sid = history.pop(room_id, None)
        if not target_sid:
            log.info("[%s] Session restore — no history found" % room_id[:12])
            return
        # Save current session to history before switching away
        cur_sid = room_sessions.pop(room_id, None)
        if not cur_sid:
            # No active session — mark as placeholder so user can switch back
            cur_sid = 'new-' + str(int(time.time()))
        if cur_sid != target_sid:
            history[room_id] = cur_sid
            _save_json(SESSION_HISTORY_FILE, history)
            log.info("[%s] Session ended (switch-back): %s" % (room_id[:12], cur_sid))
            try:
                await sio.emit('message:send', {
                    'roomId': room_id,
                    'content': 'Session ended: %s' % cur_sid,
                    'msgType': 'system',
                    'metadata': json.dumps({'sessionId': cur_sid, 'action': 'session:ended'}),
                }, namespace='/agent')
            except Exception:
                pass
        else:
            # Same session — save but don't send duplicate ended
            history[room_id] = cur_sid
            _save_json(SESSION_HISTORY_FILE, history)
        # Restore the target session
        room_sessions[room_id] = target_sid
        _save_json(SESSION_MAP_FILE, room_sessions)
        _guard_reset(room_id)
        with _turn_guard:
            _room_turn.pop(room_id, None)
            _room_restart.pop(room_id, None)
        log.info("[%s] Session restored: %s" % (room_id[:12], target_sid))
        # Send restored AFTER ended (await to guarantee order)
        try:
            await sio.emit('message:send', {
                'roomId': room_id,
                'content': 'Session restored: %s' % target_sid,
                'msgType': 'system',
            }, namespace='/agent')
        except Exception:
            pass

    # ── Connect ─────────────────────────────────────────────────────────────
    try:
        await sio.connect(
            IMBOT_URL, socketio_path='/socket.io',
            transports=['websocket'],
            auth={'token': INVITE_CODE},
            namespaces=['/agent'],
            wait_timeout=30,
        )
    except Exception as e:
        log.critical("Initial connection failed: %s" % e)
        return

    log.info("Listener running. Waiting for messages...")

    # ── Watchdog ────────────────────────────────────────────────────────────
    async def watchdog():
        global last_hb_ts, shutting_down, last_rx_ts
        while not shutting_down:
            await asyncio.sleep(10)
            if shutting_down:
                continue
            now = time.time()

            if sio.connected and now - last_hb_ts >= IMBOT_HB_INTERVAL:
                last_hb_ts = now
                try:
                    await asyncio.wait_for(
                        sio.emit('heartbeat',
                                 {'timestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ')},
                                 namespace='/agent'),
                        timeout=5,
                    )
                except asyncio.TimeoutError:
                    pass
                except Exception:
                    pass

            if sio.connected:
                silence = now - last_rx_ts
                if silence > IMBOT_STALE_AFTER:
                    log.warning("No server activity for %ds — forcing reconnect" % int(silence))
                    try:
                        await sio.disconnect()
                    except Exception:
                        pass

    wd_task = asyncio.create_task(watchdog())

    try:
        await sio.wait()
    finally:
        shutting_down = True
        wd_task.cancel()
        try:
            await wd_task
        except asyncio.CancelledError:
            pass
        if sio.connected:
            await sio.disconnect()


# ── Event-loop liveness watchdog (方案C 卡死探测器) ─────────────────────────
def _dump_all_stacks(reason):
    """Log every thread's stack so a future hang leaves a usable crime scene."""
    try:
        frames = sys._current_frames()
        names = {t.ident: t.name for t in threading.enumerate()}
        parts = ["==== EVENT LOOP STALLED (%s) ====" % reason]
        for tid, frame in frames.items():
            st = "".join(traceback.format_stack(frame))
            parts.append("--- thread %s (%s) ---\n%s" % (tid, names.get(tid, '?'), st))
        log.critical("\n".join(parts))
    except Exception as e:
        try:
            log.critical("stack dump failed: %s" % e)
        except Exception:
            pass


def _start_loop_liveness_watchdog(loop):
    """Poke the event loop from a plain OS thread; hard-restart if it stops answering.

    Why a thread and not an asyncio task: the failure mode we are guarding
    against (2027-01-02: a synchronous /model handler blocked on a room lock
    that a running turn held) freezes the loop itself, so no coroutine — not
    even the existing heartbeat watchdog() — can ever run again. Only code on
    a separate OS thread can observe that, dump the stacks, and exit so
    supervisord (autorestart=true) respawns a healthy listener.
    """
    state = {'seen': time.time()}

    def _mark():
        state['seen'] = time.time()

    def _run():
        while not shutting_down:
            time.sleep(IMBOT_LIVENESS_TICK)
            if shutting_down:
                return
            before = state['seen']
            try:
                loop.call_soon_threadsafe(_mark)
            except RuntimeError:
                return          # loop already closed — shutting down normally
            deadline = time.time() + IMBOT_LIVENESS_TIMEOUT
            while time.time() < deadline and state['seen'] == before:
                time.sleep(0.5)
            if state['seen'] == before:
                _dump_all_stacks(
                    "event loop silent for %.0fs (tick=%.0fs)"
                    % (IMBOT_LIVENESS_TIMEOUT, IMBOT_LIVENESS_TICK))
                # Kill agent CLI children so they don't outlive us as orphans.
                try:
                    with _procs_guard:
                        procs = list(_running_procs.values())
                    for p in procs:
                        try:
                            p.kill()
                        except Exception:
                            pass
                except Exception:
                    pass
                log.critical("Liveness watchdog: exiting(1) for supervisor restart")
                try:
                    log.handlers and [h.flush() for h in log.handlers]
                except Exception:
                    pass
                os._exit(1)

    t = threading.Thread(target=_run, daemon=True, name='loop-liveness-watchdog')
    t.start()
    log.info("   Liveness watchdog: tick=%.0fs timeout=%.0fs (hard restart on stall)"
             % (IMBOT_LIVENESS_TICK, IMBOT_LIVENESS_TIMEOUT))
    return t


# ── Entry point ─────────────────────────────────────────────────────────────
def main():
    global shutting_down

    def graceful_shutdown():
        global shutting_down
        if shutting_down:
            return
        shutting_down = True
        log.info("Shutting down...")
        if sio:
            try:
                asyncio.run_coroutine_threadsafe(sio.disconnect(), loop)
            except Exception:
                pass
        sys.exit(0)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, graceful_shutdown)
        except NotImplementedError:
            pass

    # Watchdog from a real OS thread: survives a frozen event loop.
    _start_loop_liveness_watchdog(loop)
    log.info("im-bot Agent Listener v6 (unified backend, async)")
    log.info("   Server: %s" % IMBOT_URL)
    log.info("   Invite code: %s..." % INVITE_CODE[:8])
    log.info("   Backend: %s (%s)" % (BACKEND, AGENT_BIN))
    log.info("   Model: %s" % (IMBOT_MODEL or '(profile default)'))
    log.info("   Toolsets: %s" % (IMBOT_TOOLSETS or 'profile default'))
    hardcap = ("%ss" % IMBOT_HARD_TIMEOUT) if IMBOT_HARD_TIMEOUT > 0 else "unlimited"
    log.info("   Progress every: %ss | Hard cap: %s | Source: %s"
             % (IMBOT_TIMEOUT, hardcap, IMBOT_SOURCE))

    if not os.path.exists(AGENT_BIN):
        log.warning("Agent binary not found at %s - set IMBOT_AGENT_BIN or install hermes/openclaw" % AGENT_BIN)

    global room_sessions, room_models
    room_sessions = _load_json(SESSION_MAP_FILE, {})
    room_models = _load_json(MODEL_MAP_FILE, {})
    log.info("   Loaded %d session map(s), %d model override(s)" % (len(room_sessions), len(room_models)))

    if not INVITE_CODE or INVITE_CODE == 'YOUR_AGENT_INVITE_CODE':
        log.error("INVITE_CODE is required. Set IMBOT_URL and INVITE_CODE env vars.")
        sys.exit(1)

    try:
        loop.run_until_complete(async_main())
    except KeyboardInterrupt:
        pass
    log.info("Shutdown complete.")


if __name__ == '__main__':
    main()
