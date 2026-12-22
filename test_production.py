import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer

import bot
import production


class ProductionTests(unittest.TestCase):
    def test_start_skips_old_vk_events_and_preserves_operator_replies(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "production.sqlite3"
            production.bind_database(path, 99, -12)
            with bot.database(path) as db:
                for event, channel, state in [
                    (1, "vk", "pending"), (2, "vk", "sending"), (3, "max", "failed"),
                    (4, "vk", "sent"), (-1, "vk", "pending"),
                ]:
                    bot.enqueue(db, event, 42, channel, "sample")
                    db.execute("UPDATE outbox SET state=? WHERE event=?", (state, event))
            self.assertIsNone(production.vk_local.read_cursor(path, 99))
            production.vk_local.save_cursor(path, 99, "100")
            production.start_from_current_vk_position(path, 99, "500")
            self.assertEqual(production.vk_local.read_cursor(path, 99), "500")
            with bot.database(path) as db:
                states = {row["event"]: row["state"] for row in db.execute("SELECT event,state FROM outbox")}
            self.assertEqual(states, {1: "cancelled", 2: "cancelled", 3: "cancelled", 4: "sent", -1: "pending"})

    def test_webhook_validates_secret_and_chat_deduplicates_replies_and_closes_card(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "production.sqlite3"
            production.bind_database(path, 99, -12)
            with bot.database(path) as db:
                db.execute("INSERT INTO cases(id,peer,reason) VALUES (1,42,'test')")
                db.execute("INSERT INTO max_cards VALUES (-12,'card',42,1)")
            secret = "test-secret-only"
            answer = Mock()
            with ThreadingHTTPServer(("127.0.0.1", 0),
                                     production.webhook_handler(path, -12, secret, answer)) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                url = f"http://127.0.0.1:{server.server_port}/max"

                def post(update, token=secret):
                    request = Request(url, data=json.dumps(update).encode(),
                                      headers={"X-Max-Bot-Api-Secret": token})
                    try:
                        with urlopen(request, timeout=2) as response:
                            return response.status
                    except HTTPError as exc:
                        return exc.code

                recipient = {"chat_id": -12, "chat_type": "chat"}
                message = {"recipient": recipient, "sender": {"is_bot": False, "user_id": 321},
                           "body": {"mid": "reply", "text": "Проверили съёмку"},
                           "link": {"type": "reply", "message": {"mid": "card"}}}
                try:
                    update = {"update_type": "message_created", "message": message}
                    self.assertEqual(post(update, "wrong"), 403)
                    foreign = {**message, "recipient": {**recipient, "chat_id": -99}}
                    self.assertEqual(post({**update, "message": foreign}), 200)
                    with bot.database(path) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                    self.assertEqual(post(update), 200)
                    self.assertEqual(post(update), 200)
                    close = {"update_type": "message_callback",
                             "callback": {"payload": "close:1", "callback_id": "click", "user": {"is_bot": False}},
                             "message": {"recipient": recipient, "body": {"mid": "card", "text": "Карточка"}}}
                    self.assertEqual(post(close), 200)
                    with bot.database(path) as db:
                        row = db.execute("SELECT peer,channel,state FROM outbox").fetchone()
                        self.assertEqual(tuple(row), (42, "max_preview", "cancelled"))
                        self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
                        self.assertEqual(db.execute("SELECT open FROM cases WHERE id=1").fetchone()[0], 0)
                finally:
                    server.shutdown()
                    thread.join()
                answer.assert_called_once()
                self.assertEqual(answer.call_args.args[1]["message"]["attachments"], [])
            with self.assertRaises(RuntimeError):
                production.bind_database(path, 100, -12)

    def test_subscription_does_not_replace_another_url(self):
        delivery = Mock()
        url = "https://example.test/max"
        with patch("production.max_request", return_value={"subscriptions": [{"url": "https://other.test/max"}]}) as api:
            with self.assertRaises(RuntimeError):
                production.ensure_subscription(delivery, url, "secret")
            api.assert_called_once_with(delivery, "/subscriptions")
        with patch("production.max_request", side_effect=[{"subscriptions": []}, {"success": True}]) as api:
            production.ensure_subscription(delivery, url, "secret")
            api.assert_called_with(delivery, "/subscriptions",
                                   {"url": url, "update_types": production.UPDATE_TYPES, "secret": "secret"})

    def test_configuration_rejects_test_group(self):
        with patch("vk_local.required_setting", return_value=str(production.TEST_GROUP)):
            with self.assertRaises(ValueError):
                production.configuration()
