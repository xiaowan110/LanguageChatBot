"""Offline integration tests. Use the real PTB dispatcher and temporary SQLite or an isolated PostgreSQL schema."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from telegram import Update
from telegram.ext import Application
from telegram.request import HTTPXRequest
import bot
import storage
import psycopg
import uuid
from migrate_sqlite import migrate


def isolated_database(case):
    url = os.getenv("TEST_PG_URL")
    if not url:
        return ""
    schema = "bot_test_" + uuid.uuid4().hex
    with psycopg.connect(url) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
    dsn = psycopg.conninfo.make_conninfo(url, options=f"-csearch_path={schema}")

    def cleanup():
        storage.pool(dsn).close()
        storage.pool.cache_clear()
        with psycopg.connect(url) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")

    case.addCleanup(cleanup)
    return dsn


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.multiple(
            bot, BOT_TOKEN="123456:LOCAL_TEST_ONLY", ADMIN_IDS={90},
            DATABASE_URL=isolated_database(self), DB_PATH=os.path.join(folder.name, "data.db"),
        ))
        self.calls, self.errors = [], []
        self.seq = 0
        self.enterContext(patch.object(HTTPXRequest, "do_request", self.fake_api))
        # Existing installations have a zero default for approved.
        with bot.db() as c:
            c.execute("""CREATE TABLE users (user_id BIGINT PRIMARY KEY, username TEXT,
                display_name TEXT, language TEXT, approved INTEGER NOT NULL DEFAULT 0,
                joined_at TEXT NOT NULL)""")
        self.app = bot.build_app()
        async def capture(update, context):
            self.errors.append(context.error)
        self.app.add_error_handler(capture)
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)

    async def fake_api(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[-1]
        params = request_data.parameters if request_data else {}
        self.calls.append((name, params))
        if name == "getMe":
            result = {"id": 777, "is_bot": True, "first_name": "Local", "username": "local_test_bot"}
        elif name in ("sendMessage", "editMessageText"):
            result = {"message_id": 42, "date": 1700000000,
                      "chat": {"id": params["chat_id"], "type": "private"},
                      "text": params["text"]}
        elif name in ("answerCallbackQuery", "setWebhook"):
            result = True
        else:
            raise AssertionError(name)
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def payload(self, uid, text, group=False, callback=None, **extra):
        self.seq += 1
        user = {"id": uid, "first_name": f"User{uid}", "username": f"test{uid}", "is_bot": False}
        msg = {"message_id": self.seq, "date": 1700000000, "from": user,
               "chat": {"id": -20 if group else uid, "type": "group" if group else "private"}}
        if text:
            msg["text"] = text
            if text.startswith("/"):
                msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        msg.update(extra)
        if callback:
            return {"update_id": self.seq, "callback_query": {
                "id": str(self.seq), "from": user, "chat_instance": "abc", "data": callback, "message": msg}}
        return {"update_id": self.seq, "message": msg}

    async def send(self, uid, text, **extra):
        self.calls.clear()
        await self.app.process_update(Update.de_json(self.payload(uid, text, **extra), self.app.bot))
        self.assertEqual(self.errors, [])
        return [(p["chat_id"], p["text"]) for name, p in self.calls if name == "sendMessage"]

    async def profile(self, uid, gender="m", prefer="any"):
        await self.send(uid, "/start")
        await self.send(uid, "我的性别", callback="gender:" + gender)
        await self.send(uid, "性别筛选", callback="prefer:" + prefer)
        self.assertEqual(bot.get_user(uid)["gender"], gender)
        self.assertEqual(bot.get_user(uid)["desired_gender"], prefer)

    async def pair(self):
        await self.profile(1, "m")
        await self.profile(2, "f")
        await self.send(1, "/find")
        replies = await self.send(2, "🔍 开始匹配")
        self.assertEqual({u for u, t in replies if "匹配成功" in t}, {1, 2})

    async def test_new_user_registration(self):
        replies = await self.send(1, "/start")
        self.assertTrue(bot.approved(1))
        self.assertIn("注册成功", replies[0][1])
        self.assertIn("gender:m", str(self.calls[-1][1]["reply_markup"]))
        self.assertIn("gender:f", str(self.calls[-1][1]["reply_markup"]))
        self.assertEqual(len(replies), 1)
        before = bot.get_user(1)["joined_at"]
        await self.send(1, "/start")
        self.assertEqual(before, bot.get_user(1)["joined_at"])

    async def test_gender_required_and_menu(self):
        for text in ("/start", "/find", "/same", "/next", "/filter", "🔍 开始匹配", "你好"):
            self.assertIn("请选择自己的性别", (await self.send(1, text))[0][1])
        await self.send(1, "选", callback="prefer:f")
        self.assertEqual(bot.get_user(1)["desired_gender"], "any")
        await self.send(1, "选", callback="gender:f")
        markup = str(self.calls[-1][1]["reply_markup"])
        for value in ("m", "f", "any"):
            self.assertIn("prefer:" + value, markup)
        await self.send(1, "选", callback="prefer:m")
        for label in ("开始匹配", "我的性别", "性别筛选"):
            self.assertIn(label, str(self.calls[-1][1]["reply_markup"]))
        bot.init_db()
        replies = await self.send(1, "/start")
        self.assertIn("我的性别 · 女", replies[0][1])
        self.assertIn("想匹配 · 男生", replies[0][1])

    async def test_old_account(self):
        with bot.db() as c:
            c.execute("INSERT INTO users (user_id,language,approved,joined_at) VALUES(6,'en',1,'old')")
        self.assertIn("请选择自己的性别", (await self.send(6, "/find"))[0][1])
        await self.profile(6, "f")
        self.assertEqual(bot.get_user(6)["language"], "en")
        self.assertEqual(bot.get_user(6)["joined_at"], "old")

    async def test_admin_list_does_not_include_gender(self):
        await self.profile(1, "f", "m")
        response = (await self.send(90, "/users"))[0][1]
        self.assertIn("User1 | ID: 1", response)
        self.assertNotIn("女", response)
        self.assertNotIn("男", response)

    async def test_matching_matrix_both_directions(self):
        import asyncio
        from itertools import product
        for a, b, x, y in product("mf", "mf", ("m","f","any"), ("m","f","any")):
            await asyncio.sleep(0)
            with self.subTest(a=a, b=b, x=x, y=y):
                await self.profile(1, a, x)
                await self.profile(2, b, y)
                await self.send(1, "/find")
                replies = await self.send(2, "/find")
                expected = (x == "any" or x == b) and (y == "any" or y == a)
                if expected:
                    self.assertEqual({i for i,t in replies if "匹配成功" in t}, {1, 2})
                else:
                    self.assertEqual(len(replies), 1)
                    self.assertIn("正在等待", replies[0][1])
                await self.send(1, "/stop")
                await self.send(2, "/stop")

    async def test_waiting_preference_changes(self):
        await self.profile(1, "m", "f")
        await self.profile(2, "m")
        await self.send(1, "/find")
        self.assertIn("正在等待", (await self.send(2, "/find"))[0][1])
        await self.send(1, "🎯 性别筛选")
        replies = await self.send(1, "修改", callback="prefer:any")
        self.assertEqual({i for i,t in replies if "匹配成功" in t}, {1, 2})

    async def test_change_during_chat_and_next(self):
        await self.pair()
        for text in ("👤 我的性别", "🎯 性别筛选", "/gender", "/filter"):
            self.assertEqual([i for i,_ in await self.send(1, text)], [1])
        await self.send(1, "修改", callback="prefer:f")
        self.assertEqual(await self.send(1, "仍在聊天"), [(2, "仍在聊天")])
        await self.send(1, "/next")
        await self.profile(3, "m")
        self.assertIn("正在等待", (await self.send(3, "/find"))[0][1])
        await self.profile(4, "f", "m")
        await self.send(3, "/stop")
        self.assertIn("匹配成功", (await self.send(4, "/find"))[0][1])
        self.assertEqual(await self.send(4, "hi"), [(1, "hi")])

    async def test_language_and_gender_both_required(self):
        for uid, gender, lang in [(1, "m", "zh"), (2, "f", "en"), (3, "m", "zh"), (4, "f", "zh")]:
            await self.profile(uid, gender, {1: "f", 3: "m"}.get(uid, "any"))
            await self.send(uid, "语言", callback="lang:" + lang)
            replies = await self.send(uid, "/same")
            if uid != 4:
                self.assertIn("正在等待", replies[0][1])
            else:
                self.assertEqual({i for i,t in replies if "匹配成功" in t}, {1, 4})

    async def test_invalid_or_disabled_choices(self):
        await self.profile(1)
        await self.send(1, "选", callback="gender:invalid")
        await self.send(1, "选", group=True, callback="gender:f")
        self.assertEqual(bot.get_user(1)["gender"], "m")
        await self.send(90, "/reject 1")
        await self.send(1, "选", callback="gender:f")
        await self.send(1, "选", callback="prefer:m")
        self.assertEqual(bot.get_user(1)["gender"], "m")
        self.assertEqual(bot.get_user(1)["desired_gender"], "any")

    async def test_relay_is_plain_text_both_ways(self):
        await self.pair()
        self.assertEqual(await self.send(2, "你好！"), [(1, "你好！")])
        self.assertNotIn("test2", str(self.calls))
        self.assertEqual(await self.send(1, "Hi!"), [(2, "Hi!")])

    async def test_language(self):
        for uid in (1, 2, 3):
            await self.profile(uid)
        self.assertIn("/language", (await self.send(1, "/same"))[0][1])
        for uid, lang in [(1, "zh"), (2, "en"), (3, "zh")]:
            await self.send(uid, "/language")
            await self.send(uid, "选择语言", callback="lang:" + lang)
            self.assertEqual(bot.get_user(uid)["language"], lang)
            await self.send(uid, "/start")
            self.assertEqual(bot.get_user(uid)["language"], lang)
        await self.send(1, "/same")
        self.assertIn("正在等待", (await self.send(2, "/find"))[0][1])
        res = await self.send(3, "🌐 同语言匹配")
        self.assertEqual({uid for uid, _ in res}, {1, 3})

    async def test_next_stop(self):
        await self.pair()
        await self.profile(3)
        await self.send(1, "⏭ 换人")
        self.assertIn("正在等待", (await self.send(2, "/find"))[0][1])
        self.assertIn("匹配成功", (await self.send(3, "/find"))[0][1])
        await self.send(3, "❌ 结束聊天")
        self.assertEqual([uid for uid, _ in await self.send(3, "结束后")], [3])

    async def test_report_and_block(self):
        await self.pair()
        await self.send(1, "⚠️ 举报")
        with bot.db() as c:
            self.assertEqual(dict(c.execute("SELECT reporter_id,reported_user_id FROM reports").fetchone()), {'reporter_id': 1, 'reported_user_id': 2})
            self.assertEqual(dict(c.execute("SELECT owner,target FROM blocks").fetchone()), {'owner': 1, 'target': 2})
        self.assertIn("被举报用户ID: 2", (await self.send(90, "/reports"))[0][1])
        await self.send(1, "/find")
        self.assertIn("正在等待", (await self.send(2, "/find"))[0][1])

    async def test_suspension(self):
        await self.pair()
        await self.send(2, "/reject 1")
        self.assertTrue(bot.approved(1))
        replies = await self.send(90, "/reject 1")
        self.assertIn(2, [uid for uid, _ in replies])
        for text in ("/start", "/find", "🔍 开始匹配", "hello"):
            self.assertIn("停用", (await self.send(1, text))[0][1])
            self.assertFalse(bot.approved(1))
        await self.send(90, "/approve 1")
        self.assertTrue(bot.approved(1))
        await self.pair()

    async def test_legacy_disabled(self):
        with bot.db() as c:
            c.execute("INSERT INTO users (user_id,joined_at) VALUES(1,'old')")
        await self.send(1, "/start")
        self.assertFalse(bot.approved(1))

    async def test_groups_do_not_register_or_relay(self):
        await self.send(8, "/start", group=True)
        await self.send(8, "hello", group=True)
        self.assertIsNone(bot.get_user(8))
        await self.pair()
        self.assertEqual(await self.send(1, "群组内容", group=True), [])

    async def test_attachment_and_forward(self):
        await self.pair()
        for text, extra in [(None, {"photo":[{"file_id":"x","file_unique_id":"y","width":10,"height":10}]}),
                            ("🚫 屏蔽", {"forward_origin":{"type":"hidden_user","sender_user_name":"A","date":1700000000}})]:
            self.assertEqual([uid for uid, _ in await self.send(1, text, **extra)], [1])
        self.assertEqual(await self.send(1, "still here"), [(2, "still here")])

    async def test_invite_first_registration_only(self):
        invite = (await self.send(1, "/invite"))[0][1]
        self.assertIn("https://t.me/local_test_bot?start=", invite)
        code = invite.split("?start=")[1]
        self.assertEqual((await self.send(1, "🎁 邀请好友"))[0][1], invite)
        for uid in [1, 2, 2]:
            await self.send(uid, "/start " + code)
        await self.send(3, "/start bogus")
        await self.send(3, "/start " + code)
        self.assertIn("已邀请 1 位", (await self.send(1, "/invite"))[0][1])
        self.assertIn("好友邀请 · 1 / 1", (await self.send(90, "/stats"))[0][1])

    async def test_campaign_permissions(self):
        for cmd in ("/stats", "/promo 树洞群"):
            self.assertIn("仅管理员", (await self.send(11, cmd))[0][1])
        self.assertIn("用法", (await self.send(90, "/promo"))[0][1])
        campaign = (await self.send(90, "/promo 树洞群"))[0][1].split("?start=")[1]
        await self.send(42, "/start " + campaign)
        self.assertIn("树洞群 · 1 / 1", (await self.send(90, "/stats"))[0][1])
        self.assertIn(campaign, (await self.send(90, "/promo 树洞群"))[0][1])

    async def test_online_and_expiry(self):
        with patch("growth.now", return_value=10000):
            await self.profile(1)
            await self.send(1, "/find")
            self.assertIn("活跃 2 人 · 排队 1 人", (await self.send(2, "/online"))[0][1])
        with patch("growth.now", return_value=10301):
            self.assertIn("活跃 1 人 · 排队 1 人", (await self.send(2, "🟢 活跃人数"))[0][1])
        with patch("growth.now", return_value=13601):
            await self.profile(2)
            self.assertIn("正在等待", (await self.send(2, "/find"))[0][1])
            await self.send(2, "/stop")
            self.assertIn("排队 0 人", (await self.send(2, "/online"))[0][1])

    async def test_restart_notification_and_stats(self):
        await self.profile(1)
        await self.send(1, "/find")
        await self.send(1, "/find")
        self.app = bot.build_app()
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        await self.profile(2)
        replies = await self.send(2, "/find")
        self.assertEqual({u for u,t in replies if "🔔 匹配成功" in t and "今日话题" in t}, {1,2})
        stats = (await self.send(90, "/stats"))[0][1]
        self.assertIn("100.0%（2/2）", stats)
        self.assertIn("今日配成 1 对", stats)
        self.assertIn("聊天中 1 对", stats)
        for cmd in ("/topic","💬 每日话题","🎁 邀请好友","🟢 活跃人数"):
            self.assertEqual([u for u,t in await self.send(2, cmd)], [2])

    async def test_day_rollover(self):
        from datetime import date
        with patch("growth.day",return_value=date(2026,12,12)):
            await self.profile(1)
            await self.send(1, "/find")
            first = await self.send(1, "/topic")
        with patch("growth.day",return_value=date(2026,12,13)):
            self.assertNotEqual(first, await self.send(1, "/topic"))
            await self.profile(2)
            await self.send(2, "/find")
            self.assertIn("100.0%（1/1）", (await self.send(90,"/stats"))[0][1])

    async def test_unreachable_waiter(self):
        from telegram.error import Forbidden
        from telegram.ext import ExtBot
        await self.profile(1)
        await self.profile(2)
        await self.send(1, "/find")
        original = ExtBot.send_message
        async def unavailable(instance,*args,**kwargs):
            if args and args[0] == 1:
                raise Forbidden("unreachable")
            return await original(instance,*args,**kwargs)
        with patch.object(ExtBot, "send_message", unavailable):
            self.assertIn("正在等待", (await self.send(2, "/find"))[0][1])
        self.assertIn("0.0%（0/2）", (await self.send(90,"/stats"))[0][1])
        await self.profile(3)
        self.assertEqual({u for u,t in await self.send(3,"/find")}, {2,3})

    async def test_restart(self):
        uid = 8100001234
        await self.profile(uid, "f", "m")
        await self.send(uid, "选", callback="lang:en")
        before = dict(bot.get_user(uid))
        self.assertEqual(before["language"], "en")
        if bot.DATABASE_URL:
            storage.pool(bot.DATABASE_URL).close()
            storage.pool.cache_clear()
        self.app = bot.build_app()
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        reply = (await self.send(uid, "/start"))[0][1]
        self.assertNotIn("注册成功", reply)
        self.assertIn("想匹配 · 男生", reply)
        self.assertEqual(dict(bot.get_user(uid)), before)

    async def test_fresh_database(self):
        with patch.object(bot, "DB_PATH", bot.DB_PATH + ".fresh"):
            bot.init_db()
            await self.profile(42)
            self.assertTrue(bot.approved(42))
            self.assertIn("正在等待", (await self.send(42, "/find"))[0][1])

    async def test_pause_waiting_user(self):
        await self.profile(1)
        await self.profile(2)
        await self.send(1, "/find")
        await self.send(90, "/reject 1")
        await self.send(90, "/approve 1")
        self.assertIn("正在等待", (await self.send(2, "/find"))[0][1])

    async def test_forwarded_admin_command_ignored(self):
        await self.send(1, "/start")
        await self.send(90, "/reject 1", forward_origin={
            "type":"hidden_user", "sender_user_name":"A", "date":1700000000})
        self.assertTrue(bot.approved(1))

    async def test_render_config(self):
        with patch.dict(os.environ, RENDER="true", PORT="15555", RENDER_EXTERNAL_URL="https://test.invalid/"):
            with patch.object(bot, "DATABASE_URL", "configured"), patch.object(
                bot, "build_app", return_value=self.app
            ), patch.object(Application, "run_webhook") as hook:
                bot.main()
                kwargs = hook.call_args.kwargs
                self.assertEqual(kwargs["webhook_url"], "https://test.invalid/telegram-webhook")
                self.assertEqual(kwargs["port"], 15555)
                self.assertTrue(kwargs["secret_token"])
                self.assertNotIn(bot.BOT_TOKEN, str(kwargs))

    async def test_render_requires_durable_storage(self):
        with patch.dict(os.environ, RENDER="true"), patch.object(bot, "DATABASE_URL", ""):
            with self.assertRaisesRegex(SystemExit, "DATABASE_URL"):
                bot.main()

    async def test_local_webhook(self):
        import asyncio
        import socket
        import httpx
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        updater = self.app.updater
        await updater.start_webhook(listen="127.0.0.1", port=port, url_path="telegram-webhook",
                                    webhook_url="https://test.invalid/telegram-webhook", secret_token="test_secret")
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                url = f"http://127.0.0.1:{port}/telegram-webhook"
                data = self.payload(5, "/start")
                self.assertEqual((await client.post(url, json=data)).status_code, 403)
                response = await client.post(url, json=data, headers={"X-Telegram-Bot-Api-Secret-Token":"test_secret"})
                self.assertEqual(response.status_code, 200)
                update = await asyncio.wait_for(self.app.update_queue.get(), 2)
                await self.app.process_update(update)
                self.app.update_queue.task_done()
                self.assertTrue(bot.approved(5))
                self.assertEqual(self.errors, [])
        finally:
            await updater.stop()



@unittest.skipUnless(os.getenv("TEST_PG_URL"), "Requires disposable PostgreSQL")
class ImportTests(unittest.TestCase):
    def test_import(self):
        url = isolated_database(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "copy.db")
        with storage.database("", path) as src:
            storage.initialize(src)
            src.execute("INSERT INTO users (user_id, approved, joined_at, gender, desired_gender) VALUES (8100001234,0,'old','m','f')")
            src.execute("INSERT INTO blocks VALUES (8100001234,2)")
            src.execute("INSERT INTO reports (id,reporter_id,details,created_at) VALUES (7,8100001234,'test','old')")
        self.assertEqual(migrate(path, url), {"users":1, "blocks":1, "reports":1})
        with self.assertRaisesRegex(ValueError, "already"):
            migrate(path, url)
        with storage.database(url, None) as dest:
            storage.initialize(dest)
            user = dest.execute("SELECT * FROM users").fetchone()
            self.assertEqual((user["approved"], user["gender"], user["desired_gender"]), (0, "m", "f"))
            self.assertEqual(dest.execute("SELECT owner FROM blocks").fetchone()["owner"], 8100001234)
            self.assertEqual(dest.execute("INSERT INTO reports (reporter_id,details,created_at) VALUES (2,'next','now') RETURNING id").fetchone()["id"], 8)


if __name__ == "__main__":
    unittest.main()
