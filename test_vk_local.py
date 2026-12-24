import tempfile
import threading
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import bot
import vk_local


class LocalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite3"
        bot.initialize(self.path)
        self.kb = bot.read_kb()

    def update(self, number, message, **fields):
        return {"group_id": 10, "type": "message_new",
                "object": {"message": {"id": number, "peer_id": 42, "from_id": 42,
                                       "text": message, **fields}}}

    def test_keyboard_rejection(self):
        from urllib.parse import parse_qs
        d = bot.Delivery("test","5.199","test",-12)
        for code in (911,912,100,901):
            with patch("bot.request_json",side_effect=[{"error":{"error_code":code,"error_msg":"keyboard"}},{"response":23}]) as api:
                item = dict(channel="vk",event=1,peer=42,body="Ответ")
                if code == 901:
                    with self.assertRaises(RuntimeError):
                        d.send(item)
                    self.assertEqual(api.call_count,1)
                    continue
                d.send(item)
                a,b=[parse_qs(call.args[0].data.decode()) for call in api.call_args_list]
                self.assertEqual(a["random_id"],b["random_id"])
                self.assertNotIn("keyboard",b)
                self.assertIn(bot.SPECIALIST,b["message"][0])

    def test_specialist_button_uses_selected_question_once(self):
        import json
        from urllib.parse import parse_qs

        delivery = bot.Delivery("test", "5.199", "test", -12)
        with patch("bot.request_json", return_value={"response": 12}) as api:
            for number, question in enumerate(("Где фото с награждения?", "Когда будут готовы фото?"), 1):
                vk_local.handle_update(self.path, self.kb, 10, self.update(number, question), "max")
                self.assertTrue(bot.process_one(self.path, delivery))
            params = parse_qs(api.call_args_list[0].args[0].data.decode())
            action = json.loads(params["keyboard"][0])["buttons"][0][0]["action"]
            self.assertEqual(action["label"], "Позвать специалиста")
            for number in (3, 4):
                click = self.update(number, action["label"], payload=action["payload"])
                vk_local.handle_update(self.path, self.kb, 10, click, "max")
            with bot.database(self.path) as db:
                pending = db.execute("SELECT * FROM outbox WHERE state='pending'").fetchall()
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["channel"], "max")
                self.assertIn("Где фото с награждения?", pending[0]["body"])
                self.assertTrue(pending[0]["ack"])

    def test_specialist_after_partial_delivery_collects_details_before_max(self):
        delivery = Mock()
        question = "Почему пришло только видео?"
        for number, text in enumerate((question, bot.SPECIALIST, bot.SPECIALIST), 1):
            vk_local.handle_update(self.path, self.kb, 10, self.update(number, text), "max")
            while bot.process_one(self.path, delivery):
                pass
        sent = [call.args[0] for call in delivery.send.call_args_list]
        self.assertEqual([item["channel"] for item in sent], ["vk", "vk"])
        self.assertIn("ФИО гимнастки", sent[1]["body"])
        details = ("Гимнастка Анна Тестова. Дата 12 ноября. Турнир «Тест». Город Томск. "
                   "Почта qa@example.test. Телефон +7 900 000 00 00.")
        vk_local.handle_update(self.path, self.kb, 10, self.update(4, details), "max")
        self.assertTrue(bot.process_one(self.path, delivery))
        card = delivery.send.call_args.args[0]
        self.assertEqual(card["channel"], "max")
        self.assertIn(question, card["body"])
        self.assertIn("Анна Тестова", card["body"])
        self.assertTrue(bot.process_one(self.path, delivery))
        self.assertEqual(delivery.send.call_args.args[0]["body"], bot.ACK)

    def test_order_collects_only_missing_fields_then_acknowledges_once(self):
        questions = (
            "Где найти фото с награждения?",
            "Хочу возврат. Почта test@example.test.",
            "Гимнастка Анна Тестова, дата 12 ноября.",
            "Где найти фото с награждения?",
            "Турнир «Тест», город Томск. Телефон +7 900 000 00 00.",
            "Дополню: выступление было утром.",
        )
        delivery = Mock()
        for i, text in enumerate(questions, 1):
            event = self.update(i, text)
            vk_local.handle_update(self.path, self.kb, 10, event)
            vk_local.handle_update(self.path, self.kb, 10, event)
            while bot.process_one(self.path, delivery):
                pass
        items = [call.args[0] for call in delivery.send.call_args_list]
        answers = [item["body"] for item in items if item["channel"] == "vk"]
        self.assertEqual(len(answers), 5)
        self.assertIn("pawell.ru/pr", answers[0])
        self.assertIn("ФИО гимнастки", answers[1])
        self.assertNotIn("Email", answers[1])
        for reply in answers[2:4]:
            self.assertIn("Мероприятие", reply)
            self.assertNotIn("ФИО гимнастки", reply)
        self.assertEqual(answers[4], bot.ACK)
        cards = [item["body"] for item in items if item["channel"] == "local"]
        self.assertEqual(len(cards), 2)
        for field in ("Хочу возврат", "Анна Тестова", "12 ноября", "Тест", "Томск", "test@example.test"):
            self.assertIn(field, cards[0])

    def test_order_with_full_details_skips_questions(self):
        vk_local.handle_update(self.path, self.kb, 10, self.update(
            1, "Хочу возврат. Телефон +7 900 000 00 00. Гимнастка Анна Тестова. "
               "Дата 12 ноября. Турнир «Тест». Город Томск. Почта qa@example.test."))
        delivery = Mock()
        while bot.process_one(self.path, delivery):
            pass
        self.assertEqual([call.args[0]["channel"] for call in delivery.send.call_args_list], ["local", "vk"])
        self.assertEqual(delivery.send.call_args.args[0]["body"], bot.ACK)

    def test_cannot_forward_without_athlete_if_client_does_not_know(self):
        delivery = Mock()
        for i, question in enumerate(("Деньги списались, подтверждения нет", "Не помню данные заказа"), 1):
            vk_local.handle_update(self.path, self.kb, 10, self.update(i, question))
            while bot.process_one(self.path, delivery):
                pass
        items = [call.args[0] for call in delivery.send.call_args_list]
        self.assertEqual([item["channel"] for item in items], ["vk", "vk"])
        self.assertIn("ФИО гимнастки", items[-1]["body"])
        self.assertNotIn(bot.ACK, items[-1]["body"])

    def test_public_sources_and_lost_link_search(self):
        for text in ("Я не могу найти ссылку на материалы", "Где искать письмо со ссылкой?",
                     "Потеряла ссылку"):
            mode, reply = bot.route(text, self.kb)
            self.assertEqual(mode, "vk")
            for fragment in ("строку поиска", "info@pawell.ru", "«Спам»", "«Рассылки»"):
                self.assertIn(fragment, reply)
        mode, reply = bot.route("Не могу найти ссылку на трансляцию", self.kb)
        self.assertEqual(mode, "vk")
        self.assertLess(reply.index("https://vk.com/pawellru"), reply.index("https://max.ru/"))
        self.assertNotIn("telegram", reply.lower())
        self.assertEqual(bot.route("Проверила спам, но письма нет", self.kb)[0], "max")
        for row in self.kb.values():
            for sample in row.get("replies", []):
                self.assertNotIn("t.me/", sample["reply"])

    def test_mail_help_after_contact_with_open_case(self):
        questions = (
            "У меня нестандартный вопрос.",
            "Почта test@example.test. Гимнастка Анна Тестова, 12 ноября, Томск.",
            "Здравствуйте! Не пришло письмо со ссылкой на материалы. Подскажите, что проверить на почте?",
            "Проверила спам, но не пришло письмо со ссылкой. Почта та же.",
        )
        delivery = Mock()
        for event, question in enumerate(questions, 1):
            vk_local.handle_update(self.path, self.kb, 10, self.update(event, question))
            while bot.process_one(self.path, delivery):
                pass
        delivered = [call.args[0] for call in delivery.send.call_args_list]
        answers = [item["body"] for item in delivered if item["channel"] == "vk"]
        self.assertEqual(answers, [bot.ACK])
        self.assertIn("Проверила спам", delivered[-1]["body"])
        self.assertEqual(delivered[-1]["channel"], "local")

    def test_new_and_edited_faq_stay_quiet_while_case_stays_open(self):
        delivery = Mock()
        question = "Здравствуйте, когда будут готовы фото с пути таланта?"
        for event in (self.update(1, "У меня необычный вопрос."),
                      self.update(2, question),
                      self.update(3, "Пока уточню детали.")):
            vk_local.handle_update(self.path, self.kb, 10, event)
        for id in (1, 2, 3, 3, 4):
            edited = self.update(id, question)
            edited["type"] = "message_edit"
            vk_local.handle_update(self.path, self.kb, 10, edited)
        while bot.process_one(self.path, delivery):
            pass
        answers = [call.args[0] for call in delivery.send.call_args_list
                   if call.args[0]["channel"] == "vk"]
        self.assertEqual([item["body"] for item in answers], [bot.ACK])
        with bot.database(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cases WHERE open=1").fetchone()[0], 1)

    def test_eta_and_order_questions_become_supplements_while_case_stays_open(self):
        delivery = Mock()
        questions = ("У меня нестандартный вопрос.",
                     "Здравствуйте, когда будут готовы фото с пути таланта?",
                     "Как можно заказать фото и видео выступления?")
        for i, question in enumerate(questions, 1):
            vk_local.handle_update(self.path, self.kb, 10, self.update(i, question), handoff_channel="max")
            while bot.process_one(self.path, delivery):
                pass
        items = [call.args[0] for call in delivery.send.call_args_list]
        self.assertEqual([(item["event"], item["channel"]) for item in items],
                         [(1, "max"), (1, "vk"), (2, "max"), (3, "max")])
        self.assertIn(questions[1], items[2]["body"])
        self.assertIn(questions[2], items[3]["body"])

    def test_waiting_for_another_order_keeps_payment_case_and_data_separate(self):
        questions = (
            "Деньги списались, подтверждения нет.",
            "Почта first@example.test. Телефон +7 900 000 00 11. Гимнастка Анна Тестова. Дата 12 ноября. "
            "Турнир «Первый». Город Томск. https://example.test/first",
            "Как можно заказать фото и видео выступления?",
            "Добрый день! Очень ждём ссылку с выступления в Кстово, заказ на Иванову Софию. Спасибо",
            "Почта second@example.test. Телефон +7 900 000 00 22. Дата 20 ноября. Турнир «Второй».",
        )
        delivery = Mock()
        for event, question in enumerate(questions, 1):
            vk_local.handle_update(self.path, self.kb, 10, self.update(event, question),
                                   handoff_channel="max")
            while bot.process_one(self.path, delivery):
                pass
        items = [call.args[0] for call in delivery.send.call_args_list]
        by_event = {i: [item for item in items if item["event"] == i] for i in range(1, 6)}
        for event in (3, 4, 5):
            self.assertEqual([item["channel"] for item in by_event[event]], ["max"])
            self.assertEqual(by_event[event][0]["case_id"], by_event[2][0]["case_id"])
            self.assertIn(questions[event - 1], by_event[event][0]["body"])

    def test_general_wait_gets_eta_without_opening_case(self):
        mode, reply = bot.route("Добрый вечер! Ждём фотографии.", self.kb)
        self.assertEqual(mode, "vk")
        self.assertIn("СРОЧНАЯ СОРТИРОВКА", reply)
        self.assertIn("info@pawell.ru", reply)

    def test_refund_form_and_explicitly_unknown_field(self):
        delivery = Mock()
        questions = (
            "Здравствуйте! Не понравилось видео, хочу сделать возврат!",
            "1. ФИО гимнастки: Мария Тестова\n2. ФИО родителя: Тестова Ольга Ивановна\n3. Дата выступления: 02.02.2026\n"
            "3. Вид программы или снаряд: мяч\n4. Мероприятие: Новый талант\n"
            "5. Город: Томск\n6. Email из заказа: test@example.test\n7. Телефон из заказа: не знаю",
        )
        for i, question in enumerate(questions, 1):
            vk_local.handle_update(self.path, self.kb, 10, self.update(i, question))
            while bot.process_one(self.path, delivery):
                pass
        items = [call.args[0] for call in delivery.send.call_args_list]
        self.assertEqual([item["channel"] for item in items], ["vk", "local", "vk"])
        for phrase in ("Мария Тестова", "Новый талант", "test@example.test", "мяч",
                       "Телефон из заказа: не указано", "ВОПРОС КЛИЕНТА"):
            self.assertIn(phrase, items[1]["body"])
        card = items[1]["body"]
        self.assertTrue(card.startswith("Обращение №1 · Тестова Ольга Ивановна\n\n"))
        self.assertIn("ГИМНАСТКА\n\nМария Тестова\n\n🏆 ВЫСТУПЛЕНИЕ\n\nДата:", card)
        headings = ("ВОПРОС КЛИЕНТА", "ГИМНАСТКА", "ВЫСТУПЛЕНИЕ", "ДАННЫЕ ЗАКАЗА")
        positions = [card.index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(items[2]["body"], bot.ACK)

    def test_unlabelled_lines_store_name_event_and_do_not_swallow_date_as_phone(self):
        details = {}
        remaining = bot.update_lookup(details, "+899999999\n02.02.2026\nНовый талант\nМария Тестова")
        self.assertEqual(details, {"date": "02.02.2026", "event": "Новый талант", "athlete": "Мария Тестова"})
        self.assertEqual(remaining, ("city", "email", "phone"))

    def test_status_reaches_vk(self):
        vk_local.handle_update(self.path, self.kb, 10, self.update(1, "Почему только видео?"))
        delivery = Mock()
        self.assertTrue(bot.process_one(self.path, delivery))
        item = delivery.send.call_args.args[0]
        self.assertEqual(item["channel"], "vk")
        self.assertIn("по той же ссылке", item["body"])

    def test_poll_key_refresh_and_resume(self):
        vk = Mock()
        first = {"ts": "100", "key": "initial"}
        refreshed = {"ts": "200", "key": "new"}
        vk.server.return_value = refreshed
        stop = threading.Event()
        self.assertIsNone(vk_local.read_cursor(self.path, 10))
        vk_local.save_cursor(self.path, 10, "99")

        def wait(server, cursor):
            if server == first:
                self.assertEqual(cursor, "99")
                return {"failed": 2}
            self.assertEqual(cursor, "99")
            stop.set()
            return {"ts": "101", "updates": [self.update(1, "Какие сроки по отдаче?")]}

        vk.wait.side_effect = wait
        with patch("vk_local.LocalDelivery"), patch("bot.worker"):
            vk_local.listen(self.path, self.kb, vk, 10, first, stop)
        self.assertEqual(vk_local.read_cursor(self.path, 10), "101")
        vk.server.assert_called_once_with(10)

    def test_enable_keeps_previous_events(self):
        vk = vk_local.VK("fake")
        existing = {"is_enabled": 1, "events": {"message_new": 0, "message_allow": 1}}
        with patch.object(vk, "call", side_effect=[existing, 1]) as api:
            vk.enable(10)
            self.assertEqual(api.call_args.kwargs["message_allow"], 1)
            self.assertEqual(api.call_args.kwargs["message_new"], 1)
            self.assertEqual(api.call_args.kwargs["message_edit"], 1)

    def test_never_calls_max_in_local_mode(self):
        with patch("bot.Delivery") as api:
            delivery = vk_local.LocalDelivery(vk_local.VK("fake"))
            with patch("builtins.print"):
                delivery.send({"channel": "local", "case_id": 1})
            api.return_value.send.assert_not_called()
            delivery.send({"channel": "vk", "body": "ответ"})
            api.return_value.send.assert_called_once()


    def test_vk_order_case_delivers_to_max_then_confirms_in_vk(self):
        delivery = Mock()
        questions = (
            "Деньги списались, подтверждения нет",
            "Почта qa@example.test. Телефон +7 900 000 00 00. Гимнастка Анна Тестова. Дата 12 ноября. "
            "Турнир «Тест MAX». Город Томск. https://example.test/private",
            "Уточнение: выступление было утром.",
        )
        for i, question in enumerate(questions, 1):
            evt = self.update(i, question)
            vk_local.handle_update(self.path, self.kb, 10, evt, handoff_channel="max")
            vk_local.handle_update(self.path, self.kb, 10, evt, handoff_channel="max")
            while bot.process_one(self.path, delivery):
                pass
        items = [call.args[0] for call in delivery.send.call_args_list]
        self.assertEqual([item["channel"] for item in items], ["vk", "max", "vk", "max"])
        self.assertEqual(items[0]["body"], bot.lookup_prompt(bot.LOOKUP_REQUIRED))
        self.assertIn("qa@example.test", items[1]["body"])
        self.assertIn("https://example.test/private", items[1]["body"])
        self.assertIn("Анна Тестова", items[1]["body"])
        self.assertEqual(items[2]["body"], bot.ACK)

    def test_discover_uses_only_group_additions_and_does_not_choose(self):
        updates = {"updates": [
            {"update_type": "bot_added", "chat_id": -123, "is_channel": False},
            {"update_type": "bot_added", "chat_id": -456, "is_channel": True},
        ]}
        with patch("vk_local.setting", side_effect=lambda name: "token" if name == "MAX_TOKEN" else ""), \
             patch("bot.request_json", side_effect=[{"subscriptions": []}, updates]) as api, \
             patch("builtins.print") as report:
            vk_local.discover_max_chats()
            self.assertIn("-123", report.call_args.args[0])
            self.assertNotIn("-456", report.call_args.args[0])
            self.assertTrue(all(request.args[0].get_method() == "GET" for request in api.call_args_list))

    def test_discover_leaves_existing_webhook_untouched(self):
        with patch("vk_local.setting", side_effect=lambda name: "token" if name == "MAX_TOKEN" else ""), \
             patch("bot.request_json", return_value={"subscriptions": [{"url": "https://example.test"}]}) as api:
            with self.assertRaisesRegex(vk_local.VKError, "уже есть вебхук"):
                vk_local.discover_max_chats()
            api.assert_called_once()


