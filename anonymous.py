import random
from datetime import datetime, timezone

from telegram import ReplyKeyboardMarkup
from telegram.ext import CommandHandler, MessageHandler, filters
from telegram.error import TelegramError

def install(app, db, approved, is_admin):
    waiting = {}
    partners = {}
    last = {}
    avoid = {}

    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS blocks (owner INTEGER, target INTEGER, PRIMARY KEY(owner,target))")

    def allowed(uid):
        return is_admin(uid) or approved(uid)

    def language(uid):
        with db() as conn:
            row = conn.execute("SELECT language FROM users WHERE user_id=?", (uid,)).fetchone()
        return row[0] if row else None

    def blocked(a, b):
        with db() as conn:
            return conn.execute("SELECT 1 FROM blocks WHERE (owner=? AND target=?) OR (owner=? AND target=?)", (a,b,b,a)).fetchone() is not None

    async def tell(ctx, uid, message):
        try:
            await ctx.bot.send_message(uid, message)
            return True
        except TelegramError:
            return False

    async def leave(ctx, uid):
        waiting.pop(uid, None)
        other = partners.pop(uid, None)
        if other is not None:
            partners.pop(other, None)
            last[uid] = other
            last[other] = uid
            await tell(ctx, other, "对方已结束聊天。点击开始匹配寻找新伙伴。")
        return other

    keyboard = ReplyKeyboardMarkup(
        [["🔍 开始匹配", "🌐 同语言匹配"],
         ["⏭ 换人", "❌ 结束聊天"],
         ["🚫 屏蔽", "⚠️ 举报"]],
        resize_keyboard=True
    )

    async def menu(update, ctx):
        await update.effective_message.reply_text(
            "匿名聊天菜单。仅支持文字。不要分享个人信息。对方看不到你的账号，但机器人服务并非端到端加密。",
            reply_markup=keyboard
        )

    async def match(update, ctx, same=False):
        uid = update.effective_user.id
        msg = update.effective_message
        if not allowed(uid):
            await msg.reply_text("请先发送 /start 并等待审核。")
            return
        if uid in partners:
            await msg.reply_text("你正在聊天，先结束或换人。")
            return
        lang = language(uid)
        if same and not lang:
            await msg.reply_text("请先使用 /language 选择语言。")
            return

        waiting.pop(uid, None)
        candidates = []

        for other, same_other in list(waiting.items()):
            if not allowed(other):
                waiting.pop(other, None)
                continue
            if other == uid or blocked(uid, other):
                continue
            if avoid.get(uid) == other or avoid.get(other) == uid:
                continue
            if (same or same_other) and (not lang or language(other) != lang):
                continue
            candidates.append(other)

        random.shuffle(candidates)

        for other in candidates:
            waiting.pop(other, None)
            if await tell(ctx, other, "匹配成功！现在可以发送文字。"):
                if await tell(ctx, uid, "匹配成功！现在可以发送文字。"):
                    avoid.pop(uid, None)
                    avoid.pop(other, None)
                    partners[uid] = other
                    partners[other] = uid
                    return
                await tell(ctx, other, "匹配中断，请重新匹配。")
                return

        waiting[uid] = same
        await msg.reply_text("正在等待聊天伙伴，点击结束聊天可取消。")

    async def find(update, ctx):
        avoid.pop(update.effective_user.id, None)
        await match(update, ctx)

    async def same_lang(update, ctx):
        avoid.pop(update.effective_user.id, None)
        await match(update, ctx, True)

    async def stop(update, ctx):
        await leave(ctx, update.effective_user.id)
        await update.effective_message.reply_text(
            "已结束聊天或取消等待。",
            reply_markup=keyboard
        )

    async def next_person(update, ctx):
        uid = update.effective_user.id
        other = await leave(ctx, uid)
        if other is not None:
            avoid[uid] = other
        await match(update, ctx)

    async def block(update, ctx):
        uid = update.effective_user.id
        other = partners.get(uid, last.get(uid))
        if other is None:
            await update.effective_message.reply_text("没有可屏蔽的对象。")
            return

        with db() as conn:
            conn.execute("INSERT OR IGNORE INTO blocks VALUES (?,?)", (uid, other))

        await leave(ctx, uid)
        await update.effective_message.reply_text("已屏蔽，不再匹配该用户。")

    async def report_partner(update, ctx):
        uid = update.effective_user.id
        other = partners.get(uid, last.get(uid))
        if other is None:
            await update.effective_message.reply_text("没有可举报的聊天对象。")
            return

        with db() as conn:
            conn.execute(
                "INSERT INTO reports (reporter_id,reported_user_id,details,created_at) VALUES (?,?,?,?)",
                (uid, other,
                 f"匿名聊天对象举报 | 被举报用户ID: {other}",
                 datetime.now(timezone.utc).isoformat())
            )

        await block(update, ctx)
        await update.effective_message.reply_text("举报已提交管理员。")

    actions = {
        "🔍 开始匹配": find,
        "🌐 同语言匹配": same_lang,
        "⏭ 换人": next_person,
        "❌ 结束聊天": stop,
        "🚫 屏蔽": block,
        "⚠️ 举报": report_partner
    }

    async def relay(update, ctx):
        uid = update.effective_user.id
        msg = update.effective_message

        if msg.text in actions:
            await actions[msg.text](update, ctx)
            return

        other = partners.get(uid)

        if not allowed(uid) or (other is not None and not allowed(other)):
            await leave(ctx, uid)
            await msg.reply_text("聊天权限不可用。")
            return

        if other is None:
            await msg.reply_text("请使用 /menu 开始匹配。")

        elif not msg.text or msg.forward_origin or msg.contact:
            await msg.reply_text("仅支持自己输入的文字，不支持转发或附件。")

        elif not await tell(ctx, other, msg.text):
            await leave(ctx, uid)
            await msg.reply_text("消息未送达，聊天已结束。")

    for command, handler in [
        ("menu", menu),
        ("find", find),
        ("same", same_lang),
        ("next", next_person),
        ("stop", stop),
        ("block", block),
        ("reportpartner", report_partner)
    ]:
        app.add_handler(
            CommandHandler(command, handler, filters=filters.ChatType.PRIVATE)
        )

    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, relay)
    )
