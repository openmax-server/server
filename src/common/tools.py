import json
import random
import secrets
import time

import geoip2.database


class Tools:
    _last_generated_message_id = 0

    def __init__(self):
        pass

    @classmethod
    def generate_message_id(cls) -> int:
        """Монотонная генерация ID сообщения для защиты от коллизий"""
        message_id = int(time.time() * 1000000) * 1000 + random.randint(100, 999)
        if message_id <= cls._last_generated_message_id:
            message_id = cls._last_generated_message_id + 1
        cls._last_generated_message_id = message_id
        return message_id

    async def ensure_delayed_messages_table(self, db_pool):
        """Создание таблицы и индексов для отложенных сообщений (MySQL и SQLite)"""
        create_table_sql = """
            CREATE TABLE IF NOT EXISTS `delayed_messages` (
                `id` BIGINT NOT NULL,
                `chat_id` BIGINT NOT NULL,
                `sender` BIGINT NOT NULL,
                `time` VARCHAR(32) NOT NULL,
                `time_to_fire` BIGINT NOT NULL,
                `text` VARCHAR(4000) NOT NULL,
                `attaches` JSON NOT NULL,
                `cid` VARCHAR(32) NOT NULL,
                `elements` JSON NOT NULL,
                `link` JSON NOT NULL,
                `type` VARCHAR(16) NOT NULL,
                `notify` BOOLEAN NOT NULL DEFAULT TRUE,
                `notify_sender` BOOLEAN NOT NULL DEFAULT TRUE,
                `updated_at` BIGINT NOT NULL,
                PRIMARY KEY (`id`)
            )
        """
        index_queries = (
            "CREATE INDEX `idx_delayed_messages_time_to_fire` ON `delayed_messages` (`time_to_fire`)",
            "CREATE INDEX `idx_delayed_messages_chat_sender` ON `delayed_messages` (`chat_id`, `sender`, `time_to_fire`)",
        )
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(create_table_sql)
                for index_sql in index_queries:
                    try:
                        await cursor.execute(index_sql)
                    except Exception:
                        pass

    def build_delayed_message_dict(self, row, protocol_type="mobile"):
        """Сборка тела отложенного сообщения"""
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

        raw_chat_id = int(row.get("chat_id") or 0)
        sender = int(row.get("sender") or 0)
        client_chat_id = 0 if raw_chat_id == -sender else raw_chat_id

        return {
            "id": int(row.get("id")) if protocol_type == "mobile" else str(row.get("id")),
            "cid": int(row.get("cid") or 0),
            "chatId": client_chat_id,
            "time": int(row.get("time")),
            "type": row.get("type") or "USER",
            "sender": sender,
            "text": row.get("text") or "",
            "attaches": attaches,
            "elements": elements,
            "reactionInfo": {},
            "link": link,
            "delayedAttributes": {
                "timeToFire": int(row.get("time_to_fire")),
                "notifySender": bool(
                    True if row.get("notify_sender") is None else row.get("notify_sender")
                ),
            },
        }

    def build_message_dict(self, row, protocol_type="mobile"):
        """Сборка тела сообщения"""
        try:
            attaches = json.loads(row.get("attaches") or "[]")
        except (TypeError, ValueError):
            attaches = []
        try:
            elements = json.loads(row.get("elements") or "[]")
        except (TypeError, ValueError):
            elements = []

        message = {
            "id": row.get("id") if protocol_type == "mobile" else str(row.get("id")),
            "cid": int(row.get("cid") or 0),
            "chatId": int(row.get("chat_id") or 0),
            "time": int(row.get("time")),
            "type": row.get("type") or "USER",
            "sender": row.get("sender"),
            "text": row.get("text") or "",
            "attaches": attaches,
            "elements": elements,
            "reactionInfo": {},
            "link": {}
        }

        return message

    def generate_profile(
        self,
        id=None,
        phone=None,
        avatarUrl=None,
        photoId=None,
        updateTime=None,
        firstName=None,
        lastName=None,
        options=None,
        description=None,
        accountStatus=None,
        profileOptions=None,
        includeProfileOptions=True,
        username=None,

        # для контактов, собственно
        custom_firstname=None,
        custom_lastname=None,

        blocked=False
    ):
        contact = {
            "id": id,
            "updateTime": updateTime,
            "phone": phone,
            "names": [
                {
                    "name": firstName,
                    "firstName": firstName,
                    "lastName": lastName,
                    "type": "ONEME",
                }
            ],
            "options": options,
            "accountStatus": accountStatus,
            "location": "RU",
            "registrationTime": int(time.time() * 1000)
        }

        if avatarUrl:
            contact["photoId"] = photoId
            contact["baseUrl"] = avatarUrl
            contact["baseRawUrl"] = avatarUrl

        if description:
            contact["description"] = description

        if username:
            contact["link"] = "https://max.ru/" + username

        if custom_firstname:
            contact["names"].append(
                {
                    "name": custom_firstname,
                    "firstName": custom_firstname,
                    "lastName": custom_lastname,
                    "type": "CUSTOM"
                }
            )

        if blocked:
            contact["status"] = "BLOCKED"

        if includeProfileOptions:
            return {"contact": contact, "profileOptions": profileOptions}
        else:
            return contact

    def generate_profile_tt(
        self,
        id=None,
        phone=None,
        avatarUrl=None,
        photoId=None,
        updateTime=None,
        firstName=None,
        lastName=None,
        options=None,
        description=None,
        username=None,
        custom_firstname=None,
        custom_lastname=None,
        blocked=None
    ):
        # Так как TT не поддерживает фамилию, и если нам ее не передали в функцию
        # то используем только имя, чтобы избежать None в фамилии
        if firstName and lastName:
            name = f"{firstName} {lastName}"
        else:
            name = firstName

        # Используем такой же костыль, как и выше
        if custom_firstname and custom_lastname:
            custom_name = f"{custom_firstname} {custom_lastname}"
        elif custom_firstname:
            custom_name = custom_firstname
        else:
            custom_name = None

        contact = {
            "id": id,
            "updateTime": updateTime,
            "phone": phone,
            "names": [{"name": name, "type": "TT"}],
            "options": options,
        }

        if avatarUrl:
            contact["photoId"] = photoId
            contact["baseUrl"] = avatarUrl
            contact["baseRawUrl"] = avatarUrl

        if description:
            contact["description"] = description

        # NOTE: официальный сервер вроде как отдавал tt.me, но клиент примет любую ссылку
        # можно потом как нибудь сделать возможность редактирования этого момента, но это 
        # позже, так как по юзернейму искать пока нельзя
        if username:
            contact["link"] = "https://tt.me/" + username

        if custom_firstname:
            contact["names"].append(
                {"name": custom_name, "type": "CUSTOM"}
            )

        if blocked:
            contact["status"] = "BLOCKED"

        return contact

    def generate_chat(
        self,
        id,
        owner,
        type,
        participants,
        lastMessage,
        lastEventTime,
        prevMessageId=0,
        lastDelayedUpdateTime=0,
        lastFireDelayedErrorTime=0,
    ):
        """Генерация чата"""
        # Генерируем список участников
        if isinstance(participants, dict):
            result_participants = {
                int(k): int(v) if v is not None else 0 for k, v in participants.items()
            }
        else:
            # assume list
            result_participants = {int(participant): 0 for participant in participants}

        result = None

        # Генерируем нужный список в зависимости от типа чата
        if type == "DIALOG":
            result = {
                "id": id,
                "type": type,
                "status": "ACTIVE",
                "owner": owner,
                "participants": result_participants,
                "lastMessage": lastMessage,
                "lastEventTime": lastEventTime,
                "lastDelayedUpdateTime": int(lastDelayedUpdateTime or 0),
                "lastFireDelayedErrorTime": int(lastFireDelayedErrorTime or 0),
                "created": 1,
                "cid": id,
                "prevMessageId": prevMessageId,
                "joinTime": 1,
                "modified": lastEventTime,
            }

        # Возвращаем
        return result

    async def generate_chats(
        self,
        chatIds,
        db_pool,
        senderId,
        include_favourites=True,
        protocol_type="mobile",
    ):
        """Генерирует чаты для отдачи клиенту"""
        # Готовый список с чатами
        chats = []

        # Формируем список чатов
        for chatId in chatIds:
            async with db_pool.acquire() as db_connection:
                async with db_connection.cursor() as cursor:
                    # Получаем чат по id
                    await cursor.execute(
                        "SELECT * FROM `chats` WHERE id = %s", (chatId,)
                    )
                    row = await cursor.fetchone()

                    if row:
                        # Получаем последнее сообщение из чата
                        message, messageTime = await self.get_last_message(
                            chatId, db_pool, protocol_type=protocol_type
                        )

                        # Формируем список участников с временем последней активности
                        participant_ids = await self.get_chat_participants(
                            chatId, db_pool
                        )

                        participants = await self.get_participant_last_activity(
                            chatId, participant_ids, db_pool
                        )

                        # Получаем ID предыдущего сообщения
                        prevMessageId = await self.get_previous_message_id(
                            chatId, db_pool, protocol_type=protocol_type
                        )

                        lastDelayedUpdateTime = await self.get_last_delayed_update_time(
                            chatId, senderId, db_pool
                        )

                        # Выносим результат в лист
                        chats.append(
                            self.generate_chat(
                                row.get("id"),
                                row.get("owner"),
                                row.get("type"),
                                participants,
                                message,
                                messageTime,
                                prevMessageId,
                                lastDelayedUpdateTime=lastDelayedUpdateTime,
                            )
                        )

        if include_favourites:
            # Получаем последнее сообщение из избранного
            favouriteChatId = -senderId
            message, messageTime = await self.get_last_message(
                favouriteChatId, db_pool, protocol_type=protocol_type
            )

            # ID избранного для клиента
            chatId = senderId ^ senderId

            # Получаем последнюю активность в избранном
            participants = await self.get_participant_last_activity(
                favouriteChatId, [senderId], db_pool
            )

            # Получаем ID предыдущего сообщения для избранного
            prevMessageId = await self.get_previous_message_id(
                favouriteChatId, db_pool, protocol_type=protocol_type
            )

            lastDelayedUpdateTime = await self.get_last_delayed_update_time(
                favouriteChatId, senderId, db_pool
            )

            # Хардкодим в лист чатов избранное
            chats.append(
                self.generate_chat(
                    chatId,
                    senderId,
                    "DIALOG",
                    participants,
                    message,
                    messageTime,
                    prevMessageId,
                    lastDelayedUpdateTime=lastDelayedUpdateTime,
                )
            )

        return chats

    async def generate_contacts(
        self,
        contacts,
        db_pool,
        avatar_base_url="",
    ):
        """
            Генерация контакт-листа для отдачи клиенту
        
            [notes]
            В contacts должен поступать список вида

            [
                {
                    "firstname": "test",
                    "lastname": "testovich",
                    "id": 4323
                }
            ]

            А формировать мы должны его до вызова функции, 
            ибо я хочу вынести контакты в отдельную таблицу,
            по моему мнению так будет намного практичнее и лучше
        """
        # Готовый список с контакт-листом
        contact_list = []

        # Формируем список контактов
        for contact in contacts:
            # ID контакта
            contact_id = contact.get("id")

            # Имя и фамилия которые указал юзер для контакта
            firstname = contact.get("firstname")
            lastname = contact.get("lastname")
            blocked = contact.get("blocked", False)

            async with db_pool.acquire() as db_connection:
                async with db_connection.cursor() as cursor:
                    # Получаем контакт по id
                    await cursor.execute(
                        "SELECT * FROM `users` WHERE id = %s", (contact_id,)
                    )
                    user = await cursor.fetchone()

                    if user:
                        # Аватарка с биографией
                        photoId = (
                            None
                            if not user.get("avatar_id")
                            else int(user.get("avatar_id"))
                        )
                        avatar_url = (
                            None
                            if not photoId
                            else avatar_base_url + str(photoId)
                        )
                        description = (
                            None
                            if not user.get("description")
                            else user.get("description")
                        )

                        # Создаем профиль
                        contact = self.generate_profile(
                            id=user.get("id"),
                            phone=int(user.get("phone")),
                            avatarUrl=avatar_url,
                            photoId=photoId,
                            updateTime=int(user.get("updatetime")),
                            firstName=user.get("firstname"),
                            lastName=user.get("lastname"),
                            options=json.loads(user.get("options")),
                            description=description,
                            accountStatus=int(user.get("accountstatus")),
                            includeProfileOptions=False,
                            username=user.get("username"),
                            custom_firstname=firstname,
                            custom_lastname=lastname,
                            blocked=blocked,
                        )

                        # Выносим результат в лист
                        contact_list.append(contact)

        return contact_list

    async def collect_user_contacts(
        self,
        owner_id,
        db_pool,
        avatar_base_url="",
    ):
        """Собирает все контакты пользователя и возвращает готовый контакт-лист"""
        contacts = []

        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT * FROM `contacts` WHERE owner_id = %s AND is_blocked = FALSE",
                    (owner_id,),
                )
                rows = await cursor.fetchall()

                for row in rows:
                    contacts.append(
                        {
                            "id": int(row.get("contact_id")),
                            "firstname": row.get("custom_firstname"),
                            "lastname": row.get("custom_lastname"),
                            "blocked": bool(row.get("is_blocked")),
                        }
                    )

        return await self.generate_contacts(
            contacts, db_pool, avatar_base_url=avatar_base_url
        )

    async def insert_message(
        self, chatId, senderId, text, attaches, elements, cid, type, db_pool
    ):
        """Добавление сообщения в историю"""
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                # Получаем id последнего сообщения в чате
                await cursor.execute(
                    "SELECT id FROM `messages` WHERE chat_id = %s ORDER BY time DESC LIMIT 1",
                    (chatId,),
                )

                row = await cursor.fetchone() or {}
                last_message_id = row.get("id") or 0  # последнее id сообщения в чате
                message_time = int(time.time() * 1000)  # время отправки сообщения

                # Генерируем ID сообщения
                message_id = self.generate_message_id()

                # Вносим новое сообщение в таблицу
                await cursor.execute(
                    "INSERT INTO `messages` (id, chat_id, sender, time, text, attaches, cid, elements, type) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        message_id,
                        chatId,
                        senderId,
                        message_time,
                        text,
                        json.dumps(attaches),
                        cid,
                        json.dumps(elements),
                        type,
                    ),
                )

        # Возвращаем айдишки
        return int(message_id), int(last_message_id), message_time

    async def count_delayed_messages(self, chatId, senderId, db_pool) -> int:
        """Количество отложенных сообщений отправителя в чате"""
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT COUNT(*) AS cnt FROM `delayed_messages` WHERE chat_id = %s AND sender = %s",
                    (chatId, senderId),
                )
                row = await cursor.fetchone() or {}
                return int(row.get("cnt") or 0)

    async def get_last_delayed_update_time(self, chatId, senderId, db_pool) -> int:
        """Время последнего обновления отложенных сообщений в чате (0 если их нет)"""
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT MAX(updated_at) AS last_update FROM `delayed_messages` WHERE chat_id = %s AND sender = %s",
                    (chatId, senderId),
                )
                row = await cursor.fetchone() or {}
                last_update = row.get("last_update")
                return int(last_update) if last_update is not None else 0

    async def insert_delayed_message(
        self,
        chatId,
        senderId,
        text,
        attaches,
        elements,
        link,
        cid,
        type,
        time_to_fire,
        notify,
        notify_sender,
        db_pool,
    ):
        """Добавление отложенного сообщения в БД"""
        now_ms = int(time.time() * 1000)
        message_id = self.generate_message_id()
        safe_attaches = attaches if isinstance(attaches, list) else []
        safe_elements = elements if isinstance(elements, list) else []
        safe_link = link if isinstance(link, dict) else {}
        safe_text = text or ""
        safe_cid = str(int(cid or 0))
        safe_notify = bool(notify)
        safe_notify_sender = bool(notify_sender)

        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    """
                    INSERT INTO `delayed_messages`
                    (id, chat_id, sender, time, time_to_fire, text, attaches, cid, elements, link, type, notify, notify_sender, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        message_id,
                        chatId,
                        senderId,
                        str(now_ms),
                        int(time_to_fire),
                        safe_text,
                        json.dumps(safe_attaches),
                        safe_cid,
                        json.dumps(safe_elements),
                        json.dumps(safe_link),
                        type,
                        safe_notify,
                        safe_notify_sender,
                        now_ms,
                    ),
                )

        row = {
            "id": message_id,
            "chat_id": chatId,
            "sender": senderId,
            "time": str(now_ms),
            "time_to_fire": int(time_to_fire),
            "text": safe_text,
            "attaches": json.dumps(safe_attaches),
            "cid": safe_cid,
            "elements": json.dumps(safe_elements),
            "link": json.dumps(safe_link),
            "type": type,
            "notify": safe_notify,
            "notify_sender": safe_notify_sender,
            "updated_at": now_ms,
        }
        return row, now_ms

    async def get_delayed_message(self, chatId, messageId, senderId, db_pool):
        """Получение отложенного сообщения по ID, чату и отправителю"""
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT * FROM `delayed_messages` WHERE id = %s AND chat_id = %s AND sender = %s",
                    (messageId, chatId, senderId),
                )
                return await cursor.fetchone()

    async def update_delayed_message(
        self,
        chatId,
        messageId,
        senderId,
        text,
        elements,
        attaches,
        time_to_fire,
        notify_sender,
        db_pool,
    ):
        """Обновление текста, вложений, разметки и времени отправки отложенного сообщения"""
        existing = await self.get_delayed_message(chatId, messageId, senderId, db_pool)
        if not existing:
            return None, 0

        now_ms = int(time.time() * 1000)
        new_text = existing.get("text") if text is None else text
        new_elements_json = (
            existing.get("elements")
            if elements is None
            else json.dumps(elements if isinstance(elements, list) else [])
        )
        new_attaches_json = (
            existing.get("attaches")
            if attaches is None
            else json.dumps(attaches if isinstance(attaches, list) else [])
        )
        new_time_to_fire = (
            int(existing.get("time_to_fire"))
            if time_to_fire is None
            else int(time_to_fire)
        )
        new_notify_sender = (
            bool(True if existing.get("notify_sender") is None else existing.get("notify_sender"))
            if notify_sender is None
            else bool(notify_sender)
        )

        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    """
                    UPDATE `delayed_messages`
                    SET text = %s, elements = %s, attaches = %s, time_to_fire = %s, notify_sender = %s, updated_at = %s
                    WHERE id = %s AND chat_id = %s AND sender = %s
                    """,
                    (
                        new_text,
                        new_elements_json,
                        new_attaches_json,
                        new_time_to_fire,
                        new_notify_sender,
                        now_ms,
                        messageId,
                        chatId,
                        senderId,
                    ),
                )
                if cursor.rowcount == 0:
                    return None, 0

        updated = dict(existing)
        updated.update(
            {
                "text": new_text,
                "elements": new_elements_json,
                "attaches": new_attaches_json,
                "time_to_fire": new_time_to_fire,
                "notify_sender": new_notify_sender,
                "updated_at": now_ms,
            }
        )
        return updated, now_ms

    async def delete_delayed_messages(self, chatId, messageIds, senderId, db_pool):
        """Удаление отложенных сообщений отправителя в чате"""
        if not messageIds:
            return [], await self.get_last_delayed_update_time(chatId, senderId, db_pool)

        deleted_ids = []
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                placeholders = ",".join(["%s"] * len(messageIds))
                await cursor.execute(
                    f"SELECT id FROM `delayed_messages` WHERE chat_id = %s AND sender = %s AND id IN ({placeholders})",
                    (chatId, senderId) + tuple(messageIds),
                )
                rows = await cursor.fetchall()
                deleted_ids = [int(row["id"]) for row in rows]

                if deleted_ids:
                    del_placeholders = ",".join(["%s"] * len(deleted_ids))
                    await cursor.execute(
                        f"DELETE FROM `delayed_messages` WHERE chat_id = %s AND sender = %s AND id IN ({del_placeholders})",
                        (chatId, senderId) + tuple(deleted_ids),
                    )

        last_update = await self.get_last_delayed_update_time(chatId, senderId, db_pool)
        return deleted_ids, last_update

    async def claim_due_delayed_messages(self, now_ms, db_pool, limit=50):
        """Атомарно забирает наступившие отложенные сообщения для отправки"""
        claimed = []
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT * FROM `delayed_messages` WHERE time_to_fire <= %s ORDER BY time_to_fire ASC LIMIT %s",
                    (int(now_ms), int(limit)),
                )
                rows = await cursor.fetchall()

                for row in rows:
                    await cursor.execute(
                        "DELETE FROM `delayed_messages` WHERE id = %s",
                        (int(row["id"]),),
                    )
                    if cursor.rowcount == 1:
                        claimed.append(row)

        return claimed

    async def get_last_message(self, chatId, db_pool, protocol_type="mobile"):
        """Получение последнего сообщения в чате"""
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                # Получаем id последнего сообщения в чате
                await cursor.execute(
                    "SELECT * FROM `messages` WHERE chat_id = %s ORDER BY time DESC LIMIT 1",
                    (chatId,),
                )

                row = await cursor.fetchone()

                # Если нет результатов - возвращаем None
                if not row:
                    return None, None

                # Возвращаем
                return self.build_message_dict(row, protocol_type), int(row.get("time"))

    async def get_previous_message_id(self, chatId, db_pool, protocol_type="mobile"):
        """Получение ID предыдущего сообщения (второго с конца) в чате."""
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT id FROM `messages` WHERE chat_id = %s ORDER BY time DESC LIMIT 1 OFFSET 1",
                    (chatId,),
                )
                row = await cursor.fetchone()

                # Если результат есть, возвращаем его
                if row:
                    return (
                        row.get("id")
                        if protocol_type == "mobile"
                        else str(row.get("id"))
                    )

                # В ином случае возвращаем 0
                return 0 if protocol_type == "mobile" else "0"

    async def get_participant_last_activity(self, chatId, participant_ids, db_pool):
        """Возвращает словарь {participant_id: last_activity_time} для участников чата."""
        if not participant_ids:
            return {}

        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                # Собираем всех участников
                placeholders = ",".join(["%s"] * len(participant_ids))
                query = f"""
                    SELECT sender, MAX(time) as last_time
                    FROM messages
                    WHERE chat_id = %s AND sender IN ({placeholders})
                    GROUP BY sender
                """
                params = (chatId,) + tuple(participant_ids)
                await cursor.execute(query, params)
                rows = await cursor.fetchall()

                # Собираем список участников без времени последней активности в чате
                result = {int(pid): 0 for pid in participant_ids}

                # Обновляем для каждого участника время последней активности в чате
                for row in rows:
                    sender = int(row["sender"])
                    last_time = row["last_time"]
                    if last_time is not None:
                        result[sender] = int(last_time)

                return result

    async def get_chat_participants(self, chatId, db_pool):
        """Возвращает список ID участников чата из таблицы chat_participants."""
        async with db_pool.acquire() as db_connection:
            async with db_connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT user_id FROM chat_participants WHERE chat_id = %s",
                    (chatId,),
                )
                rows = await cursor.fetchall()
                return [int(row["user_id"]) for row in rows]

    async def auth_required(self, userPhone, coro, *args):
        if userPhone:
            await coro(*args)

    async def update_user_config(self, cursor, phone, user_settings, default_settings):
        """Функция для обновления юзер конфига из бд в случае его изменения"""

        user_config = json.loads(user_settings)
        updated_config = {**default_settings, **user_config}

        if updated_config != user_config:
            await cursor.execute(
                "UPDATE user_data SET user_config = %s WHERE phone = %s",
                (json.dumps(updated_config), phone),
            )

        return updated_config

    async def collect_presence(self, contact_ids, clients, db_pool):
        """Собирает статусы пользователей"""
        now = int(time.time())
        presence = {}

        # Список тех, кого нужно поискать в базе данных
        db_lookup_ids = []

        # Проходимся по всем айдишникам,
        # которые передал нам клиент
        for contact_id in contact_ids:
            contact_id = int(contact_id)

            client = clients.get(contact_id)

            # Если пользователь онлайн
            if client and client.get("status") == 2:
                presence[str(contact_id)] = {"seen": now, "status": 2}
            # Если пользователь подключен, 
            # но не взаимодействует с клиентом
            elif client and client.get("last_seen"):
                presence[str(contact_id)] = {"seen": client.get("last_seen")}
            # А если никакое условие не подошло, то добавляем его в лист,
            # а позже посмотрим в базе данных
            else:
                db_lookup_ids.append(contact_id)

        # Проходимся по листу и добавляем недостающих,
        # если такие существуют конечно
        async with db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                for contact_id in db_lookup_ids:
                    await cursor.execute(
                        "SELECT lastseen FROM users WHERE id = %s",
                        (contact_id,)
                    )

                    row = await cursor.fetchone()
                    
                    if row:
                        lastseen = row.get("lastseen")
                        presence[int(contact_id)] = {"seen": int(lastseen)}

        return presence

    def get_geo(self, ip, db_path):
        """
            Получение страны пользователя по его айпи адресу
            Используется во время запуска сессии
        """
        try:
            with geoip2.database.Reader(db_path) as reader:
                response = reader.country(ip)
                return response.country.name or "Localhost Federation"
        except Exception: 
            return "Localhost Federation"
        
    async def generate_user_id(self, db_pool):
        """Генерация id пользователя"""
        async with db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                while True:
                    user_id = secrets.randbelow(2_147_383_647) + 100_000
                    await cursor.execute("SELECT id FROM users WHERE id = %s", (user_id,))
                    if not await cursor.fetchone():
                        return user_id

    async def contact_is_blocked(self, owner_id, contact_id, db_pool):
        """
            По изначальной задумке, данная функция должна проверять, заблокирован ли контакт
            На сервере долгое время не был доделан черный список, хотя управление им было реализовано
            (на деле, это я поленился)

            Вернёт вам true, если контакт заблокирован, иначе false
        """
        # Проверяем наличие контакта
        async with db_pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute("SELECT * FROM contacts WHERE owner_id = %s AND contact_id = %s AND is_blocked = %s", (owner_id, contact_id, True))
                row = await cursor.fetchone()

                # Есди контакт существует и заблокирован, возвращаем true,
                if row:
                    return True
                else: # в ином случае false
                    return False