import json
import os
import sys
import time
import unittest

import aiosqlite

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from common.opcodes import Opcodes
from common.proto_tcp import MobileProto
from common.proto_web import WebProto
from common.sqlite import SQLitePoolCompat
from common.tools import Tools
from oneme.controller import OnemeController
from oneme.delayed import DelayedMessagesScheduler
from oneme.processors.history import HistoryProcessors
from oneme.processors.messages import MessagesProcessors
from oneme.processors.search import SearchProcessors

EXPECTED_MESSAGE_KEYS = {
    "id",
    "cid",
    "chatId",
    "time",
    "type",
    "sender",
    "text",
    "attaches",
    "elements",
    "reactionInfo",
    "link",
}


class _FakeTcpWriter:
    def __init__(self):
        self.packets = []
        self.proto = MobileProto()

    def write(self, data: bytes):
        self.packets.append(self.proto.unpack_packet(data))

    async def drain(self):
        return None


class _FakeWebSocket:
    def __init__(self):
        self.packets = []
        self.proto = WebProto()

    async def send(self, data: str):
        self.packets.append(self.proto.unpack_packet(data))


class ScheduledMessagesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.raw_db = await aiosqlite.connect(":memory:", isolation_level=None)
        self.raw_db.row_factory = aiosqlite.Row
        self.db_pool = SQLitePoolCompat(self.raw_db)
        self.tools = Tools()
        self.opcodes = Opcodes()
        self.controller = OnemeController()

        with open(os.path.join(REPO_ROOT, "tables.sql"), "r", encoding="utf-8") as f:
            schema_sql = f.read()
        await self.raw_db.executescript(schema_sql)

        self.sender_id = 1001
        self.peer_id = 2002
        self.outsider_id = 3003
        self.dialog_id = self.sender_id ^ self.peer_id

        async with self.db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "INSERT INTO chats (id, owner, type) VALUES (%s, %s, %s)",
                    (self.dialog_id, self.sender_id, "DIALOG"),
                )
                await cursor.execute(
                    "INSERT INTO chat_participants (chat_id, user_id) VALUES (%s, %s)",
                    (self.dialog_id, self.sender_id),
                )
                await cursor.execute(
                    "INSERT INTO chat_participants (chat_id, user_id) VALUES (%s, %s)",
                    (self.dialog_id, self.peer_id),
                )

        self.events = []

        async def record_event(target, event_data):
            self.events.append((target, event_data))

        self.send_event = record_event
        self.msg_mobile = MessagesProcessors(
            db_pool=self.db_pool, send_event=self.send_event, type="socket"
        )
        self.msg_web = MessagesProcessors(
            db_pool=self.db_pool, send_event=self.send_event, type="web"
        )
        self.hist_mobile = HistoryProcessors(
            db_pool=self.db_pool, send_event=self.send_event, type="socket"
        )
        self.hist_web = HistoryProcessors(
            db_pool=self.db_pool, send_event=self.send_event, type="web"
        )
        self.search_mobile = SearchProcessors(
            db_pool=self.db_pool, send_event=self.send_event, type="socket"
        )
        self.scheduler = DelayedMessagesScheduler(
            db_pool=self.db_pool, send_event=self.send_event
        )

    async def asyncTearDown(self):
        await self.raw_db.close()

    async def test_schema_and_ensure_table_idempotent(self):
        await self.tools.ensure_delayed_messages_table(self.db_pool)
        await self.tools.ensure_delayed_messages_table(self.db_pool)

        async with self.db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='delayed_messages'"
                )
                row = await cursor.fetchone()
        self.assertIsNotNone(row)

    async def test_schedule_message_dialog_and_saved_mobile_and_web(self):
        future_ms = int(time.time() * 1000) + 60_000
        tcp_writer = _FakeTcpWriter()
        web_writer = _FakeWebSocket()

        await self.msg_mobile.msg_send(
            {
                "chatId": self.dialog_id,
                "notify": False,
                "message": {
                    "text": "Привет из будущего",
                    "cid": 111,
                    "elements": [{"type": "STRONG", "from": 0, "length": 6}],
                    "attaches": [{"_type": "PHOTO", "photoToken": "tok-1"}],
                    "link": {"type": "REPLY", "messageId": 42, "chatId": self.dialog_id},
                    "delayedAttributes": {
                        "timeToFire": future_ms,
                        "notifySender": False,
                    },
                },
            },
            seq=10,
            writer=tcp_writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )

        self.assertEqual(len(tcp_writer.packets), 1)
        pkt = tcp_writer.packets[0]
        self.assertEqual(pkt["cmd"], MobileProto.CMD_OK)
        self.assertEqual(pkt["opcode"], self.opcodes.MSG_SEND)
        msg = pkt["payload"]["message"]
        self.assertTrue(EXPECTED_MESSAGE_KEYS.issubset(msg.keys()))
        self.assertIsInstance(msg["id"], int)
        self.assertEqual(msg["chatId"], self.dialog_id)
        self.assertEqual(
            msg["delayedAttributes"],
            {"timeToFire": future_ms, "notifySender": False},
        )
        self.assertEqual(msg["link"]["type"], "REPLY")

        # Только sender получил msg_delayed, получатель не уведомлялся, regular messages пуста
        self.assertEqual(len(self.events), 1)
        target, event_data = self.events[0]
        self.assertEqual(target, self.sender_id)
        self.assertEqual(event_data["eventType"], "msg_delayed")
        self.assertEqual(event_data["chatId"], self.dialog_id)
        self.assertGreater(event_data["lastDelayedUpdateTime"], 0)
        self.assertNotIn("writer", event_data)

        async with self.db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute("SELECT COUNT(*) AS cnt FROM messages")
                self.assertEqual((await cursor.fetchone())["cnt"], 0)

        # Web клиент в Избранное (chatId=0) -> строковый ID
        self.events.clear()
        await self.msg_web.msg_send(
            {
                "chatId": 0,
                "message": {
                    "text": "Заметка на потом",
                    "cid": 222,
                    "delayedAttributes": {"timeToFire": future_ms + 5000},
                },
            },
            seq=11,
            writer=web_writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )

        self.assertEqual(len(web_writer.packets), 1)
        web_pkt = web_writer.packets[0]
        self.assertEqual(web_pkt["cmd"], WebProto.CMD_OK)
        self.assertEqual(web_pkt["payload"]["chatId"], 0)
        self.assertIsInstance(web_pkt["payload"]["message"]["id"], str)
        self.assertEqual(web_pkt["payload"]["message"]["chatId"], 0)
        self.assertTrue(web_pkt["payload"]["message"]["delayedAttributes"]["notifySender"])
        self.assertEqual(self.events[0][0], self.sender_id)
        self.assertEqual(self.events[0][1]["chatId"], 0)

    async def test_rejects_past_time_unauthorized_and_limit(self):
        past_ms = int(time.time() * 1000) - 5000
        writer = _FakeTcpWriter()

        await self.msg_mobile.msg_send(
            {
                "chatId": self.dialog_id,
                "message": {
                    "text": "В прошлое",
                    "delayedAttributes": {"timeToFire": past_ms},
                },
            },
            seq=1,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        self.assertEqual(writer.packets[-1]["cmd"], MobileProto.CMD_ERR)
        self.assertEqual(writer.packets[-1]["payload"]["error"], "error.delayed.time.invalid")

        future_ms = int(time.time() * 1000) + 60_000
        await self.msg_mobile.msg_send(
            {
                "chatId": self.dialog_id,
                "message": {
                    "text": "Чужой чат",
                    "delayedAttributes": {"timeToFire": future_ms},
                },
            },
            seq=2,
            writer=writer,
            senderId=self.outsider_id,
            db_pool=self.db_pool,
        )
        self.assertEqual(writer.packets[-1]["cmd"], MobileProto.CMD_ERR)
        self.assertEqual(writer.packets[-1]["payload"]["error"], "chat.not.access")

        orig_limit = self.msg_mobile.MAX_DELAYED_PER_CHAT
        self.msg_mobile.MAX_DELAYED_PER_CHAT = 2
        try:
            for i in range(3):
                await self.msg_mobile.msg_send(
                    {
                        "chatId": self.dialog_id,
                        "message": {
                            "text": f"msg {i}",
                            "delayedAttributes": {"timeToFire": future_ms + i * 1000},
                        },
                    },
                    seq=10 + i,
                    writer=writer,
                    senderId=self.sender_id,
                    db_pool=self.db_pool,
                )
            self.assertEqual(writer.packets[-3]["cmd"], MobileProto.CMD_OK)
            self.assertEqual(writer.packets[-2]["cmd"], MobileProto.CMD_OK)
            self.assertEqual(writer.packets[-1]["cmd"], MobileProto.CMD_ERR)
            self.assertEqual(writer.packets[-1]["payload"]["error"], "error.delayed.limit")
        finally:
            self.msg_mobile.MAX_DELAYED_PER_CHAT = orig_limit

    async def test_chat_history_delayed_vs_regular_and_sender_isolation(self):
        now_ms = int(time.time() * 1000)
        t1 = now_ms + 30_000
        t2 = now_ms + 90_000
        writer = _FakeTcpWriter()

        # Обычное сообщение
        await self.msg_mobile.msg_send(
            {"chatId": self.dialog_id, "message": {"text": "Обычное", "cid": 1}},
            seq=1,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        # Два отложенных в обратном порядке
        for idx, (text, ts) in enumerate([("Позже", t2), ("Раньше", t1)]):
            await self.msg_mobile.msg_send(
                {
                    "chatId": self.dialog_id,
                    "message": {
                        "text": text,
                        "cid": 10 + idx,
                        "elements": [{"type": "ITALIC", "from": 0, "length": 3}],
                        "attaches": [{"_type": "FILE", "fileId": idx + 1}],
                        "link": {"type": "REPLY", "messageId": 99},
                        "delayedAttributes": {"timeToFire": ts},
                    },
                },
                seq=2 + idx,
                writer=writer,
                senderId=self.sender_id,
                db_pool=self.db_pool,
            )

        horizon_ms = now_ms + 10 * 365 * 24 * 60 * 60 * 1000
        # backward как в Komet
        await self.hist_mobile.chat_history(
            {
                "chatId": self.dialog_id,
                "from": horizon_ms,
                "backward": 150,
                "forward": 0,
                "itemType": "DELAYED",
                "getMessages": True,
                "getChat": False,
            },
            seq=10,
            writer=writer,
            senderId=self.sender_id,
        )
        delayed_msgs = writer.packets[-1]["payload"]["messages"]
        self.assertEqual([m["text"] for m in delayed_msgs], ["Раньше", "Позже"])
        self.assertEqual(delayed_msgs[0]["elements"][0]["type"], "ITALIC")
        self.assertEqual(delayed_msgs[0]["attaches"][0]["_type"], "FILE")
        self.assertEqual(delayed_msgs[0]["link"]["type"], "REPLY")

        # forward от 0 (web клиент -> строковый ID)
        web_writer = _FakeWebSocket()
        await self.hist_web.chat_history(
            {
                "chatId": self.dialog_id,
                "from": 0,
                "backward": 0,
                "forward": 10,
                "itemType": "DELAYED",
            },
            seq=11,
            writer=web_writer,
            senderId=self.sender_id,
        )
        self.assertEqual(web_writer.packets[-1]["seq"], 11)
        web_delayed = web_writer.packets[-1]["payload"]["messages"]
        self.assertEqual([m["text"] for m in web_delayed], ["Раньше", "Позже"])
        self.assertIsInstance(web_delayed[0]["id"], str)

        # Получатель не видит чужие отложенные
        await self.hist_mobile.chat_history(
            {"chatId": self.dialog_id, "from": horizon_ms, "backward": 50, "itemType": "DELAYED"},
            seq=12,
            writer=writer,
            senderId=self.peer_id,
        )
        self.assertEqual(writer.packets[-1]["payload"]["messages"], [])

        # Обычная история не содержит отложенных
        await self.hist_mobile.chat_history(
            {"chatId": self.dialog_id, "from": horizon_ms, "backward": 50},
            seq=13,
            writer=writer,
            senderId=self.sender_id,
        )
        regular_msgs = writer.packets[-1]["payload"]["messages"]
        self.assertEqual([m["text"] for m in regular_msgs], ["Обычное"])

    async def test_generate_chats_and_chat_info_delayed_update_time(self):
        chats_before = await self.tools.generate_chats(
            [self.dialog_id], self.db_pool, self.sender_id
        )
        by_id_before = {c["id"]: c for c in chats_before}
        self.assertEqual(by_id_before[self.dialog_id]["lastDelayedUpdateTime"], 0)
        self.assertEqual(by_id_before[0]["lastDelayedUpdateTime"], 0)

        future_ms = int(time.time() * 1000) + 60_000
        writer = _FakeTcpWriter()
        await self.msg_mobile.msg_send(
            {
                "chatId": self.dialog_id,
                "message": {"text": "d1", "delayedAttributes": {"timeToFire": future_ms}},
            },
            seq=1,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        await self.msg_mobile.msg_send(
            {
                "chatId": 0,
                "message": {"text": "fav", "delayedAttributes": {"timeToFire": future_ms}},
            },
            seq=2,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )

        chats_after = await self.tools.generate_chats(
            [self.dialog_id], self.db_pool, self.sender_id
        )
        by_id_after = {c["id"]: c for c in chats_after}
        self.assertGreater(by_id_after[self.dialog_id]["lastDelayedUpdateTime"], 0)
        self.assertGreater(by_id_after[0]["lastDelayedUpdateTime"], 0)

        await self.search_mobile.chat_info(
            {"chatIds": [self.dialog_id, 0]}, seq=3, writer=writer, senderId=self.sender_id
        )
        info_by_id = {c["id"]: c for c in writer.packets[-1]["payload"]["chats"]}
        self.assertGreater(info_by_id[self.dialog_id]["lastDelayedUpdateTime"], 0)
        self.assertGreater(info_by_id[0]["lastDelayedUpdateTime"], 0)

    async def test_msg_edit_delayed_and_regular(self):
        future_ms = int(time.time() * 1000) + 60_000
        new_future_ms = future_ms + 120_000
        writer = _FakeTcpWriter()

        await self.msg_mobile.msg_send(
            {
                "chatId": self.dialog_id,
                "message": {
                    "text": "Старый",
                    "attaches": [{"_type": "PHOTO", "photoToken": "keep-me"}],
                    "elements": [],
                    "delayedAttributes": {"timeToFire": future_ms, "notifySender": True},
                },
            },
            seq=1,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        delayed_id = writer.packets[-1]["payload"]["message"]["id"]
        self.events.clear()

        # Перенос без attachments сохраняет существующие вложения
        await self.msg_mobile.msg_edit(
            {
                "chatId": self.dialog_id,
                "messageId": delayed_id,
                "text": "Новый",
                "elements": [{"type": "STRONG", "from": 0, "length": 5}],
                "delayedAttributes": {"timeToFire": new_future_ms, "notifySender": False},
            },
            seq=2,
            writer=writer,
            senderId=self.sender_id,
        )
        edited = writer.packets[-1]["payload"]["message"]
        self.assertEqual(writer.packets[-1]["cmd"], MobileProto.CMD_OK)
        self.assertEqual(edited["text"], "Новый")
        self.assertEqual(edited["elements"], [{"type": "STRONG", "from": 0, "length": 5}])
        self.assertEqual(edited["attaches"], [{"_type": "PHOTO", "photoToken": "keep-me"}])
        self.assertEqual(
            edited["delayedAttributes"],
            {"timeToFire": new_future_ms, "notifySender": False},
        )
        self.assertEqual(self.events[-1][1]["eventType"], "msg_delayed")

        # Ошибка при переносе в прошлое
        await self.msg_mobile.msg_edit(
            {
                "chatId": self.dialog_id,
                "messageId": delayed_id,
                "delayedAttributes": {"timeToFire": int(time.time() * 1000) - 1000},
            },
            seq=3,
            writer=writer,
            senderId=self.sender_id,
        )
        self.assertEqual(writer.packets[-1]["payload"]["error"], "error.delayed.time.invalid")

        # Чужой пользователь получает message.not.found
        await self.msg_mobile.msg_edit(
            {
                "chatId": self.dialog_id,
                "messageId": delayed_id,
                "text": "Взлом",
                "delayedAttributes": {"timeToFire": new_future_ms + 5000},
            },
            seq=4,
            writer=writer,
            senderId=self.peer_id,
        )
        self.assertEqual(writer.packets[-1]["payload"]["error"], "message.not.found")

        # Обычное сообщение можно отредактировать
        await self.msg_mobile.msg_send(
            {"chatId": self.dialog_id, "message": {"text": "Черновик", "cid": 7}},
            seq=5,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        reg_id = writer.packets[-1]["payload"]["message"]["id"]
        self.events.clear()

        await self.msg_mobile.msg_edit(
            {"chatId": self.dialog_id, "messageId": reg_id, "text": "Исправлено"},
            seq=6,
            writer=writer,
            senderId=self.sender_id,
        )
        reg_edited = writer.packets[-1]["payload"]["message"]
        self.assertEqual(reg_edited["text"], "Исправлено")
        self.assertEqual(reg_edited["status"], "EDITED")
        self.assertEqual(self.events[0][1]["eventType"], "new_msg")
        self.assertFalse(self.events[0][1]["notify"])

    async def test_msg_delete_delayed_and_regular(self):
        future_ms = int(time.time() * 1000) + 60_000
        writer = _FakeTcpWriter()

        ids = []
        for i in range(2):
            await self.msg_mobile.msg_send(
                {
                    "chatId": self.dialog_id,
                    "message": {
                        "text": f"del {i}",
                        "delayedAttributes": {"timeToFire": future_ms + i * 1000},
                    },
                },
                seq=i + 1,
                writer=writer,
                senderId=self.sender_id,
                db_pool=self.db_pool,
            )
            ids.append(writer.packets[-1]["payload"]["message"]["id"])

        self.events.clear()
        await self.msg_mobile.msg_delete(
            {
                "chatId": self.dialog_id,
                "messageIds": [ids[0]],
                "forMe": False,
                "itemType": "DELAYED",
            },
            seq=10,
            writer=writer,
            senderId=self.sender_id,
        )
        self.assertEqual(writer.packets[-1]["payload"]["messageIds"], [ids[0]])
        self.assertGreater(self.events[-1][1]["lastDelayedUpdateTime"], 0)

        self.events.clear()
        await self.msg_mobile.msg_delete(
            {
                "chatId": self.dialog_id,
                "messageIds": [ids[1]],
                "forMe": False,
                "itemType": "DELAYED",
            },
            seq=11,
            writer=writer,
            senderId=self.sender_id,
        )
        self.assertEqual(self.events[-1][1]["eventType"], "msg_delayed")
        self.assertEqual(self.events[-1][1]["lastDelayedUpdateTime"], 0)

        # Удаление обычного сообщения
        await self.msg_mobile.msg_send(
            {"chatId": self.dialog_id, "message": {"text": "bye", "cid": 99}},
            seq=12,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        reg_id = writer.packets[-1]["payload"]["message"]["id"]
        self.events.clear()
        await self.msg_mobile.msg_delete(
            {"chatId": self.dialog_id, "messageIds": [reg_id], "itemType": "REGULAR"},
            seq=13,
            writer=writer,
            senderId=self.sender_id,
        )
        self.assertEqual(writer.packets[-1]["payload"]["messageIds"], [reg_id])
        self.assertTrue(any(ev["eventType"] == "msg_delete" for _, ev in self.events))

    async def test_scheduler_fires_due_messages_cross_platform_and_no_double_fire(self):
        now_ms = int(time.time() * 1000)
        due_time = now_ms + 500
        future_time = now_ms + 120_000
        writer = _FakeTcpWriter()

        await self.msg_mobile.msg_send(
            {
                "chatId": self.dialog_id,
                "notify": False,
                "message": {
                    "text": "Пора!",
                    "cid": 500,
                    "delayedAttributes": {"timeToFire": due_time, "notifySender": False},
                },
            },
            seq=1,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        await self.msg_mobile.msg_send(
            {
                "chatId": self.dialog_id,
                "message": {
                    "text": "Ещё рано",
                    "cid": 501,
                    "delayedAttributes": {"timeToFire": future_time},
                },
            },
            seq=2,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        self.events.clear()

        # До наступления ничего не отправляется
        fired_early = await self.scheduler.process_due_messages(now_ms=now_ms)
        self.assertEqual(fired_early, 0)
        self.assertEqual(self.events, [])

        # Наступило первое
        fired = await self.scheduler.process_due_messages(now_ms=due_time)
        self.assertEqual(fired, 1)

        new_msg_events = [(t, e) for t, e in self.events if e["eventType"] == "new_msg"]
        delayed_events = [(t, e) for t, e in self.events if e["eventType"] == "msg_delayed"]
        self.assertEqual(len(new_msg_events), 2)
        self.assertEqual({t for t, _ in new_msg_events}, {self.sender_id, self.peer_id})
        for _, ev in new_msg_events:
            self.assertFalse(ev["notify"])
            self.assertNotIn("delayedAttributes", ev["message"])
            self.assertTrue(EXPECTED_MESSAGE_KEYS.issubset(ev["message"].keys()))
        self.assertEqual(len(delayed_events), 1)
        self.assertGreater(delayed_events[0][1]["lastDelayedUpdateTime"], 0)

        # Проверяем форматирование контроллером для TCP (int) и WS (str)
        tcp_client_writer = _FakeTcpWriter()
        web_client_writer = _FakeWebSocket()
        sample_event = new_msg_events[0][1]
        await self.controller.event(
            self.peer_id, {"writer": tcp_client_writer, "type": "socket"}, sample_event
        )
        await self.controller.event(
            self.peer_id, {"writer": web_client_writer, "type": "web"}, sample_event
        )
        self.assertIsInstance(tcp_client_writer.packets[0]["payload"]["message"]["id"], int)
        self.assertIsInstance(tcp_client_writer.packets[0]["payload"]["prevMessageId"], int)
        self.assertIsInstance(web_client_writer.packets[0]["payload"]["message"]["id"], str)
        self.assertIsInstance(web_client_writer.packets[0]["payload"]["prevMessageId"], str)

        await self.controller.event(
            self.sender_id, {"writer": tcp_client_writer, "type": "socket"}, delayed_events[0][1]
        )
        self.assertEqual(tcp_client_writer.packets[-1]["opcode"], self.opcodes.NOTIF_MSG_DELAYED)

        # Повторный вызов не дублирует отправку
        self.events.clear()
        fired_again = await self.scheduler.process_due_messages(now_ms=due_time)
        self.assertEqual(fired_again, 0)
        self.assertEqual(self.events, [])

        # Наступило второе -> lastDelayedUpdateTime становится 0
        fired_second = await self.scheduler.process_due_messages(now_ms=future_time)
        self.assertEqual(fired_second, 1)
        delayed_last = [e for _, e in self.events if e["eventType"] == "msg_delayed"][-1]
        self.assertEqual(delayed_last["lastDelayedUpdateTime"], 0)

    async def test_scheduler_blocked_recipient_emits_error_time(self):
        now_ms = int(time.time() * 1000)
        due_time = now_ms + 500
        writer = _FakeTcpWriter()

        await self.msg_mobile.msg_send(
            {
                "chatId": self.dialog_id,
                "message": {
                    "text": "Заблокируют позже",
                    "delayedAttributes": {"timeToFire": due_time},
                },
            },
            seq=1,
            writer=writer,
            senderId=self.sender_id,
            db_pool=self.db_pool,
        )
        async with self.db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "INSERT INTO contacts (owner_id, contact_id, is_blocked) VALUES (%s, %s, %s)",
                    (self.peer_id, self.sender_id, True),
                )

        self.events.clear()
        fired = await self.scheduler.process_due_messages(now_ms=due_time)
        self.assertEqual(fired, 0)
        self.assertEqual(len(self.events), 1)
        target, ev = self.events[0]
        self.assertEqual(target, self.sender_id)
        self.assertEqual(ev["eventType"], "msg_delayed")
        self.assertEqual(ev["lastDelayedUpdateTime"], 0)
        self.assertEqual(ev["lastFireDelayedErrorTime"], due_time)

        tcp_writer = _FakeTcpWriter()
        await self.controller.event(self.sender_id, {"writer": tcp_writer, "type": "socket"}, ev)
        self.assertEqual(tcp_writer.packets[0]["opcode"], self.opcodes.NOTIF_MSG_DELAYED)
        self.assertEqual(tcp_writer.packets[0]["payload"]["lastFireDelayedErrorTime"], due_time)

        async with self.db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute("SELECT COUNT(*) AS cnt FROM messages")
                self.assertEqual((await cursor.fetchone())["cnt"], 0)


if __name__ == "__main__":
    unittest.main()
