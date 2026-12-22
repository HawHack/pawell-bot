import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import bot
import vk_local


MESSAGES = json.loads("[[\"Где найти фото с награждения?\",\"/pr\"],[\"ГДЕ ФОТО С НАГРАЖДЕНИЯ?! 📸\",\"/pr\"],[\"Где фотки с награждения\",\"/pr\"],[\"Фоторепортаж уже выложили?\",\"/pr\"],[\"где фота с награждения\",\"/pr\"],[\"Как купить отдельные кадры?\",\"галерее Wfolio\"],[\"Где фото с ОФП?\",\"/ofp\"],[\"Примеры фото есть?\",\"/ph\"],[\"Где трансляция?\",\"vk.com/pawellru\"],[\"Где посмотреть запись соревнований?\",\"vk.com/pawellru\"],[\"Сколько стоит съёмка?\",\"посмотрите цены\"],[\"Как заказать фото?\",\"корзину\"],[\"Можно заказать съёмку после выступления?\",\"/pr\"],[\"Есть срочная обработка фото?\",\"срочная обработка\"],[\"Будете снимать на соревнованиях?\",\"Ближайшие\"],[\"Где стартовые списки?\",\"организатора\"],[\"Какие сроки по отдаче?\",\"СРОЧНАЯ СОРТИРОВКА\"],[\"КОГДА ФОТО БУДУТ ГОТОВЫ\",\"СРОЧНАЯ СОРТИРОВКА\"],[\"когда фотки будут\",\"СРОЧНАЯ СОРТИРОВКА\"],[\"Почему в ссылке только виде, хотя и фото я заказывала?\",\"той же ссылке\"],[\"Видео есть,\\nа фото пока нет 😢\",\"той же ссылке\"],[\"В папке видос есть а фоток нет\",\"той же ссылке\"],[\"Не пришло письмо со ссылкой\",\"info@pawell.ru\"],[\"Не пришла ссылка на почту\",\"info@pawell.ru\"],[\"Ссылка\\nне открывается\",\"адресную строку браузера\"],[\"не могу скачать видео\",\"max\"],[\"Деньги списались, подтверждения нет\",\"max\"],[\"Чек есть но оплата не прошла\",\"max\"],[\"Хочу вернуть деньги\",\"max\"],[\"Срок действия ссылки истёк\",\"max\"],[\"По ссылке пришло чужое видео\",\"max\"],[\"Видео не моё, там другая девочка\",\"max\"],[\"Проверьте, было ли снято второе выступление\",\"max\"],[\"Когда мой заказ будет готов?\",\"max\"],[\"Когда будет рилс?\",\"max\"],[\"Где фото с награждения и где трансляция?\",\"max\"],[\"Добрый день! 👋\",\"max\"],[\"???\",\"max\"],[\"oi@example.test\",\"max\"],[\"8 900 000-00-00\",\"max\"],[\"https://example.test/private\",\"max\"],[\"[сообщение без текста]\",\"max\"]]")


class MessageFormats(unittest.TestCase):
    def test_all_wordings(self):
        kb = bot.read_kb()
        for question, expected in MESSAGES:
            with self.subTest(question=question):
                channel, answer = bot.route(question, kb)
                if expected == "max":
                    self.assertEqual(channel, "max")
                else:
                    self.assertEqual(channel, "vk")
                    self.assertIn(expected, answer)

    def test_media_forward_and_reply_go_to_local_queue(self):
        kb = bot.read_kb()
        formats = [
            {"attachments": [{"type": kind, kind: {}}]}
            for kind in ("photo", "audio_message", "video", "doc", "sticker")
        ]
        formats += [{"fwd_messages": [{"id": 5}]}, {"reply_message": {"id": 6}}]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "formats.sqlite3"
            bot.initialize(path)
            for number, data in enumerate(formats, 1):
                peer = 100 + number
                message = dict(id=number, peer_id=peer, from_id=peer, text="", **data)
                if number % 2:
                    message["text"] = "Где фото с награждения?"
                event = dict(type="message_new", group_id=21, object={"message": message})
                vk_local.handle_update(path, kb, 21, event)
                vk_local.handle_update(path, kb, 21, event)
            delivery = Mock()
            while bot.process_one(path, delivery):
                pass
            payloads = [call.args[0] for call in delivery.send.call_args_list]
            cards = [item for item in payloads if item["channel"] == "local"]
            self.assertEqual(len(cards), len(formats))
            self.assertTrue(all("вложение" in item["body"] for item in cards))
            self.assertEqual(len(payloads), 2 * len(formats))
            self.assertTrue(all(item["body"] == bot.ACK
                                for item in payloads if item["channel"] == "vk"))

