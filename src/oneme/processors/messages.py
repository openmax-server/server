import json
import time
import pydantic
from classes.baseprocessor import BaseProcessor
from oneme.models import (
    DeleteMessagePayloadModel,
    EditMessagePayloadModel,
    SendMessagePayloadModel,
    TypingPayloadModel,
)

class MessagesProcessors(BaseProcessor):
    MAX_DELAYED_PER_CHAT = 100
    MAX_DELAYED_HORIZON_MS = 10 * 366 * 24 * 60 * 60 * 1000

    async def _resolve_chat_access(
        self, raw_chat_id, senderId, db_pool, userId=None, check_block=False
    ):
        """Проверка доступа отправителя к чату и определение внутреннего/клиентского chatId"""
        chatId = raw_chat_id
        if chatId is None:
            if userId is None:
                return None, None, [], self.error_types.INVALID_PAYLOAD
            chatId = userId ^ senderId

        if chatId == (senderId ^ senderId):
            return -senderId, 0, [int(senderId)], None

        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute("SELECT * FROM chats WHERE id = %s", (chatId,))
                chat = await cursor.fetchone()

                if not chat:
                    return None, None, [], self.error_types.CHAT_NOT_FOUND

                participants = await self.tools.get_chat_participants(chatId, db_pool)
                if int(senderId) not in participants:
                    return None, None, [], self.error_types.CHAT_NOT_ACCESS

                if check_block and chat.get("type") == "DIALOG":
                    other_participants = [p for p in participants if p != int(senderId)]
                    if other_participants:
                        contactid = other_participants[0]
                        if await self.tools.contact_is_blocked(contactid, senderId, db_pool):
                            return None, None, [], self.error_types.CONTACT_BLOCKED

        return chatId, chatId, participants, None

    async def msg_typing(self, payload, seq, writer, senderId):
        """Обработчик события печатания"""
        # Валидируем данные пакета
        try:
            TypingPayloadModel.model_validate(payload)
        except pydantic.ValidationError as error:
            self.logger.error(f"Возникли ошибки при валидации пакета: {error}")
            await self._send_error(seq, self.opcodes.MSG_TYPING, self.error_types.INVALID_PAYLOAD, writer)
            return

        # Извлекаем данные из пакета
        chatId = payload.get("chatId")
        type = payload.get("type") or "TYPING"

        # Ищем чат в базе данных
        async with self.db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute("SELECT * FROM chats WHERE id = %s", (chatId,))
                chat = await cursor.fetchone()

        # Если чат не найден, отправляем ошибку
        if not chat:
            await self._send_error(seq, self.opcodes.MSG_TYPING, self.error_types.CHAT_NOT_FOUND, writer)
            return

        # Участники чата
        participants = await self.tools.get_chat_participants(chatId, self.db_pool)

        # Проверяем, является ли отправитель участником чата
        if int(senderId) not in participants:
            await self._send_error(seq, self.opcodes.MSG_TYPING, self.error_types.CHAT_NOT_ACCESS, writer)
            return

        # Рассылаем событие участникам чата
        for participant in participants:
            if participant != senderId:
                # Если участник не является отправителем, отправляем
                await self.event(
                    participant,
                    {
                        "eventType": "typing",
                        "chatId": chatId,
                        "type": type,
                        "userId": senderId,
                        "writer": writer,
                    }
                )

        # Создаем пакет
        packet = self.proto.pack_packet(
            seq=seq, opcode=self.opcodes.MSG_TYPING
        )

        # Отправляем пакет
        await self._send(writer, packet)

    async def msg_send(self, payload, seq, writer, senderId, db_pool):
        """Функция отправки сообщения"""
        # Валидируем данные пакета
        try:
            SendMessagePayloadModel.model_validate(payload)
        except pydantic.ValidationError as error:
            self.logger.error(f"Возникли ошибки при валидации пакета: {error}")
            await self._send_error(seq, self.opcodes.MSG_SEND, self.error_types.INVALID_PAYLOAD, writer)
            return

        # Извлекаем данные из пакета
        userId = payload.get("userId")
        raw_chat_id = payload.get("chatId")
        message = payload.get("message")
        notify = payload.get("notify")

        elements = message.get("elements") or []
        attaches = message.get("attaches") or []
        cid = message.get("cid") or 0
        text = message.get("text") or ""
        link = message.get("link") if isinstance(message.get("link"), dict) else {}
        delayed_attrs = message.get("delayedAttributes")

        notify_flag = (
            bool(notify)
            if notify is not None
            else (
                bool(delayed_attrs.get("notifyOpponents"))
                if delayed_attrs and delayed_attrs.get("notifyOpponents") is not None
                else True
            )
        )

        chatId, clientChatId, participants, error_type = await self._resolve_chat_access(
            raw_chat_id, senderId, db_pool, userId=userId, check_block=True
        )
        if error_type:
            await self._send_error(seq, self.opcodes.MSG_SEND, error_type, writer)
            return

        # Отложенное сообщение
        if delayed_attrs is not None:
            now_ms = int(time.time() * 1000)
            try:
                time_to_fire = int(delayed_attrs.get("timeToFire"))
            except (TypeError, ValueError):
                await self._send_error(
                    seq, self.opcodes.MSG_SEND, self.error_types.INVALID_DELAYED_TIME, writer
                )
                return

            if time_to_fire <= now_ms or time_to_fire > now_ms + self.MAX_DELAYED_HORIZON_MS:
                await self._send_error(
                    seq, self.opcodes.MSG_SEND, self.error_types.INVALID_DELAYED_TIME, writer
                )
                return

            delayed_count = await self.tools.count_delayed_messages(chatId, senderId, db_pool)
            if delayed_count >= self.MAX_DELAYED_PER_CHAT:
                await self._send_error(
                    seq, self.opcodes.MSG_SEND, self.error_types.DELAYED_LIMIT_EXCEEDED, writer
                )
                return

            notify_sender = (
                True
                if delayed_attrs.get("notifySender") is None
                else bool(delayed_attrs.get("notifySender"))
            )

            row, updated_at = await self.tools.insert_delayed_message(
                chatId=chatId,
                senderId=senderId,
                text=text,
                attaches=attaches if isinstance(attaches, list) else [],
                elements=elements if isinstance(elements, list) else [],
                link=link,
                cid=cid,
                type="USER",
                time_to_fire=time_to_fire,
                notify=notify_flag,
                notify_sender=notify_sender,
                db_pool=db_pool,
            )

            bodyMessage = self.tools.build_delayed_message_dict(row, protocol_type=self.type)

            # Уведомляем все сессии отправителя (без writer, чтобы обновился и текущий клиент)
            await self.event(
                senderId,
                {
                    "eventType": "msg_delayed",
                    "chatId": clientChatId,
                    "lastDelayedUpdateTime": updated_at,
                    "messageId": int(row["id"]),
                },
            )

            response_payload = {
                "chatId": clientChatId,
                "message": bodyMessage,
                "unread": 0,
                "mark": updated_at,
            }
            packet = self.proto.pack_packet(
                cmd=self.proto.CMD_OK, seq=seq, opcode=self.opcodes.MSG_SEND, payload=response_payload
            )
            await self._send(writer, packet)
            return

        # Добавляем сообщение в историю
        messageId, lastMessageId, messageTime = await self.tools.insert_message(
            chatId=chatId,
            senderId=senderId,
            text=text,
            attaches=attaches,
            elements=elements,
            cid=cid,
            type="USER",
            db_pool=self.db_pool
        )

        # Готовое тело сообщения. Поля cid / elements / reactionInfo / link
        # должны присутствовать ВСЕГДА (даже пустые) — десктопный MAX
        # ожидает фиксированную msgpack-схему и обрывает соединение
        # при отсутствии любого из них (см. регрессию из 87cfc19).
        bodyMessage = {
            "id": messageId if self.type == "mobile" else str(messageId),
            "cid": int(cid or 0),
            "chatId": clientChatId,
            "time": messageTime,
            "type": "USER",
            "sender": senderId,
            "text": text,
            "attaches": attaches if isinstance(attaches, list) else [],
            "elements": elements if isinstance(elements, list) else [],
            "reactionInfo": {},
            "link": link,
        }

        # Отправляем событие всем участникам чата
        for participant in participants:
            await self.event(
                participant,
                {
                    "eventType": "new_msg",
                    "chatId": clientChatId,
                    "message": bodyMessage,
                    "prevMessageId": lastMessageId,
                    "time": messageTime,
                    "notify": notify_flag,
                    "writer": writer
                }
            )

        # Данные пакета
        payload = {
            "chatId": clientChatId,
            "message": bodyMessage,
            "unread": 0,
            "mark": messageTime
        }

        # Собираем пакет
        packet = self.proto.pack_packet(
            cmd=self.proto.CMD_OK, seq=seq, opcode=self.opcodes.MSG_SEND, payload=payload
        )

        # Отправляем
        await self._send(writer, packet)

    async def msg_edit(self, payload, seq, writer, senderId):
        """Обработчик редактирования и переноса обычных и отложенных сообщений"""
        try:
            EditMessagePayloadModel.model_validate(payload)
        except pydantic.ValidationError as error:
            self.logger.error(f"Возникли ошибки при валидации пакета: {error}")
            await self._send_error(seq, self.opcodes.MSG_EDIT, self.error_types.INVALID_PAYLOAD, writer)
            return

        try:
            messageId = int(payload.get("messageId"))
        except (TypeError, ValueError):
            await self._send_error(seq, self.opcodes.MSG_EDIT, self.error_types.INVALID_PAYLOAD, writer)
            return

        chatId, clientChatId, participants, error_type = await self._resolve_chat_access(
            payload.get("chatId"), senderId, self.db_pool
        )
        if error_type:
            await self._send_error(seq, self.opcodes.MSG_EDIT, error_type, writer)
            return

        text = payload.get("text")
        elements = payload.get("elements")
        if "attachments" in payload and payload.get("attachments") is not None:
            attaches = payload.get("attachments")
        elif "attaches" in payload and payload.get("attaches") is not None:
            attaches = payload.get("attaches")
        else:
            attaches = None
        delayed_attrs = payload.get("delayedAttributes")

        existing_delayed = await self.tools.get_delayed_message(
            chatId, messageId, senderId, self.db_pool
        )
        if existing_delayed is not None:
            if delayed_attrs is not None:
                now_ms = int(time.time() * 1000)
                try:
                    new_time_to_fire = int(delayed_attrs.get("timeToFire"))
                except (TypeError, ValueError):
                    await self._send_error(
                        seq, self.opcodes.MSG_EDIT, self.error_types.INVALID_DELAYED_TIME, writer
                    )
                    return

                if new_time_to_fire <= now_ms or new_time_to_fire > now_ms + self.MAX_DELAYED_HORIZON_MS:
                    await self._send_error(
                        seq, self.opcodes.MSG_EDIT, self.error_types.INVALID_DELAYED_TIME, writer
                    )
                    return

                new_notify_sender = (
                    bool(
                        True
                        if existing_delayed.get("notify_sender") is None
                        else existing_delayed.get("notify_sender")
                    )
                    if delayed_attrs.get("notifySender") is None
                    else bool(delayed_attrs.get("notifySender"))
                )
            else:
                new_time_to_fire = int(existing_delayed.get("time_to_fire"))
                new_notify_sender = bool(
                    True
                    if existing_delayed.get("notify_sender") is None
                    else existing_delayed.get("notify_sender")
                )

            updated_row, updated_at = await self.tools.update_delayed_message(
                chatId=chatId,
                messageId=messageId,
                senderId=senderId,
                text=text,
                elements=elements,
                attaches=attaches,
                time_to_fire=new_time_to_fire,
                notify_sender=new_notify_sender,
                db_pool=self.db_pool,
            )
            if not updated_row:
                await self._send_error(
                    seq, self.opcodes.MSG_EDIT, self.error_types.MESSAGE_NOT_FOUND, writer
                )
                return

            bodyMessage = self.tools.build_delayed_message_dict(updated_row, protocol_type=self.type)

            await self.event(
                senderId,
                {
                    "eventType": "msg_delayed",
                    "chatId": clientChatId,
                    "lastDelayedUpdateTime": updated_at,
                    "messageId": messageId,
                },
            )

            response_payload = {
                "chatId": clientChatId,
                "message": bodyMessage,
            }
            packet = self.proto.pack_packet(
                cmd=self.proto.CMD_OK, seq=seq, opcode=self.opcodes.MSG_EDIT, payload=response_payload
            )
            await self._send(writer, packet)
            return

        if delayed_attrs is not None:
            await self._send_error(
                seq, self.opcodes.MSG_EDIT, self.error_types.MESSAGE_NOT_FOUND, writer
            )
            return

        # Редактирование обычного сообщения
        async with self.db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT * FROM `messages` WHERE id = %s AND chat_id = %s AND sender = %s",
                    (messageId, chatId, senderId),
                )
                existing_msg = await cursor.fetchone()
                if not existing_msg:
                    await self._send_error(
                        seq, self.opcodes.MSG_EDIT, self.error_types.MESSAGE_NOT_FOUND, writer
                    )
                    return

                new_text = existing_msg.get("text") if text is None else text
                new_elements_json = (
                    existing_msg.get("elements")
                    if elements is None
                    else json.dumps(elements if isinstance(elements, list) else [])
                )
                new_attaches_json = (
                    existing_msg.get("attaches")
                    if attaches is None
                    else json.dumps(attaches if isinstance(attaches, list) else [])
                )

                await cursor.execute(
                    "UPDATE `messages` SET text = %s, elements = %s, attaches = %s WHERE id = %s AND chat_id = %s AND sender = %s",
                    (new_text, new_elements_json, new_attaches_json, messageId, chatId, senderId),
                )

        updated_msg = dict(existing_msg)
        updated_msg.update(
            {
                "text": new_text,
                "elements": new_elements_json,
                "attaches": new_attaches_json,
            }
        )
        now_ms = int(time.time() * 1000)
        bodyMessage = self.tools.build_message_dict(updated_msg, self.type)
        bodyMessage["chatId"] = clientChatId
        bodyMessage["status"] = "EDITED"
        bodyMessage["updateTime"] = now_ms

        for participant in participants:
            await self.event(
                participant,
                {
                    "eventType": "new_msg",
                    "chatId": clientChatId,
                    "message": bodyMessage,
                    "prevMessageId": 0,
                    "time": now_ms,
                    "notify": False,
                    "writer": writer,
                },
            )

        response_payload = {
            "chatId": clientChatId,
            "message": bodyMessage,
        }
        packet = self.proto.pack_packet(
            cmd=self.proto.CMD_OK, seq=seq, opcode=self.opcodes.MSG_EDIT, payload=response_payload
        )
        await self._send(writer, packet)

    async def msg_delete(self, payload, seq, writer, senderId):
        """Обработчик удаления обычных и отложенных сообщений"""
        try:
            DeleteMessagePayloadModel.model_validate(payload)
        except pydantic.ValidationError as error:
            self.logger.error(f"Возникли ошибки при валидации пакета: {error}")
            await self._send_error(seq, self.opcodes.MSG_DELETE, self.error_types.INVALID_PAYLOAD, writer)
            return

        raw_ids = payload.get("messageIds") or []
        message_ids = []
        for raw_id in raw_ids:
            try:
                message_ids.append(int(raw_id))
            except (TypeError, ValueError):
                await self._send_error(
                    seq, self.opcodes.MSG_DELETE, self.error_types.INVALID_PAYLOAD, writer
                )
                return

        if not message_ids:
            await self._send_error(
                seq, self.opcodes.MSG_DELETE, self.error_types.INVALID_PAYLOAD, writer
            )
            return

        chatId, clientChatId, participants, error_type = await self._resolve_chat_access(
            payload.get("chatId"), senderId, self.db_pool
        )
        if error_type:
            await self._send_error(seq, self.opcodes.MSG_DELETE, error_type, writer)
            return

        item_type = payload.get("itemType") or "REGULAR"
        if item_type == "DELAYED":
            deleted_ids, last_delayed_update_time = await self.tools.delete_delayed_messages(
                chatId, message_ids, senderId, self.db_pool
            )

            await self.event(
                senderId,
                {
                    "eventType": "msg_delayed",
                    "chatId": clientChatId,
                    "lastDelayedUpdateTime": last_delayed_update_time,
                },
            )

            response_payload = {
                "chatId": clientChatId,
                "messageIds": [
                    mid if self.type == "mobile" else str(mid) for mid in deleted_ids
                ],
            }
            packet = self.proto.pack_packet(
                cmd=self.proto.CMD_OK, seq=seq, opcode=self.opcodes.MSG_DELETE, payload=response_payload
            )
            await self._send(writer, packet)
            return

        # Удаление обычных сообщений
        deleted_ids = []
        async with self.db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                placeholders = ",".join(["%s"] * len(message_ids))
                await cursor.execute(
                    f"SELECT id FROM `messages` WHERE chat_id = %s AND sender = %s AND id IN ({placeholders})",
                    (chatId, senderId) + tuple(message_ids),
                )
                rows = await cursor.fetchall()
                deleted_ids = [int(row["id"]) for row in rows]

                if deleted_ids:
                    del_placeholders = ",".join(["%s"] * len(deleted_ids))
                    await cursor.execute(
                        f"DELETE FROM `messages` WHERE chat_id = %s AND sender = %s AND id IN ({del_placeholders})",
                        (chatId, senderId) + tuple(deleted_ids),
                    )

        if deleted_ids:
            for participant in participants:
                await self.event(
                    participant,
                    {
                        "eventType": "msg_delete",
                        "chatId": clientChatId,
                        "messageIds": deleted_ids,
                        "writer": writer,
                    },
                )

        response_payload = {
            "chatId": clientChatId,
            "messageIds": [
                mid if self.type == "mobile" else str(mid) for mid in deleted_ids
            ],
        }
        packet = self.proto.pack_packet(
            cmd=self.proto.CMD_OK, seq=seq, opcode=self.opcodes.MSG_DELETE, payload=response_payload
        )
        await self._send(writer, packet)