"""Private invite codes, activity counters and resumable matching."""
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

CST = timezone(timedelta(hours=8))
TTL = 3600
TOPICS = (
    "如果明天突然多出一天假，你会怎么安排？",
    "最近哪件小事让你觉得今天还不错？",
    "如果只能推荐家乡的一道菜，你选什么？",
    "有没有一首歌，前奏一响就能把你带回某个夏天？",
    "小时候想做的事，现在还有机会试试吗？",
    "最近看过什么值得二刷的电影？",
    "如果可以瞬间学会一项技能，你选哪一项？",
    "你最喜欢一天中的哪个时刻？",
    "如果开一家小店，你会卖什么？",
    "最近发现了什么好用又便宜的小东西？",
    "哪款游戏让你玩得最久？",
    "这周最想给自己什么奖励？",
    "哪一句鼓励让你一直记到现在？",
    "你喜欢提前做旅行攻略，还是到了再说？",
    "如果能和一本书里的人物吃顿饭，你选谁？",
    "你最拿手的一道夜宵是什么？",
    "你最近一次笑出声是因为什么？",
    "如果给今天起个电影名，会叫什么？",
    "你更喜欢海边、山里，还是热闹的街头？",
    "最近有什么事让你改变了看法？",
    "有没有一种爱好，你很想试却一直没开始？",
    "下雨天你最想做什么？",
    "你会给未来一年的自己写一句什么话？",
    "哪种味道最容易让你想到小时候？",
    "最近拍的照片里，你最喜欢哪张？用一句话形容一下。",
    "假如可以穿越到过去看一场演出，你想看哪场？",
    "你心目中最舒服的周末是什么样的？",
    "最想和朋友一起完成哪件事？",
    "如果可以养一只虚构的宠物，它会是什么样？",
    "你最喜欢哪种天气，为什么？",
    "有什么是你现在比一年前做得更好的？",
)


def day():
    return datetime.now(CST).date()


def topic():
    return "💬 今日话题｜" + TOPICS[day().toordinal() % len(TOPICS)]


def now():
    return int(time.time())


def setup(c):
    for ddl in (
        """CREATE TABLE IF NOT EXISTS promo_links (
           code TEXT PRIMARY KEY, inviter BIGINT UNIQUE, channel TEXT UNIQUE)""",
        """CREATE TABLE IF NOT EXISTS referrals (
           uid BIGINT PRIMARY KEY, code TEXT NOT NULL REFERENCES promo_links(code))""",
        "CREATE INDEX IF NOT EXISTS referrals_code ON referrals(code)",
        "CREATE TABLE IF NOT EXISTS presence (uid BIGINT PRIMARY KEY, seen BIGINT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS recent_presence ON presence(seen)",
        """CREATE TABLE IF NOT EXISTS waitlist (
           uid BIGINT PRIMARY KEY, same_lang INTEGER NOT NULL, since BIGINT NOT NULL,
           requested TEXT NOT NULL, avoid BIGINT)""",
        """CREATE TABLE IF NOT EXISTS daily_matches (
           day_key TEXT PRIMARY KEY, attempts BIGINT DEFAULT 0,
           successes BIGINT DEFAULT 0, pairs BIGINT DEFAULT 0)""",
    ):
        c.execute(ddl)


def record_source(c, uid, text):
    m = re.fullmatch(r"/start(?:@\w+)?\s+([a-zA-Z0-9_-]{1,64})", text or "")
    if m:
        c.execute("""INSERT INTO referrals(uid,code)
            SELECT ?,code FROM promo_links WHERE code=? AND (inviter IS NULL OR inviter<>?)
            ON CONFLICT(uid) DO NOTHING""", (uid, m[1], uid))


def touch(db, uid):
    with db() as c:
        c.execute("""INSERT INTO presence(uid, seen) VALUES (?,?)
            ON CONFLICT(uid) DO UPDATE SET seen=excluded.seen""", (uid, now()))


def count(c, sql, args=()):
    return c.execute("SELECT count(*) AS n FROM " + sql, args).fetchone()["n"]


def online(c):
    return ("近 5 分钟活跃 " + str(count(c, "presence p JOIN users u ON p.uid=u.user_id "
            "WHERE p.seen>=? AND u.approved=1", (now()-300,))) + " 人 · 排队 " +
            str(count(c, "waitlist WHERE since>?", (now()-TTL,))) + " 人")


def link(c, uid=None, channel=None):
    if (uid is None) == (channel is None):
        raise ValueError("Expected one link owner")
    c.execute("""INSERT INTO promo_links(code,inviter,channel) VALUES (?,?,?)
        ON CONFLICT DO NOTHING""", (secrets.token_urlsafe(15), uid, channel))
    return c.execute("SELECT code FROM promo_links WHERE inviter=? OR channel=?",
                     (uid, channel)).fetchone()["code"]


def dashboard(c, chatting):
    today = day()
    start = datetime.combine(today, datetime.min.time(), CST)
    since = start.astimezone(timezone.utc).isoformat()
    row = c.execute("SELECT * FROM daily_matches WHERE day_key=?", (str(today),)).fetchone()
    attempts, hits, pairs = (row[k] for k in ("attempts","successes","pairs")) if row else (0,0,0)
    rate = f"{hits/attempts:.1%}" if attempts else "暂无请求"
    total = count(c, "users")
    new = count(c, "users WHERE joined_at>=?", (since,))
    active = count(c, "presence WHERE seen>=?", (int(start.timestamp()),))
    lines = [f"📊 {today} · 北京时间", f"累计注册 {total} 人 · 今日新增 {new} 人",
             f"今日活跃 {active} 人 · 聊天中 {chatting} 对", online(c),
             f"今日配成 {pairs} 对 · 请求成功率 {rate}（{hits}/{attempts}）",
             "成功率按发起日统计，含仍在等待的请求。", "", "首次注册来源 · 今日 / 累计"]
    rows = c.execute("""SELECT COALESCE(l.channel,
           CASE WHEN l.inviter IS NULL THEN '直接或未知' ELSE '好友邀请' END) AS src,
           SUM(CASE WHEN u.joined_at>=? THEN 1 ELSE 0 END) AS fresh, COUNT(*) AS total
           FROM users u LEFT JOIN referrals r ON u.user_id=r.uid
           LEFT JOIN promo_links l ON r.code=l.code GROUP BY 1 ORDER BY 2 DESC,3 DESC""", (since,))
    lines.extend(f"{r['src']} · {r['fresh']} / {r['total']}" for r in rows)
    return lines + ["", "/promo 渠道名 生成或查看链接"]


def bump(c, date, attempts=0, successes=0, pairs=0):
    c.execute("""INSERT INTO daily_matches(day_key,attempts,successes,pairs) VALUES(?,?,?,?)
        ON CONFLICT(day_key) DO UPDATE SET attempts=daily_matches.attempts+excluded.attempts,
        successes=daily_matches.successes+excluded.successes, pairs=daily_matches.pairs+excluded.pairs""",
        (date,attempts,successes,pairs))


def queue(c, uid, same, avoid):
    c.execute("DELETE FROM waitlist WHERE since<=?", (now()-TTL,))
    request = c.execute("SELECT requested FROM waitlist WHERE uid=?", (uid,)).fetchone()
    date = request["requested"] if request else str(day())
    if not request:
        bump(c,date,attempts=1)
    c.execute("""INSERT INTO waitlist(uid,same_lang,since,requested,avoid) VALUES(?,?,?,?,?)
        ON CONFLICT(uid) DO UPDATE SET same_lang=excluded.same_lang,since=excluded.since,
        avoid=excluded.avoid""", (uid,int(same),now(),date,avoid))
    rows = c.execute("""SELECT u.*,w.same_lang,w.requested FROM waitlist w
        JOIN users u ON w.uid=u.user_id WHERE w.uid<>? AND (w.avoid IS NULL OR w.avoid<>?)
        AND NOT EXISTS(SELECT 1 FROM blocks b WHERE
        (b.owner=w.uid AND b.target=?) OR (b.owner=? AND b.target=w.uid))""",
        (uid,uid,uid,uid)).fetchall()
    return date,rows


def commands(db, is_admin, partners, send_lines):
    async def invite(update, ctx):
        uid = update.effective_user.id
        with db() as c:
            code = link(c,uid=uid)
            n = count(c, "referrals WHERE code=?", (code,))
        url = f"https://t.me/{ctx.bot.username}?start={code}"
        share = "https://t.me/share/url?" + urlencode({"url":url,"text":"来试试匿名聊天，免费筛选匹配。"})
        await update.message.reply_text(f"🎁 已邀请 {n} 位新用户注册。仅统计首次注册。\n{url}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("分享给好友",url=share)]]),
            disable_web_page_preview=True)

    async def activity(update, ctx):
        with db() as c:
            text = online(c)
        await update.message.reply_text(text + "（含自己）\n按机器人内互动估算，排队者可能已离开页面。")

    async def icebreaker(update, ctx):
        await update.message.reply_text(topic() + "\n仅你可见，想聊就发给对方吧。")

    async def stats(update, ctx):
        if not is_admin(update.effective_user.id):
            return await update.message.reply_text("此命令仅管理员可用。")
        with db() as c:
            lines = dashboard(c,len(partners)//2)
        await send_lines(update.message, lines)

    async def promo(update, ctx):
        if not is_admin(update.effective_user.id):
            return await update.message.reply_text("此命令仅管理员可用。")
        name = " ".join(ctx.args).strip()
        if not re.fullmatch(r"[\w -]{1,32}",name) or name in ("好友邀请","直接或未知"):
            return await update.message.reply_text("用法：/promo 树洞群（1–32 个字，可用空格、数字、下划线和短横线）")
        with db() as c:
            code = link(c,channel=name)
            n = count(c,"referrals WHERE code=?", (code,))
        await update.message.reply_text(f"📣 {name} · 累计新增 {n} 人\nhttps://t.me/{ctx.bot.username}?start={code}",
                                        disable_web_page_preview=True)
    return dict(invite=invite, online=activity, topic=icebreaker, stats=stats, promo=promo)
