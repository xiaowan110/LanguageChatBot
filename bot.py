import hashlib
import hmac
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes,
    ApplicationHandlerStop, MessageHandler, filters
)

from anonymous import install, keyboard, ask_gender, profile_summary

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
DB_PATH = os.getenv("DB_PATH", "language_chat.db")

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.CRITICAL)
logging.getLogger("httpcore").setLevel(logging.CRITICAL)

LANGUAGES = {
    "zh": "中文",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
    "es": "Español",
    "fr": "Français",
    "de": "Deutsch",
}

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()

def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                display_name TEXT,
                language TEXT,
                approved INTEGER NOT NULL DEFAULT 1,
                joined_at TEXT NOT NULL
            )
        """)
        # Keep existing profiles and moderation data on upgrades.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        if "gender" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN gender TEXT")
        if "desired_gender" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN desired_gender TEXT NOT NULL DEFAULT 'any'")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reporter_id INTEGER NOT NULL,
                reported_user_id INTEGER,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open'
            )
        """)

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

def get_user(user_id: int):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()

def approved(user_id: int) -> bool:
    row = get_user(user_id)
    return bool(row and row["approved"])

async def register_private(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Run before private message handlers. Never reset an existing suspension."""
    user = update.effective_user
    if not user or user.is_bot:
        raise ApplicationHandlerStop
    if update.message.forward_origin or update.message.via_bot:
        await update.message.reply_text("只支持自己输入的文字，请勿发送转发消息或附件。")
        raise ApplicationHandlerStop
    row = get_user(user.id)
    if row is None or (row["username"], row["display_name"]) != (user.username, user.full_name):
        # Specify approved explicitly because older databases default to 0.
        with db() as conn:
            conn.execute("""
                INSERT INTO users (user_id, username, display_name, approved, joined_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username=excluded.username,
                    display_name=excluded.display_name
            """, (user.id, user.username, user.full_name, datetime.now(timezone.utc).isoformat()))
        row = get_user(user.id)
    if not row["approved"] and not is_admin(user.id):
        await update.message.reply_text(
            f"此账号已停用。如需恢复，请联系管理员。你的 ID 为 {user.id}。"
        )
        raise ApplicationHandlerStop


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    profile = get_user(update.effective_user.id)
    if not profile["gender"]:
        await ask_gender(update.message, "注册成功！")
        return
    text = (
        profile_summary(profile) + "\n"
        "点击「🔍 开始匹配」找人，或先用 /language 选语言，再点「🌐 同语言匹配」。\n"
        "仅支持文字。对方看不到你的账号。聊天并非端到端加密，请勿发送个人信息。"
    )
    if is_admin(update.effective_user.id):
        text += (
            "\n\n管理员命令\n/users 查看成员\n/reject 用户ID 暂停账号"
            "\n/approve 用户ID 恢复账号\n/reports 查看举报"
        )
    await update.message.reply_text(text, reply_markup=keyboard)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start 注册或查看设置\n/menu 显示菜单\n"
        "/gender 设置我的性别\n/filter 按性别筛选\n"
        "/find 随机匹配\n/language 选择语言\n/same 同语言匹配\n"
        "/next 换人\n/stop 结束聊天或取消等待\n/block 屏蔽对方\n"
        "/reportpartner 举报并屏蔽对方\n/report 问题描述 提交反馈\n"
        "只发送自己输入的文字，不要透露个人信息。",
        reply_markup=keyboard,
    )


async def language_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not approved(update.effective_user.id) and not is_admin(update.effective_user.id):
        await update.message.reply_text("账号不可用，请私聊发送 /start 查看状态。")
        return
    keyboard = [
        [InlineKeyboardButton(label, callback_data=f"lang:{code}")]
        for code, label in LANGUAGES.items()
    ]
    await update.message.reply_text(
        "请选择你希望使用的交流语言：",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def language_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.message or query.message.chat.type != "private":
        await query.answer("请私聊机器人。")
        return
    await query.answer()
    code = query.data.split(":", 1)[1]
    if code not in LANGUAGES:
        await query.edit_message_text("无效的语言选项，请重新使用 /language。")
        return
    user_id = query.from_user.id
    if not approved(user_id) and not is_admin(user_id):
        await query.edit_message_text("账号不可用，请私聊发送 /start 查看状态。")
        return
    with db() as conn:
        conn.execute("UPDATE users SET language=? WHERE user_id=?", (code, user_id))
    await query.edit_message_text(f"语言已设置为{LANGUAGES[code]}。点击「🌐 同语言匹配」或发送 /same。")

async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    details = " ".join(context.args).strip()
    if not details:
        await update.message.reply_text(
            "请在命令后写明问题，例如：\n/report 群内有人发布广告\n"
            "请勿在举报内容中公开他人的敏感个人信息。"
        )
        return
    with db() as conn:
        conn.execute(
            "INSERT INTO reports (reporter_id, details, created_at) VALUES (?, ?, ?)",
            (user.id, details[:1000], datetime.now(timezone.utc).isoformat())
        )
    await update.message.reply_text("举报已提交给管理员，谢谢你帮助维护社区。")

async def send_lines(message, lines):
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) > 3500 and chunk:
            await message.reply_text(chunk)
            chunk = ""
        chunk += ("\n" if chunk else "") + line
    if chunk:
        await message.reply_text(chunk)


async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("此命令仅管理员可用。")
        return
    with db() as conn:
        rows = conn.execute(
            "SELECT user_id, username, display_name, language, approved "
            "FROM users ORDER BY joined_at DESC LIMIT 50"
        ).fetchall()
    if not rows:
        await update.message.reply_text("目前还没有成员记录。")
        return
    lines = []
    for row in rows:
        status = "正常" if row["approved"] or is_admin(row["user_id"]) else "已停用"
        lang = LANGUAGES.get(row["language"], "未选择")
        name = " ".join((row["display_name"] or row["username"] or "未命名").split())[:128]
        lines.append(f"{name} | ID: {row['user_id']} | {lang} | {status}")
    await send_lines(update.message, lines)

async def approve_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("此命令仅管理员可用。")
        return
    if (len(context.args) != 1 or len(context.args[0]) > 18
            or not context.args[0].isdecimal()):
        await update.message.reply_text("用法：/approve 用户ID")
        return
    target_id = int(context.args[0])
    with db() as conn:
        cur = conn.execute("UPDATE users SET approved=1 WHERE user_id=?", (target_id,))
    if cur.rowcount:
        await update.message.reply_text(f"已恢复用户 {target_id}。")
        try:
            await context.bot.send_message(
                target_id, "账号已恢复，可以直接开始匹配。", reply_markup=keyboard
            )
        except TelegramError:
            pass
    else:
        await update.message.reply_text("没有找到这个用户。请先让对方私聊机器人发送 /start。")

async def reject_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("此命令仅管理员可用。")
        return
    if (len(context.args) != 1 or len(context.args[0]) > 18
            or not context.args[0].isdecimal()):
        await update.message.reply_text("用法：/reject 用户ID")
        return
    target_id = int(context.args[0])
    if is_admin(target_id):
        await update.message.reply_text("不能暂停管理员账号。")
        return
    with db() as conn:
        cur = conn.execute("UPDATE users SET approved=0 WHERE user_id=?", (target_id,))
    if cur.rowcount:
        await context.bot_data["leave_chat"](context, target_id)
    await update.message.reply_text(
        f"已暂停用户 {target_id} 的机器人功能。" if cur.rowcount else "没有找到这个用户。"
    )

async def reports_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("此命令仅管理员可用。")
        return
    with db() as conn:
        rows = conn.execute(
            "SELECT id, reporter_id, details, created_at FROM reports "
            "WHERE status='open' ORDER BY id DESC LIMIT 20"
        ).fetchall()
    if not rows:
        await update.message.reply_text("目前没有未处理举报。")
        return
    lines = [
        f"#{r['id']} | 举报人 {r['reporter_id']} | {r['details']}"
        for r in rows
    ]
    await send_lines(update.message, lines)

async def group_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or message.chat.type == "private":
        return
    if not approved(user.id) and not is_admin(user.id):
        try:
            await message.reply_text("请私聊机器人发送 /start 注册或查看账号状态。")
        except TelegramError:
            pass

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled bot error: %s", type(context.error).__name__)

def build_app():
    if not BOT_TOKEN:
        raise SystemExit("缺少 BOT_TOKEN。请在环境变量中填写机器人 Token。")
    if not ADMIN_IDS:
        raise SystemExit("ADMIN_IDS 必须包含至少一个 Telegram 数字 ID。")
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE, register_private
    ), group=-1)
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("help", help_cmd, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("language", language_cmd, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(CallbackQueryHandler(language_callback, pattern=r"^lang:"))
    app.add_handler(CommandHandler("report", report_cmd, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("users", users_cmd, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("approve", approve_cmd, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("reject", reject_cmd, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("reports", reports_cmd, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.bot_data["leave_chat"] = install(app, db, get_user, is_admin)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND, group_guard))
    app.add_error_handler(error_handler)
    return app


def main():
    app = build_app()
    log.info("LanguageChatBot auto-registration enabled")
    updates = ["message", "callback_query"]
    external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if external_url:
        if not external_url.startswith("https://"):
            raise SystemExit("RENDER_EXTERNAL_URL 必须是 HTTPS 地址。")
        secret = hmac.new(
            BOT_TOKEN.encode(), b"language-chat-webhook-v1", hashlib.sha256
        ).hexdigest()
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.getenv("PORT", "10000")),
            url_path="telegram-webhook",
            webhook_url=external_url + "/telegram-webhook",
            secret_token=secret,
            allowed_updates=updates,
            drop_pending_updates=False,
        )
    elif os.getenv("RENDER") == "true":
        raise SystemExit("Render 缺少 RENDER_EXTERNAL_URL。请选择 Web Service。")
    else:
        app.run_polling(allowed_updates=updates)

if __name__ == "__main__":
    main()
