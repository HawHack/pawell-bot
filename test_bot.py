import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer

import bot


class FakeDelivery:
    def __init__(self):
        self.sent = []
        self.failure = False

    def send(self, item):
        if self.failure and item["channel"] == "max":
            raise RuntimeError("simulated")
        self.sent.append(dict(item))


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "test.sqlite3"
        bot.initialize(self.db)
        self.kb = bot.read_kb()
        self.delivery = FakeDelivery()

    def push(self, event, text, attachments=False):
        bot.accept(self.db, self.kb, event, 42, text, 10, attachments)

    def drain(self):
        while bot.process_one(self.db, self.delivery):
            pass

    def test_ready_form(self):
        question = "Здравствуйте. Фото готовы?"
        self.push(1,question)
        self.drain()
        self.assertEqual([x["channel"] for x in self.delivery.sent],["vk"])
        self.assertEqual(self.delivery.sent[0]["body"],bot.lookup_prompt(bot.LOOKUP_REQUIRED))
        self.push(2,"1. Тестова Анна\n2. Кубок города\n3. qa@example.test")
        self.drain()
        self.assertEqual(self.delivery.sent[-1]["body"],bot.lookup_prompt(("phone",)))
        self.push(3,"+79000000000")
        self.drain()
        self.assertEqual([x["channel"] for x in self.delivery.sent],["vk","vk","max","vk"])
        self.assertIn(question,self.delivery.sent[-2]["body"])
        self.assertEqual(self.delivery.sent[-1]["body"],bot.ACK)

    def test_ready_variants(self):
        for q in ("А видео уже готово?", "Готовы ли фотографии?", "Фото и видео ещё не готовы?",
                  "От 27 го ноября фото еще не готовы?", "Ссылка все равно не пришла",
                  "Письмо так и не пришло", "Где наши фото?", "Съёмка готова?", "Видео без звука"):
            self.assertIn(bot.route(q,self.kb)[1],bot.ORDER_REASONS,q)
        for q in ("Когда будут готовы фотографии?", "Не пришла ссылка на почту",
                  "Как заказать фото?", "Фото с награждения готовы?", "Какие сроки готовности фото?"):
            self.assertEqual(bot.route(q,self.kb)[0],"vk",q)

    def test_short_form_handoff(self):
        self.push(1,"Хочу возврат")
        self.drain()
        self.assertIn("1. ФИО гимнастки:\n2. Мероприятие:\n3. Почта:\n4. Номер телефона:",self.delivery.sent[0]["body"])
        self.push(2,"1. Тестова Анна\n2. Путь таланта\n3. test@example.test\n4. +79000000000")
        self.drain()
        self.assertEqual([x["channel"] for x in self.delivery.sent],["vk","max","vk"])
        self.assertIn("Путь таланта",self.delivery.sent[1]["body"])

    def test_four_lines(self):
        d={}
        self.assertFalse(bot.update_lookup(d,"Тестова Анна\nПуть таланта\ntest@example.test\n+79000000000"))
        self.assertEqual(d["event"],"Путь таланта")
        self.assertIn("1. Мероприятие:",bot.lookup_prompt(("event",)))

    def test_number_form(self):
        d = {}
        self.assertFalse(bot.update_lookup(d, "1. Петрова Анна\n2. Иванова Ольга\n3. 02.05.2025\n4. мяч\n5. Путь таланта\n6. Томск\n7. test@example.test\n8. +79001234567"))
        self.assertEqual((d["athlete"], d["event"], d["parent"]), ("Петрова Анна", "Путь таланта", "Иванова Ольга"))

    def test_not_a_date(self):
        for text in ("+7 (900) 000-01-02", "31.02.2026"):
            details = {}
            bot.update_lookup(details, text)
            self.assertNotIn("date", details)

    def test_no_false_athlete(self):
        for text in ("Гимнастка не получила фото", "ФИО гимнастки: не знаю", "Гимнастка уже выступила"):
            self.assertIn("athlete", bot.update_lookup({}, text))

    def test_cancel_form(self):
        for i, text in enumerate(("Где мой заказ?", "Отменить анкету", "Как заказать фото?"), 1):
            self.push(i, text)
            self.drain()
        self.assertEqual([x["channel"] for x in self.delivery.sent], ["vk"] * 3)
        self.assertIn("в подарок", self.delivery.sent[-1]["body"])

    def test_quiet_dictionary(self):
        for i,t in enumerate(sorted(bot.QUIET_PHRASES)+["Спасииибо!!! 🙏","Да, спасибо большое, окей","Поняла, благодарю вас!","👍🏻❤️","Всё получила, спасибо!"],1):
            self.assertTrue(bot.quiet_reply(t),t)
            self.push(i,t)
        self.drain()
        self.assertFalse(self.delivery.sent)
        with bot.database(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cases").fetchone()[0],0)

    def test_substantive_followups(self):
        for text in ["Да?", "Окей, где фото?", "Спасибо, но видео так и не пришло", "Спасибо, жду уже месяц", "Нет ссылки", "Ничего нет", "Оплатила, спасибо", "Не всё пришло", "Да, верните деньги", "Спасибо, позовите специалиста", "Поняла, а сроки?", "Не нашла", "Жду", "Здравствуйте", "Спасибо 1200", "Ок, а рилс?", "Спасибо, но"]:
            self.assertFalse(bot.quiet_reply(text),text)
        self.push(1,"Спасибо",True)
        self.drain()
        self.assertEqual(self.delivery.sent[0]["channel"],"max")

    def test_short_answer(self):
        for i, t in enumerate(("Да", "Нет.", "Да, всё верно!", "Ага"),1):
            self.push(i,t)
        self.drain()
        self.assertFalse(self.delivery.sent)
        self.push(7, "Да, но деньги списались дважды")
        self.drain()
        self.assertTrue(self.delivery.sent)

    def test_close_fallback(self):
        import max_relay
        from unittest.mock import Mock
        with patch.object(bot, "request_json", side_effect=[RuntimeError(), {"success":True}]) as api:
            max_relay.answer_callback(Mock(max_token="test"), "click", {"_close_mid":"abc","message":{"text":"closed"}})
            self.assertEqual(api.call_args.args[0].method, "PUT")
            self.assertIn("message_id=abc", api.call_args.args[0].full_url)
            self.assertNotIn(b"_close_mid",api.call_args_list[0].args[0].data)

    def test_faq(self):
        cases = [
            ("Где найти фото с награждения или репортажа?", "pawell.ru/pr"),
            ("Где фото с ОФП?", "pawell.ru/ofp"),
            ("Какие сроки по отдаче?", "СРОЧНАЯ СОРТИРОВКА"),
            ("Почему в ссылке только виде, хотя и фото я заказывала?", "по той же ссылке"),
            ("Не пришло письмо со ссылкой", "info@pawell.ru"),
            ("Где посмотреть трансляцию?", "vk.com/pawellru"),
        ]
        for question, expected in cases:
            with self.subTest(question=question):
                channel, answer = bot.route(question, self.kb)
                self.assertEqual(channel, "vk")
                self.assertIn(expected, answer)

    def test_referrals_override_faq(self):
        for question in ("Где фото? Пришло чужое видео", "Деньги списались, какая цена?",
                         "Хочу возврат", "Истёк срок ссылки", "Проверьте мой заказ",
                         "Непонятное сообщение", "a@example.test"):
            with self.subTest(question=question):
                self.assertEqual(bot.route(question, self.kb)[0], "max")

    def test_case_context_dedup_and_faq_during_open_case(self):
        self.push(1, "Деньги списались, подтверждения нет")
        self.push(1, "Деньги списались, подтверждения нет")
        self.drain()
        self.assertEqual([item["channel"] for item in self.delivery.sent], ["vk"])
        self.assertEqual(self.delivery.sent[0]["body"], bot.lookup_prompt(bot.LOOKUP_REQUIRED))
        self.push(2, "a@example.test, +7 (900) 000-00-00, гимнастка Петрова Анна, 21.11, турнир «Тест», город Красноярск https://example.test/private")
        self.push(3, "Какие сроки по отдаче?")
        self.drain()
        card = self.delivery.sent[1]["body"]
        for text in ("Обращение №1", "Петрова Анна", "Город: Красноярск",
                     "a@example.test", "+7 (900) 000-00-00", "https://example.test/private"):
            self.assertIn(text, card)
        self.assertEqual([item["channel"] for item in self.delivery.sent], ["vk", "max", "max", "vk"])
        self.assertIn("Какие сроки по отдаче?", self.delivery.sent[2]["body"])
        self.assertEqual(self.delivery.sent[3]["body"], bot.ACK)
        with bot.database(self.db) as db:
            db.execute("UPDATE cases SET open=0 WHERE id=1")
        self.push(4, "Какие сроки по отдаче?")
        self.drain()
        self.assertIn("СРОЧНАЯ СОРТИРОВКА", self.delivery.sent[-1]["body"])

    def test_no_false_ack_on_failed_max_and_manual_retry(self):
        self.push(1, "Есть нестандартный вопрос")
        self.delivery.failure = True
        self.drain()
        self.assertEqual([(item["channel"], item["body"]) for item in self.delivery.sent],
                         [("vk", bot.HANDOFF_DELAY)])
        with bot.database(self.db) as db:
            self.assertEqual(db.execute("SELECT state FROM outbox WHERE channel='max'").fetchone()[0], "failed")
            db.execute("UPDATE outbox SET state='pending' WHERE channel='max'")
        self.delivery.failure = False
        self.drain()
        self.assertEqual(self.delivery.sent[-1]["body"], bot.ACK)

    def test_attachments_and_pending_faq(self):
        self.push(1, "Где фото с награждения?")
        self.push(2, "Где фото с награждения?", attachments=True)
        self.drain()
        self.assertEqual([item["channel"] for item in self.delivery.sent], ["vk", "max", "vk"])
        self.assertIn("вложение", self.delivery.sent[1]["body"])
        self.assertEqual(self.delivery.sent[2]["body"], bot.ACK)

    def test_api_requests(self):
        delivery = bot.Delivery("vk-test", "5.199", "max-test", -12)
        with patch("bot.request_json", return_value={"message": {"body": {"mid": "test"}}}) as api:
            delivery.send(dict(channel="max", body="test"))
            request = api.call_args.args[0]
            self.assertEqual(parse_qs(urlparse(request.full_url).query)["chat_id"], ["-12"])
            self.assertEqual(request.get_header("Authorization"), "max-test")
            self.assertEqual(json.loads(request.data), {"text": "test"})
        with patch("bot.request_json", return_value={"response": 123}) as api:
            payload = dict(channel="vk", peer=42, event=8, body="ответ")
            delivery.send(payload)
            delivery.send(payload)
            first, second = [parse_qs(call.args[0].data.decode()) for call in api.call_args_list]
            self.assertEqual(first["random_id"], second["random_id"])
            self.assertEqual(first["message"], ["ответ"])
        with patch("bot.request_json", return_value={"chat_id": -12, "type": "channel"}):
            with self.assertRaises(RuntimeError):
                delivery.check_max_chat()

    def test_first_automatic_vk_reply_introduces_edipash_in_the_same_message(self):
        self.push(1, "Где найти фото с награждения?")
        self.push(2, "Какие сроки по отдаче?")
        bot.accept(self.db, self.kb, 3, 43, "Хочу вернуть деньги", 10)
        delivery = bot.Delivery("vk-test", "5.199", "max-test", -12)
        with patch("bot.request_json", return_value={"response": 123}) as api:
            while bot.process_one(self.db, delivery):
                pass
        messages = [parse_qs(call.args[0].data.decode())["message"][0] for call in api.call_args_list]
        self.assertEqual(len(messages), 3)
        self.assertTrue(messages[0].startswith(bot.INTRODUCTION + "\n\n"))
        self.assertEqual(messages[0].count("Здравствуйте"), 1)
        self.assertIn("pawell.ru/pr", messages[0])
        self.assertNotIn(bot.INTRODUCTION, messages[1])
        self.assertIn("СРОЧНАЯ СОРТИРОВКА", messages[1])
        self.assertTrue(messages[2].startswith(bot.INTRODUCTION + "\n\n"))
        self.assertEqual(messages[2].count("Здравствуйте"), 1)
        self.assertIn("ФИО гимнастки", messages[2])

    def test_http_callback(self):
        handler = bot.callback_handler(self.db, self.kb, 10, "fixture-secret", "confirm-test")
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            address = f"http://127.0.0.1:{server.server_port}/vk"

            def post(payload):
                request = Request(address, data=json.dumps(payload).encode())
                with urlopen(request, timeout=2) as response:
                    return response.read().decode()

            try:
                confirm = dict(group_id=10, type="confirmation", secret="fixture-secret")
                self.assertEqual(post(confirm), "confirm-test")
                for invalid in (dict(confirm, secret="wrong"), dict(confirm, group_id=999)):
                    with self.assertRaises(HTTPError) as result:
                        post(invalid)
                    self.assertEqual(result.exception.code, 403)
                msg = dict(id=1, peer_id=42, from_id=42, text="Где фото с награждения?")
                event = dict(confirm, type="message_new", object={"message": msg})
                self.assertEqual(post(event), "ok")
                self.assertEqual(post(event), "ok")
                msg.update(id=2, from_id=-10, out=1)
                self.assertEqual(post(event), "ok")
                self.drain()
                self.assertEqual(len(self.delivery.sent), 1)
                self.assertIn("pawell.ru/pr", self.delivery.sent[0]["body"])
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()

