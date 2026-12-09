import hashlib
import hmac
import logging
import os
import sqlite3
from datetime import datetime, timezone

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes,
    MessageHandler, filters
)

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

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                display_name TEXT,
                language TEXT,
                approved INTEGER NOT NULL DEFAULT 0,
                joined_at TEXT NOT NULL
            )
        """)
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

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    with db() as conn:
        conn.execute("""
            INSERT INTO users (user_id, username, display_name, joined_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                display_name=excluded.display_name
        """, (
            user.id, user.username, user.full_name,
            datetime.now(timezone.utc).isoformat()
        ))

    if is_admin(user.id):
        await update.message.reply_text(
            "欢迎，管理员！\n\n"
            "命令：\n"
            "/users 查看成员\n"
            "/approve 用户ID 批准成员\n"
            "/reject 用户ID 拒绝/暂停成员\n"
            "/reports 查看未处理举报"
        )
    elif approved(user.id):
        await update.message.reply_text(
            "欢迎回来！你已通过审核。\n"
            "使用 /language 选择交流语言，使用 /help 查看帮助。"
        )
    else:
        await update.message.reply_text(
            "你好！欢迎来到语言交流社区。\n"
            "你的申请已记录，请等待管理员审核。审核通过后即可参与群组交流。\n\n"
            "隐私提醒：不要在公开群组分享密码、验证码、住址或其他个人敏感信息。"
        )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "使用说明：\n"
        "/start 开始或查看审核状态\n"
        "/language 选择你的交流语言\n"
        "/report 说明需要管理员处理的问题\n"
        "/help 查看帮助\n\n"
        "请保持友善，不骚扰他人，也不要发布个人敏感信息。"
    )

async def language_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not approved(update.effective_user.id) and not is_admin(update.effective_user.id):
        await update.message.reply_text("你还没有通过管理员审核。")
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
    await query.answer()
    code = query.data.split(":", 1)[1]
    if code not in LANGUAGES:
        await query.edit_message_text("无效的语言选项，请重新使用 /language。")
        return
    user_id = query.from_user.id
    if not approved(user_id) and not is_admin(user_id):
        await query.edit_message_text("你还没有通过管理员审核。")
        return
    with db() as conn:
        conn.execute("UPDATE users SET language=? WHERE user_id=?", (code, user_id))
    await query.edit_message_text(f"语言已设置为：{LANGUAGES[code]}")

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
        status = "已批准" if row["approved"] else "待审核"
        lang = LANGUAGES.get(row["language"], "未选择")
        name = row["display_name"] or row["username"] or "未命名"
        lines.append(f"{name} | ID: {row['user_id']} | {lang} | {status}")
    await update.message.reply_text("\n".join(lines))

async def approve_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("此命令仅管理员可用。")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("用法：/approve 用户ID")
        return
    target_id = int(context.args[0])
    with db() as conn:
        cur = conn.execute("UPDATE users SET approved=1 WHERE user_id=?", (target_id,))
    if cur.rowcount:
        await update.message.reply_text(f"已批准用户 {target_id}。")
        try:
            await context.bot.send_message(
                target_id, "你的社区申请已通过！使用 /language 选择交流语言。"
            )
        except Exception:
            pass
    else:
        await update.message.reply_text("没有找到这个用户。请先让对方私聊机器人发送 /start。")

async def reject_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("此命令仅管理员可用。")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("用法：/reject 用户ID")
        return
    target_id = int(context.args[0])
    with db() as conn:
        cur = conn.execute("UPDATE users SET approved=0 WHERE user_id=?", (target_id,))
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
    await update.message.reply_text("\n\n".join(lines))

async def group_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or message.chat.type == "private":
        return
    if not approved(user.id) and not is_admin(user.id):
        try:
            await message.reply_text("请先私聊机器人发送 /start，并等待管理员审核。")
        except Exception:
            pass

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled bot error: %s", type(context.error).__name__)

def main():
    if not BOT_TOKEN:
        raise SystemExit("缺少 BOT_TOKEN。请在环境变量中填写机器人 Token。")
    if not ADMIN_IDS:
        raise SystemExit("ADMIN_IDS 必须包含至少一个 Telegram 数字 ID。")
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("help", help_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("language", language_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(language_callback, pattern=r"^lang:"))
    app.add_handler(CommandHandler("report", report_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("users", users_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("approve", approve_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("reject", reject_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("reports", reports_cmd, filters=filters.ChatType.PRIVATE))
        from anonymous import install
    install(app, db, approved, is_admin)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, group_guard))
    app.add_error_handler(error_handler)
    log.info("LanguageChatBot is starting...")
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
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
        )
    elif os.getenv("RENDER") == "true":
        raise SystemExit("Render 缺少 RENDER_EXTERNAL_URL。请选择 Web Service。")
    else:
        app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
