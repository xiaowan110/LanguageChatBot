"""Offline integration tests. Use the real PTB dispatcher and temporary SQLite."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from telegram import Update
from telegram.ext import Application
from telegram.request import HTTPXRequest
import bot


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.multiple(
            bot, BOT_TOKEN="123456:LOCAL_TEST_ONLY", ADMIN_IDS={90},
            DB_PATH=os.path.join(folder.name, "data.db"),
        ))
        self.calls, self.errors = [], []
        self.seq = 0
        self.enterContext(patch.object(HTTPXRequest, "do_request", self.fake_api))
        # Existing installations have a zero default for approved.
        with bot.db() as c:
            c.execute("""CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT,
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

    async def pair(self):
        await self.send(1, "/find")
        replies = await self.send(2, "🔍 开始匹配")
        self.assertEqual({u for u, t in replies if "匹配成功" in t}, {1, 2})

    async def test_new_user_registration(self):
        replies = await self.send(1, "/start")
        self.assertTrue(bot.approved(1))
        self.assertIn("注册成功", replies[0][1])
        self.assertIn("开始匹配", str(self.calls[-1][1]["reply_markup"]))
        self.assertEqual(len(replies), 1)
        before = bot.get_user(1)["joined_at"]
        await self.send(1, "/start")
        self.assertEqual(before, bot.get_user(1)["joined_at"])

    async def test_relay_is_plain_text_both_ways(self):
        await self.pair()
        self.assertEqual(await self.send(2, "你好！"), [(1, "你好！")])
        self.assertNotIn("test2", str(self.calls))
        self.assertEqual(await self.send(1, "Hi!"), [(2, "Hi!")])

    async def test_language(self):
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
        await self.send(1, "⏭ 换人")
        self.assertIn("正在等待", (await self.send(2, "/find"))[0][1])
        self.assertIn("匹配成功", (await self.send(3, "/find"))[0][1])
        await self.send(3, "❌ 结束聊天")
        self.assertEqual([uid for uid, _ in await self.send(3, "结束后")], [3])

    async def test_report_and_block(self):
        await self.pair()
        await self.send(1, "⚠️ 举报")
        with bot.db() as c:
            self.assertEqual(tuple(c.execute("SELECT reporter_id,reported_user_id FROM reports").fetchone()), (1, 2))
            self.assertEqual(tuple(c.execute("SELECT owner,target FROM blocks").fetchone()), (1, 2))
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

    async def test_fresh_database(self):
        with patch.object(bot, "DB_PATH", bot.DB_PATH + ".fresh"):
            bot.init_db()
            await self.send(42, "/start")
            self.assertTrue(bot.approved(42))
            self.assertIn("正在等待", (await self.send(42, "/find"))[0][1])

    async def test_pause_waiting_user(self):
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
            with patch.object(Application, "run_webhook") as hook:
                bot.main()
                kwargs = hook.call_args.kwargs
                self.assertEqual(kwargs["webhook_url"], "https://test.invalid/telegram-webhook")
                self.assertEqual(kwargs["port"], 15555)
                self.assertTrue(kwargs["secret_token"])
                self.assertNotIn(bot.BOT_TOKEN, str(kwargs))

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


if __name__ == "__main__":
    unittest.main()
