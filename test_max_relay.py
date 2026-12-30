import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs
import json

import bot
import max_relay


class MaxReplyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "reply.sqlite"
        bot.initialize(self.path)
        self.delivery = bot.Delivery("vk-test", "5.199", "max-test", -12)

    def test_followups_and_context(self):
        kb = bot.read_kb()
        for i,t in enumerate(("Да","Спасибо большое","Окей","Да, спасибо большое, окей"),1):
            bot.accept(self.path,kb,i,42,t,123)
        self.assertFalse(bot.process_one(self.path,self.delivery))
        bot.accept(self.path,kb,10,42,"Второй день, категория С, 2018 года",123)
        history = [{"id":i,"date":ts,"text":t,"out":out,"peer_id":42} for i,ts,t,out in [
            (10,30000,"Второй день",0),(4,29500,"Да",0),(3,16000,"Фотографии награждений?",1),(2,12000,"Альбомов всего три",0)]]
        profile={"response":[dict(id=42,last_name="Тестова",first_name="Анна")]}
        with patch("bot.request_json",side_effect=[{"response":{"items":history}},profile,{"message":{"body":{"mid":"orig"}}},{"response":1}]) as api:
            while bot.process_one(self.path,self.delivery): pass
            body=json.loads(api.call_args_list[2].args[0].data)["text"]
            self.assertTrue(body.startswith("Обращение №1 · Тестова Анна"))
            self.assertIn("Фотографии награждений?",body)
            self.assertIn("Альбомов всего три",body)
        for i,t in enumerate(("Да","Спасибо большое","Окей","Поняла, благодарю вас","👍🏻","Второй день был, категория С, 2018 года"),11):
            bot.accept(self.path,kb,i,42,t,123)
            with patch("bot.request_json",side_effect=[{"message":{"body":{"mid":str(i)}}}]) as api:
                while bot.process_one(self.path,self.delivery): pass
                payload=json.loads(api.call_args_list[0].args[0].data)
                self.assertEqual(payload["link"],{"type":"reply","mid":"orig"})
                self.assertIn(t,payload["text"])
                self.assertEqual(api.call_count,1)
                self.assertNotIn("attachments", payload)

    def test_batch(self):
        self.add_case()
        kb = bot.read_kb()
        for i, text in enumerate(("На почте письма нет", "Спасибо 😊"), 2):
            bot.accept(self.path, kb, i, 42, text, 123)
        with bot.database(self.path) as db:
            rows = db.execute("SELECT case_id,body FROM outbox WHERE channel='max' ORDER BY id").fetchall()
            self.assertEqual([r[0] for r in rows], [1,1])
            self.assertIn("На почте письма нет", rows[1][1])
            self.assertIn("Спасибо 😊", rows[1][1])
            db.execute("UPDATE outbox SET state='sent' WHERE ack=1")
        self.assertFalse(bot.process_one(self.path,self.delivery,batch=True))
        with bot.database(self.path) as db:
            db.execute("UPDATE followup_batches SET ready=0")
        with patch("bot.request_json",return_value={"message":{"body":{"mid":"new"}}}):
            self.assertTrue(bot.process_one(self.path,self.delivery,batch=True))

    def test_close_before_batch(self):
        self.add_case()
        bot.accept(self.path, bot.read_kb(), 2, 42, "Спасибо", 123)
        with bot.database(self.path) as db:
            self.assertTrue(bot.close_case(db, 1))
            self.assertFalse(db.execute("SELECT 1 FROM followup_batches").fetchone())
        self.assertFalse(bot.process_one(self.path, self.delivery))

    def test_price(self):
        self.assertIn("в корзине Wfolio", str(bot.route("Добрый день! Подскажите, пожалуйста, стоимость снимка с награждения?", bot.read_kb())))

    def add_case(self):
        bot.accept(self.path, bot.read_kb(), 1, 42, "Прошу помочь с необычным вопросом.", 123)

    def reply(self, **changes):
        fields = {"sender": {"is_bot": False, "user_id": 321}, "recipient": {"chat_id": -12, "chat_type": "chat"},
                  "body": {"mid": "operator-message", "text": "Готовый ответ оператором."},
                  "link": {"type": "reply", "message": {"mid": "card-message"}}}
        fields.update(changes)
        return {"update_type": "message_created", "message": fields}

    def test_context_filters_form_and_shows_conversation_in_order(self):
        kb = bot.read_kb()
        bot.accept(self.path, kb, 10, 42, "Хочу возврат", 123)
        bot.accept(self.path, kb, 14, 42, "Гимнастка Анна Тестова, 12 ноября, турнир «Кубок», город Томск. a@example.test +7 900 000 00 00", 123)
        with bot.database(self.path) as db:
            item = db.execute("SELECT * FROM outbox WHERE channel='max'").fetchone()
        messages = [
            (14, 0, "a@example.test"), (13, 0, "Мы проверили папку."),
            (12, 1, "Чтобы специалист нашёл вашу съёмку, заполните, пожалуйста, одним сообщением"),
            (11, 1, "Проверьте папку."), (10, 0, "Хочу возврат"),
            (9, 1, bot.INTRODUCTION + "\n\nСрок три недели."),
        ]
        history = [dict(id=i, peer_id=42, date=10000+i, out=out, text=text) for i,out,text in messages]
        with patch("bot.request_json", return_value={"response": {"items": history}}):
            card = bot.add_context(self.path, item, self.delivery)["body"]
        context = card.split("КОНТЕКСТ ПЕРЕПИСКИ")[1].split("🤸")[0]
        self.assertLess(context.index("Эдипаш"), context.index("Сотрудник"))
        self.assertLess(context.index("Сотрудник"), context.index("Клиент"))
        for text in ("a@example.test", "заполните", "Хочу возврат"):
            self.assertNotIn(text, context)

    def test_confirmed_reply_is_sent_once_to_the_correct_vk_dialogue(self):
        self.add_case()

        def click(payload, mid, actor=321):
            return max_relay.store_events(self.path, -12, [{
                "update_type": "message_callback",
                "callback": {"callback_id": payload, "user": {"is_bot": False, "user_id": actor},
                             "payload": payload},
                "message": {"body": {"mid": mid}, "recipient": {"chat_id": -12, "chat_type": "chat"}},
            }])

        with patch("bot.request_json", side_effect=[
            {"response": {"items": []}},
            {"response": [{"id": 42, "first_name": "Иван", "last_name": "Тестов"}]},
            {"message": {"body": {"mid": "card-message"}}}, {"response": 123},
            {"message": {"body": {"mid": "preview"}}}, {"response": 124},
            {"message": {"body": {"mid": "receipt"}}},
        ]) as api:
            self.assertTrue(bot.process_one(self.path, self.delivery))
            payload = json.loads(api.call_args_list[2].args[0].data)
            card = payload["text"]
            buttons = payload["attachments"][0]["payload"]["buttons"]
            self.assertEqual(buttons[0][0]["payload"], "reply:1")
            self.assertEqual(buttons[1][0]["payload"], "close:1")
            self.assertNotIn(r"\n", card)
            for part in ("ВОПРОС КЛИЕНТА", "КЛИЕНТ ВК", "Обращение №1 · Тестов Иван", "sel=42"):
                self.assertIn(part, card)

            self.assertTrue(bot.process_one(self.path, self.delivery))  # Client acknowledgement.
            operator_reply = self.reply(sender={"is_bot": False, "user_id": 321})
            max_relay.store_events(self.path, -12, [operator_reply])
            self.assertFalse(bot.process_one(self.path, self.delivery))
            self.assertIn("Ответьте на эту карточку", click("reply:1", "card-message")[0][1]["notification"])
            max_relay.store_events(self.path, -12, [operator_reply, operator_reply])
            self.assertTrue(bot.process_one(self.path, self.delivery))
            self.assertFalse(bot.process_one(self.path, self.delivery))
            preview = json.loads(api.call_args.args[0].data)
            self.assertIn("Готовый ответ оператором.", preview["text"])
            confirm = preview["attachments"][0]["payload"]["buttons"][0][0]["payload"]
            self.assertIn("только автор", click(confirm, "preview", actor=999)[0][1]["notification"])
            self.assertFalse(bot.process_one(self.path, self.delivery))
            self.assertIn("Поставлено", click(confirm, "preview")[0][1]["message"]["text"])
            self.assertIn("уже обработан", click(confirm, "preview")[0][1]["notification"])
            self.assertTrue(bot.process_one(self.path, self.delivery))
            fields = parse_qs(api.call_args.args[0].data.decode())
            self.assertEqual(fields["peer_id"], ["42"])
            self.assertEqual(fields["message"], ["Готовый ответ оператором."])
            self.assertTrue(bot.process_one(self.path, self.delivery))
            self.assertIn("Ответ отправлен в ВК", json.loads(api.call_args.args[0].data)["text"])
            self.assertFalse(bot.process_one(self.path, self.delivery))

    def test_ignores_ordinary_messages_forwards_unmapped_cards_files_and_other_chats(self):
        with bot.database(self.path) as db:
            db.execute("INSERT INTO max_cards VALUES(-12,'card-message',42,1)")
        events = [
            self.reply(link=None),
            self.reply(link={"type": "forward", "message": {"mid": "card-message"}}),
            self.reply(link={"type": "reply", "message": {"mid": "old-card"}}),
            self.reply(recipient={"chat_id": -99, "chat_type": "chat"}),
            self.reply(sender={"is_bot": True}),
            self.reply(body={"mid": "with-attachment", "text": "Файл", "attachments": [{"type": "file"}]}),
        ]
        max_relay.store_updates(self.path, -12, {"marker": 5, "updates": events})
        with bot.database(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_close_requires_the_matching_card_and_leaves_other_cases_and_operator_replies(self):
        with bot.database(self.path) as db:
            db.execute("INSERT INTO cases(id,peer,reason) VALUES (1,42,'payment'), (2,42,'refund')")
            db.execute("INSERT INTO max_cards VALUES(-12,'card-message',42,1)")
            bot.enqueue(db, 14, 42, "vk", "Автоответ", case_id=1)
            bot.enqueue(db, 15, 42, "vk", "Ответ по другому обращению", case_id=2)
        message = {"recipient": {"chat_id": -12, "chat_type": "chat"},
                   "body": {"mid": "card-message", "text": "Данные карточки"}}
        callback = {"callback_id": "click", "user": {"is_bot": False}, "payload": "close:1"}
        valid = {"update_type": "message_callback", "callback": callback, "message": message}
        invalid = [
            {**valid, "callback": {**callback, "payload": "close:2"}},
            {**valid, "callback": {**callback, "user": {"is_bot": True}}},
            {**valid, "message": {**message, "recipient": {"chat_id": -99, "chat_type": "chat"}}},
            {**valid, "message": {**message, "body": {"mid": "unknown"}}},
        ]
        answers = []

        def answer(click, payload):
            with bot.database(self.path) as db:
                self.assertEqual(db.execute("SELECT open FROM cases WHERE id=1").fetchone()[0], 0)
            answers.append((click, payload["message"]))

        max_relay.store_updates(self.path, -12, {"marker": 1, "updates": [self.reply(), *invalid]}, answer)
        with bot.database(self.path) as db:
            self.assertEqual(db.execute("SELECT sum(open) FROM cases").fetchone()[0], 2)
        self.assertEqual(answers, [])
        max_relay.store_updates(self.path, -12, {"marker": 2, "updates": [valid, valid]}, answer)
        self.assertEqual(len(answers), 2)
        for click, edit in answers:
            self.assertEqual(click, "click")
            self.assertEqual(edit["attachments"], [])
            self.assertEqual(edit["text"], "✅ Обращение №1 закрыто\n\nДанные карточки")
        with bot.database(self.path) as db:
            self.assertEqual([row[0] for row in db.execute("SELECT open FROM cases ORDER BY id")], [0, 1])
            self.assertEqual([row[0] for row in db.execute("SELECT state FROM outbox ORDER BY id")],
                             ["cancelled", "pending", "cancelled"])

    def test_next_issue_creates_a_new_case_after_close(self):
        self.add_case()
        with bot.database(self.path) as db:
            self.assertTrue(bot.close_case(db, 1))
        bot.accept(self.path, bot.read_kb(), 2, 42, "Прошу помочь с необычным вопросом.", 123)
        with bot.database(self.path) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT id,open FROM cases ORDER BY id")],
                             [(1, 0), (2, 1)])

