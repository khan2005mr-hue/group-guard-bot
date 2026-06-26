import os
import time
import signal
import logging
import collections
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import telebot
from telebot.types import ChatPermissions

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

# ── Render Health Check Server ──────────────────────────────────────────────
# Render expects a web service to bind to a port. This native server satisfies it.
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.end_headers()
        self.wfile.write(b"Group Guard Pro is Live 24/7!")
    def log_message(self, format, *args):
        return

def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

# ── Bot init ──────────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set.")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ── Permission presets ────────────────────────────────────────────────────────
ALL_PERMISSIONS = ChatPermissions(
    can_send_messages=True, can_send_media_messages=True, can_send_polls=True,
    can_send_other_messages=True, can_add_web_page_previews=True, can_change_info=False,
    can_invite_users=True, can_pin_messages=False,
)

NO_PERMISSIONS = ChatPermissions(
    can_send_messages=False, can_send_media_messages=False, can_send_polls=False,
    can_send_other_messages=False, can_add_web_page_previews=False, can_change_info=False,
    can_invite_users=False, can_pin_messages=False,
)

# ── Anti-Flood state ──────────────────────────────────────────────────────────
FLOOD_MAX_MESSAGES: int = 5
FLOOD_WINDOW: int = 5
FLOOD_MUTE_SECS: int = 5 * 60

_flood_timestamps: dict = collections.defaultdict(collections.deque)
_flood_settings: dict = {}
_flood_lock = threading.Lock()
_flood_muted: set = set()

def _flood_cfg(chat_id: int) -> tuple:
    return _flood_settings.get(chat_id, (FLOOD_MAX_MESSAGES, FLOOD_WINDOW))

# ── Warn state ────────────────────────────────────────────────────────────────
WARN_MUTE_AT: int = 2
WARN_BAN_AT: int = 3
_warns: dict = collections.defaultdict(int)
_warns_lock = threading.Lock()

def _get_warns(chat_id: int, user_id: int) -> int:
    with _warns_lock: return _warns[(chat_id, user_id)]

def _inc_warns(chat_id: int, user_id: int) -> int:
    with _warns_lock:
        _warns[(chat_id, user_id)] += 1
        return _warns[(chat_id, user_id)]

def _reset_warns(chat_id: int, user_id: int):
    with _warns_lock: _warns.pop((chat_id, user_id), None)

# ── Group Rules state ─────────────────────────────────────────────────────────
_group_rules: dict = {}
_rules_lock = threading.Lock()
DEFAULT_RULES = (
    "1. Be respectful to all members.\n"
    "2. No spam or self-promotion.\n"
    "3. No NSFW content.\n"
    "4. Stay on topic.\n"
    "5. Follow Telegram's Terms of Service."
)

def _get_rules(chat_id: int) -> str:
    with _rules_lock: return _group_rules.get(chat_id, DEFAULT_RULES)

def _set_rules(chat_id: int, text: str):
    with _rules_lock: _group_rules[chat_id] = text

# ── General helpers ───────────────────────────────────────────────────────────
def user_link(user) -> str:
    name = user.first_name or "User"
    return f'<a href="tg://user?id={user.id}">{telebot.formatting.escape_html(name)}</a>'

def is_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False

def get_target(message):
    if not message.reply_to_message: return None
    return message.reply_to_message.from_user

def deny(message, reason: str = "⛔ You don't have permission to use this command."):
    bot.reply_to(message, reason, parse_mode="HTML")

def parse_duration(text: str) -> "int | None":
    text = text.strip().lower()
    if not text: return None
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if text[-1] in units:
        try: return int(text[:-1]) * units[text[-1]]
        except ValueError: return None
    return None

def until_timestamp(seconds: int) -> int:
    return int(time.time()) + seconds

def warn_bar(current: int, total: int) -> str:
    return "▓" * min(current, total) + "░" * max(0, total - current)

def _err_reply(message, action: str, exc: Exception) -> None:
    logger.error("%s failed: %s", action, exc)
    bot.reply_to(message, f"⚠️ <b>Error:</b> Could not <b>{action}</b>.", parse_mode="HTML")

# ── Anti-Flood handler ────────────────────────────────────────────────────────
def _check_flood(message) -> None:
    if message.chat.type not in ("group", "supergroup") or not message.from_user or message.from_user.is_bot: return
    user_id, chat_id = message.from_user.id, message.chat.id
    if is_admin(chat_id, user_id): return
    max_msgs, window = _flood_cfg(chat_id)
    now = time.time()
    key = (chat_id, user_id)
    with _flood_lock:
        dq = _flood_timestamps[key]
        dq.append(now)
        while dq and now - dq[0] > window: dq.popleft()
        count = len(dq)
    if count >= max_msgs:
        if key not in _flood_muted:
            _flood_muted.add(key)
            try:
                until = until_timestamp(FLOOD_MUTE_SECS)
                bot.restrict_chat_member(chat_id, user_id, NO_PERMISSIONS, until_date=until)
                bot.send_message(chat_id, f"🚨 <b>Anti-Spam:</b> {user_link(message.from_user)} was <b>automatically muted</b> for 5 mins.", parse_mode="HTML")
            except Exception: pass
    else:
        _flood_muted.discard(key)

@bot.message_handler(func=lambda m: m.chat.type in ("group", "supergroup"), content_types=["text", "photo", "video", "audio", "voice", "document", "sticker", "animation"])
def flood_handler(message): _check_flood(message)

# ── Commands ──────────────────────────────────────────────────────────────────
@bot.message_handler(commands=["setflood"])
def cmd_setflood(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    parts = message.text.split()
    if len(parts) == 2 and parts[1].lower() == "off":
        _flood_settings[message.chat.id] = (999999, 1)
        return bot.reply_to(message, "🔓 Flood protection disabled.", parse_mode="HTML")
    if len(parts) < 3: return bot.reply_to(message, "⚠️ Usage: <code>/setflood 5 5</code>", parse_mode="HTML")
    try:
        m, w = int(parts[1]), int(parts[2])
        if m < 1 or w < 1: raise ValueError
        _flood_settings[message.chat.id] = (m, w)
        bot.reply_to(message, f"✅ Flood protection set to {m} msgs / {w}s.", parse_mode="HTML")
    except ValueError: bot.reply_to(message, "❌ Invalid values.", parse_mode="HTML")

@bot.message_handler(commands=["floodinfo"])
def cmd_floodinfo(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    m, w = _flood_cfg(message.chat.id)
    status = "🔓 Disabled" if m == 999999 else f"🔒 Active ({m} msgs / {w}s)"
    bot.reply_to(message, f"📊 <b>Flood Protection:</b> {status}", parse_mode="HTML")

@bot.message_handler(content_types=["new_chat_members"])
def welcome_new_members(message):
    for nm in message.new_chat_members:
        if nm.is_bot: continue
        try:
            raw = _get_rules(message.chat.id)
            formatted = "\n".join(f"├ {telebot.formatting.escape_html(l)}" for l in raw.splitlines())
            bot.send_message(message.chat.id, f"👋 <b>Welcome {user_link(nm)}!</b>\n\n<b>📋 Rules:</b>\n{formatted}", parse_mode="HTML")
        except Exception: pass

@bot.message_handler(commands=["warn"])
def cmd_warn(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    target = get_target(message)
    if not target: return bot.reply_to(message, "⚠️ Reply to a message to warn.", parse_mode="HTML")
    if is_admin(message.chat.id, target.id): return deny(message, "⛔ Cannot warn admin.")
    count = _inc_warns(message.chat.id, target.id)
    bar = warn_bar(count, WARN_BAN_AT)
    try:
        if count >= WARN_BAN_AT:
            _reset_warns(message.chat.id, target.id)
            bot.ban_chat_member(message.chat.id, target.id)
            bot.reply_to(message, f"🔨 {user_link(target)} banned ({count}/{WARN_BAN_AT}) [{bar}]", parse_mode="HTML")
        elif count >= WARN_MUTE_AT:
            bot.restrict_chat_member(message.chat.id, target.id, NO_PERMISSIONS)
            bot.reply_to(message, f"🔇 {user_link(target)} muted ({count}/{WARN_BAN_AT}) [{bar}]", parse_mode="HTML")
        else:
            bot.reply_to(message, f"⚠️ {user_link(target)} warned ({count}/{WARN_BAN_AT}) [{bar}]", parse_mode="HTML")
    except Exception as e: _err_reply(message, "warn", e)

@bot.message_handler(commands=["warns"])
def cmd_warns(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    target = get_target(message) or message.from_user
    count = _get_warns(message.chat.id, target.id)
    bot.reply_to(message, f"📋 {user_link(target)} has {count}/{WARN_BAN_AT} warnings.", parse_mode="HTML")

@bot.message_handler(commands=["resetwarn"])
def cmd_resetwarn(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    target = get_target(message)
    if not target: return bot.reply_to(message, "⚠️ Reply to a message.", parse_mode="HTML")
    _reset_warns(message.chat.id, target.id)
    bot.reply_to(message, f"🔄 Warnings reset for {user_link(target)}.", parse_mode="HTML")

@bot.message_handler(commands=["ban"])
def cmd_ban(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    target = get_target(message)
    if not target: return bot.reply_to(message, "⚠️ Reply to a message.", parse_mode="HTML")
    try:
        bot.ban_chat_member(message.chat.id, target.id)
        bot.reply_to(message, f"🔨 {user_link(target)} banned.", parse_mode="HTML")
    except Exception as e: _err_reply(message, "ban", e)

@bot.message_handler(commands=["mute"])
def cmd_mute(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    target = get_target(message)
    if not target: return bot.reply_to(message, "⚠️ Reply to a message.", parse_mode="HTML")
    try:
        bot.restrict_chat_member(message.chat.id, target.id, NO_PERMISSIONS)
        bot.reply_to(message, f"🔇 {user_link(target)} muted indefinitely.", parse_mode="HTML")
    except Exception as e: _err_reply(message, "mute", e)

@bot.message_handler(commands=["unmute"])
def cmd_unmute(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    target = get_target(message)
    if not target: return bot.reply_to(message, "⚠️ Reply to a message.", parse_mode="HTML")
    try:
        bot.restrict_chat_member(message.chat.id, target.id, ALL_PERMISSIONS)
        bot.reply_to(message, f"🔊 {user_link(target)} unmuted.", parse_mode="HTML")
    except Exception as e: _err_reply(message, "unmute", e)

@bot.message_handler(commands=["setrules"])
def cmd_setrules(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2: return bot.reply_to(message, "⚠️ Usage: <code>/setrules Rules text</code>", parse_mode="HTML")
    _set_rules(message.chat.id, parts[1].strip())
    bot.reply_to(message, "✅ Rules updated successfully.", parse_mode="HTML")

@bot.message_handler(commands=["rules"])
def cmd_rules(message):
    raw = _get_rules(message.chat.id)
    bot.reply_to(message, f"📋 <b>Group Rules:</b>\n\n{telebot.formatting.escape_html(raw)}", parse_mode="HTML")

@bot.message_handler(commands=["pin"])
def cmd_pin(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    if not message.reply_to_message: return bot.reply_to(message, "⚠️ Reply to a message to pin.", parse_mode="HTML")
    try:
        bot.pin_chat_message(message.chat.id, message.reply_to_message.message_id)
        bot.reply_to(message, "📌 Message pinned.", parse_mode="HTML")
    except Exception as e: _err_reply(message, "pin", e)

@bot.message_handler(commands=["announce"])
def cmd_announce(message):
    if not is_admin(message.chat.id, message.from_user.id): return deny(message)
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2: return bot.reply_to(message, "⚠️ Usage: <code>/announce text</code>", parse_mode="HTML")
    try:
        sent = bot.send_message(message.chat.id, f"📢 <b>Announcement</b>\n\n{telebot.formatting.escape_html(parts[1])}", parse_mode="HTML")
        bot.pin_chat_message(message.chat.id, sent.message_id)
        bot.delete_message(message.chat.id, message.message_id)
    except Exception as e: _err_reply(message, "announce", e)

@bot.message_handler(commands=["start", "help"])
def cmd_help(message):
    text = (
        "🛡️ <b>Group Guard Pro — Commands</b>\n\n"
        "/warn · /warns · /resetwarn — Warning System\n"
        "/ban · /mute · /unmute · /pin — Moderation\n"
        "/setrules · /rules — Manage group rules\n"
        "/announce — Send pinned group announcement\n"
        "/setflood · /floodinfo — Anti-Spam settings\n"
    )
    bot.send_message(message.chat.id, text, parse_mode="HTML")

# ── Main ──────────────────────────────────────────────────────────────────────
def _handle_sigterm(signum, frame): os._exit(0)

class GlobalExceptionHandler(telebot.ExceptionHandler):
    def handle(self, exception): return True

if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)
    
    # Start Render Health Web Server in a background thread
    threading.Thread(target=run_health_server, daemon=True).start()
    
    try: bot.remove_webhook()
    except Exception: pass
    
    bot.infinity_polling(skip_pending=True, timeout=20, long_polling_timeout=5, logger_level=logging.WARNING, exception_handler=GlobalExceptionHandler())
