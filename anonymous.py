import growth
import random
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters
from telegram.error import TelegramError

keyboard = ReplyKeyboardMarkup(
    [["🔍 开始匹配", "🌐 同语言匹配"], ["👤 我的性别", "🎯 性别筛选"],
     ["⏭ 换人", "❌ 结束聊天"], ["🚫 屏蔽", "⚠️ 举报"],
     ["💬 每日话题", "🟢 活跃人数", "🎁 邀请好友"]],
    resize_keyboard=True
)

GENDERS = {"m": "男", "f": "女"}
PREFERENCES = {"any": "不限", "m": "男生", "f": "女生"}


def choices(key, options):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(label, callback_data=f"{key}:{code}")
        for code, label in options.items()
    ]])


def profile_summary(row):
    return (f"我的性别 · {GENDERS.get(row['gender'], '未填写')}\n"
            f"想匹配 · {PREFERENCES[row['desired_gender']]}")


def compatible(a, b):
    return (a["desired_gender"] in ("any", b["gender"])
            and b["desired_gender"] in ("any", a["gender"]))


async def ask_gender(msg, intro=""):
    await msg.reply_text(
        intro + "请选择自己的性别。\n性别由本人填写，可随时修改。对方可能通过筛选推断你填写的性别。",
        reply_markup=choices("gender", GENDERS),
    )


def install(app, db, get_user, is_admin, send_lines):
    partners = {}
    last = {}
    avoid = {}

    def allowed(row):
        return row is not None and (row["approved"] or is_admin(row["user_id"]))

    extra = growth.commands(db, is_admin, partners, send_lines)

    def dequeue(uid):
        with db() as conn:
            conn.execute("DELETE FROM waitlist WHERE uid=?", (uid,))

    async def tell(ctx, uid, message):
        try:
            await ctx.bot.send_message(uid, message)
            return True
        except TelegramError:
            return False

    async def leave(ctx, uid):
        dequeue(uid)
        other = partners.pop(uid, None)
        if other is not None:
            partners.pop(other, None)
            last[uid] = other
            last[other] = uid
            await tell(ctx, other, "对方已结束聊天。点击开始匹配寻找新伙伴。")
        return other

    async def menu(update, ctx):
        msg = update.effective_message
        row = get_user(update.effective_user.id)
        if row["gender"] not in GENDERS:
            await ask_gender(msg)
            return
        with db() as conn:
            live = growth.online(conn)
        await msg.reply_text(
            live + "\n" + profile_summary(row) + "\n点「🔍 开始匹配」找人，或先用 /language 选语言再同语言匹配。"
            "\n仅支持文字。聊天并非端到端加密，请勿发送个人信息。", reply_markup=keyboard
        )

    async def gender_cmd(update, ctx):
        await ask_gender(update.effective_message)

    async def filter_cmd(update, ctx):
        row = get_user(update.effective_user.id)
        if row["gender"] not in GENDERS:
            await ask_gender(update.effective_message)
            return
        await update.effective_message.reply_text(
            profile_summary(row) + "\n你想匹配谁？只有双方偏好都符合时才会配对。",
            reply_markup=choices("prefer", PREFERENCES),
        )

    async def save_choice(update, ctx):
        query = update.callback_query
        uid = query.from_user.id
        if (not query.message or query.message.chat.type != "private"
                or query.message.chat.id != uid):
            await query.answer("请在私聊中设置。")
            return
        row = get_user(uid)
        if not allowed(row):
            await query.answer("请先发送 /start 查看账号状态。", show_alert=True)
            return
        growth.touch(db, uid)
        key, value = query.data.split(":", 1)
        own = key == "gender"
        if value not in (GENDERS if own else PREFERENCES):
            await query.answer("选项无效，请重新打开菜单。")
            return
        if not own and row["gender"] not in GENDERS:
            await query.answer()
            await ask_gender(query.message)
            return
        await query.answer()
        with db() as conn:
            if own:
                conn.execute("UPDATE users SET gender=? WHERE user_id=?", (value, uid))
            else:
                conn.execute("UPDATE users SET desired_gender=? WHERE user_id=?", (value, uid))
        if own and not row["gender"]:
            await query.edit_message_text(
                f"我的性别 · {GENDERS[value]}\n你想匹配谁？\n双方偏好都符合时才会配对。",
                reply_markup=choices("prefer", PREFERENCES),
            )
            return
        saved = "我的性别已设为" + GENDERS[value] if own else "匹配偏好已设为" + PREFERENCES[value]
        if uid in partners:
            saved += "。下次匹配生效，当前聊天不受影响"
        await query.edit_message_text(saved + "。")
        with db() as conn:
            entry = conn.execute("SELECT same_lang FROM waitlist WHERE uid=? AND since>?",
                                 (uid, growth.now()-growth.TTL)).fetchone()
        if entry:
            await match(update, ctx, bool(entry["same_lang"]))
        elif uid not in partners:
            await menu(update, ctx)

    async def match(update, ctx, same=False):
        uid = update.effective_user.id
        msg = update.effective_message
        me = get_user(uid)
        if not allowed(me):
            await msg.reply_text("账号不可用，请发送 /start 查看状态。")
            return
        if uid in partners:
            await msg.reply_text("你正在聊天，先结束或换人。")
            return
        if me["gender"] not in GENDERS:
            await ask_gender(msg)
            return
        lang = me["language"]
        if same and not lang:
            await msg.reply_text("请先使用 /language 选择语言。")
            return
        with db() as conn:
            requested, rows = growth.queue(conn, uid, same, avoid.get(uid))
        random.shuffle(rows)
        notice = "🔔 匹配成功！现在可以发送文字。\n" + growth.topic()
        for candidate in rows:
            other = candidate["user_id"]
            if not allowed(candidate) or candidate["gender"] not in GENDERS:
                continue
            if not compatible(me, candidate) or avoid.get(uid) == other:
                continue
            if (same or candidate["same_lang"]) and (not lang or candidate["language"] != lang):
                continue
            # Claim both queue entries before notifying either side. A restart
            # must never match a previously notified user with a stranger.
            with db() as conn:
                taken = conn.execute("DELETE FROM waitlist WHERE uid=? AND since>?",
                                     (other, growth.now()-growth.TTL))
                if not taken.rowcount:
                    continue
                conn.execute("DELETE FROM waitlist WHERE uid=?", (uid,))
            if not await tell(ctx, other, notice):
                with db() as conn:
                    conn.execute("""INSERT INTO waitlist(uid,same_lang,since,requested,avoid)
                        VALUES(?,?,?,?,?) ON CONFLICT(uid) DO NOTHING""",
                        (uid,int(same),growth.now(),requested,avoid.get(uid)))
                continue
            if not await tell(ctx, uid, notice):
                await tell(ctx, other, "匹配中断，请重新匹配。")
                return
            avoid.pop(uid, None)
            avoid.pop(other, None)
            partners[uid] = other
            partners[other] = uid
            with db() as conn:
                growth.bump(conn, requested, successes=1)
                growth.bump(conn, candidate["requested"], successes=1)
                growth.bump(conn, str(growth.day()), pairs=1)
            return
        target = PREFERENCES[me["desired_gender"]]
        await msg.reply_text(f"正在等待聊天伙伴（性别 · {target}）。可以离开页面，匹配成功会发消息提醒。"
                             "排队有效期 1 小时，发送 /stop 可取消。", reply_markup=keyboard)

    async def find(update, ctx):
        avoid.pop(update.effective_user.id, None)
        await match(update, ctx)

    async def same_lang(update, ctx):
        avoid.pop(update.effective_user.id, None)
        await match(update, ctx, True)

    async def stop(update, ctx):
        await leave(ctx, update.effective_user.id)
        await update.effective_message.reply_text("已结束聊天或取消等待。", reply_markup=keyboard)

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
            conn.execute("INSERT INTO blocks (owner,target) VALUES (?,?) ON CONFLICT(owner,target) DO NOTHING", (uid, other))
        await leave(ctx, uid)
        await update.effective_message.reply_text("已屏蔽，不再匹配该用户。")

    async def report_partner(update, ctx):
        uid = update.effective_user.id
        other = partners.get(uid, last.get(uid))
        if other is None:
            await update.effective_message.reply_text("没有可举报的聊天对象。")
            return
        with db() as conn:
            conn.execute("INSERT INTO reports (reporter_id,reported_user_id,details,created_at) VALUES (?,?,?,?)",
                         (uid, other, f"匿名聊天对象举报 | 被举报用户ID: {other}", datetime.now(timezone.utc).isoformat()))
        await block(update, ctx)
        await update.effective_message.reply_text("举报已提交管理员。")

    actions = {"👤 我的性别": gender_cmd, "🎯 性别筛选": filter_cmd,
               "🔍 开始匹配": find, "🌐 同语言匹配": same_lang, "⏭ 换人": next_person,
               "❌ 结束聊天": stop, "🚫 屏蔽": block, "⚠️ 举报": report_partner}

    actions.update({"🎁 邀请好友": extra["invite"], "🟢 活跃人数": extra["online"],
                    "💬 每日话题": extra["topic"]})
    for command, handler in extra.items():
        app.add_handler(CommandHandler(command, handler,
                        filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))

    async def relay(update, ctx):
        uid = update.effective_user.id
        msg = update.effective_message
        if not msg.text or msg.contact:
            await msg.reply_text("只支持自己输入的文字，请勿发送转发消息或附件。")
            return
        if msg.text in actions:
            await actions[msg.text](update, ctx)
            return
        other = partners.get(uid)
        if not allowed(get_user(uid)) or (other is not None and not allowed(get_user(other))):
            await leave(ctx, uid)
            await msg.reply_text("聊天权限不可用。")
            return
        if other is None:
            await menu(update, ctx)
        elif not await tell(ctx, other, msg.text):
            await leave(ctx, uid)
            await msg.reply_text("消息未送达，聊天已结束。")

    app.add_handler(CallbackQueryHandler(save_choice, pattern=r"^(gender|prefer):"))
    for command, handler in [("gender", gender_cmd), ("filter", filter_cmd),
                             ("menu", menu), ("find", find), ("same", same_lang),
                             ("next", next_person), ("stop", stop), ("block", block),
                             ("reportpartner", report_partner)]:
        app.add_handler(CommandHandler(command, handler, filters=filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE & ~filters.COMMAND, relay
    ))
    return leave
