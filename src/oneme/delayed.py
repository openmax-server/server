import asyncio
import json
import logging
import time

from common.tools import Tools


class DelayedMessagesScheduler:
    def __init__(self, db_pool, send_event, poll_interval=1.0, batch_size=50):
        self.db_pool = db_pool
        self.send_event = send_event
        self.poll_interval = poll_interval
        self.batch_size = batch_size
        self.tools = Tools()
        self.logger = logging.getLogger(__name__)

    async def process_due_messages(self, now_ms=None) -> int:
        """Проверяет и отправляет наступившие отложенные сообщения"""
        current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        due_rows = await self.tools.claim_due_delayed_messages(
            current_ms, self.db_pool, limit=self.batch_size
        )

        fired_count = 0
        for row in due_rows:
            raw_chat_id = int(row.get("chat_id") or 0)
            sender_id = int(row.get("sender") or 0)
            client_chat_id = 0 if raw_chat_id == -sender_id else raw_chat_id

            try:
                attaches = json.loads(row.get("attaches") or "[]")
            except (TypeError, ValueError):
                attaches = []
            try:
                elements = json.loads(row.get("elements") or "[]")
            except (TypeError, ValueError):
                elements = []
            try:
                link = json.loads(row.get("link") or "{}")
            except (TypeError, ValueError):
                link = {}

            if not isinstance(attaches, list):
                attaches = []
            if not isinstance(elements, list):
                elements = []
            if not isinstance(link, dict):
                link = {}

            notify = bool(True if row.get("notify") is None else row.get("notify"))
            notify_sender = bool(
                True if row.get("notify_sender") is None else row.get("notify_sender")
            )
            deliverable = True
            participants = []

            if raw_chat_id == -sender_id:
                participants = [sender_id]
            else:
                async with self.db_pool.acquire() as conn:
                    async with conn.cursor() as cursor:
                        await cursor.execute("SELECT * FROM chats WHERE id = %s", (raw_chat_id,))
                        chat = await cursor.fetchone()

                if not chat:
                    deliverable = False
                else:
                    participants = await self.tools.get_chat_participants(raw_chat_id, self.db_pool)
                    if sender_id not in participants:
                        deliverable = False
                    elif chat.get("type") == "DIALOG":
                        other_participants = [p for p in participants if p != sender_id]
                        if other_participants:
                            peer_id = other_participants[0]
                            if await self.tools.contact_is_blocked(peer_id, sender_id, self.db_pool):
                                deliverable = False

            if not deliverable:
                last_delayed = await self.tools.get_last_delayed_update_time(
                    raw_chat_id, sender_id, self.db_pool
                )
                self.logger.warning(
                    f"Не удалось отправить отложенное сообщение {row.get('id')} в чат {raw_chat_id}"
                )
                await self.send_event(
                    sender_id,
                    {
                        "eventType": "msg_delayed",
                        "chatId": client_chat_id,
                        "lastDelayedUpdateTime": last_delayed,
                        "lastFireDelayedErrorTime": current_ms,
                        "messageId": int(row.get("id")),
                    },
                )
                continue

            message_id, last_message_id, message_time = await self.tools.insert_message(
                chatId=raw_chat_id,
                senderId=sender_id,
                text=row.get("text") or "",
                attaches=attaches,
                elements=elements,
                cid=int(row.get("cid") or 0),
                type=row.get("type") or "USER",
                db_pool=self.db_pool,
            )

            body_message = {
                "id": message_id,
                "cid": int(row.get("cid") or 0),
                "chatId": client_chat_id,
                "time": message_time,
                "type": row.get("type") or "USER",
                "sender": sender_id,
                "text": row.get("text") or "",
                "attaches": attaches,
                "elements": elements,
                "reactionInfo": {},
                "link": link,
            }

            for participant in participants:
                should_notify = notify_sender if participant == sender_id else notify
                await self.send_event(
                    participant,
                    {
                        "eventType": "new_msg",
                        "chatId": client_chat_id,
                        "message": body_message,
                        "prevMessageId": last_message_id,
                        "time": message_time,
                        "notify": should_notify,
                        "writer": None,
                    },
                )

            last_delayed = await self.tools.get_last_delayed_update_time(
                raw_chat_id, sender_id, self.db_pool
            )
            await self.send_event(
                sender_id,
                {
                    "eventType": "msg_delayed",
                    "chatId": client_chat_id,
                    "lastDelayedUpdateTime": last_delayed,
                    "messageId": int(row.get("id")),
                },
            )
            fired_count += 1

        return fired_count

    async def start(self):
        """Фоновый цикл отправки отложенных сообщений"""
        await self.tools.ensure_delayed_messages_table(self.db_pool)
        self.logger.info("Планировщик отложенных сообщений запущен")

        try:
            while True:
                try:
                    await self.process_due_messages()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.logger.error(f"Ошибка планировщика отложенных сообщений: {exc}")
                await asyncio.sleep(self.poll_interval)
        except asyncio.CancelledError:
            self.logger.info("Планировщик отложенных сообщений остановлен")
            raise
