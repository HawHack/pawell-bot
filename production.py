"""Pawell.ru live community; VK Long Poll and MAX HTTPS webhook."""
import argparse
from functools import partial
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sqlite3
import threading
from urllib.parse import urlparse
from urllib.request import Request

import bot
import control
import max_relay
import vk_local


DB = vk_local.ROOT / "production.sqlite3"
UPDATE_TYPES = ["message_created", "message_callback"]
TEST_GROUP = 243018614


def configuration():
    group = int(vk_local.required_setting("VK_GROUP_ID"))
    if group <= 0 or group == TEST_GROUP:
        raise ValueError("Укажите ID основного сообщества ВК")
    secret = vk_local.required_setting("MAX_WEBHOOK_SECRET")
    if not re.fullmatch(r"[A-Za-z0-9-]{32,256}", secret):
        raise ValueError("MAX_WEBHOOK_SECRET: 32–256 букв, цифр или дефисов")
    url = vk_local.required_setting("MAX_WEBHOOK_URL")
    parsed = urlparse(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.port is not None
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path != "/max"):
        raise ValueError("MAX_WEBHOOK_URL: https://ваш-домен/max")
    return group, secret, url


def max_request(delivery, path, payload=None):
    base = bot.MAX_URL.rsplit("/", 1)[0]
    request = Request(base + path, headers={"Authorization": delivery.max_token,
                                          "Content-Type": "application/json"},
                      data=json.dumps(payload).encode() if payload is not None else None)
    return bot.request_json(request, delivery.tls)


def ensure_subscription(delivery, url, secret):
    subscriptions = max_request(delivery, "/subscriptions")["subscriptions"]
    if any(item["url"] != url for item in subscriptions):
        raise RuntimeError("У бота MAX уже есть другой вебхук. Используйте отдельного бота или согласуйте перенос.")
    if subscriptions:
        if not any(set(UPDATE_TYPES) <= set(item.get("update_types") or []) for item in subscriptions):
            raise RuntimeError("Существующий вебхук MAX не подписан на сообщения и кнопки")
        return
    result = max_request(delivery, "/subscriptions",
                         {"url": url, "update_types": UPDATE_TYPES, "secret": secret})
    if result.get("success") is not True:
        raise RuntimeError("MAX не подтвердил подписку на вебхук")


def bind_database(path, group, chat):
    bot.initialize(path)
    with bot.database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS production_identity
                     (id INTEGER PRIMARY KEY CHECK(id=1), vk_group INTEGER, max_chat INTEGER)""")
        db.execute("INSERT OR IGNORE INTO production_identity VALUES (1,?,?)", (group, chat))
        row = db.execute("SELECT vk_group,max_chat FROM production_identity WHERE id=1").fetchone()
        if tuple(row) != (group, chat):
            raise RuntimeError("База относится к другому сообществу ВК или чату MAX")


def start_from_current_vk_position(path, group, cursor):
    with bot.database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS local_cursor
                      (group_id INTEGER PRIMARY KEY, ts TEXT NOT NULL)""")
        db.execute("""INSERT INTO local_cursor VALUES (?, ?)
                      ON CONFLICT(group_id) DO UPDATE SET ts=excluded.ts""", (group, str(cursor)))
        # Positive event IDs are automatic work from VK. Operator replies from MAX use negative IDs.
        cancelled = db.execute("""UPDATE outbox SET state='cancelled'
                                  WHERE event>0 AND state IN ('pending','sending','failed')""").rowcount
    print(f"ВК: читаем только события с запуска. Отменено старых автоматических отправок: {cancelled}.",
          flush=True)


def webhook_handler(path, chat, secret, answer_callback):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, code):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            self.respond((503 if control.problems() else 200) if self.path == "/health" else 404)

        def do_POST(self):
            if self.path != "/max":
                return self.respond(404)
            supplied = self.headers.get("X-Max-Bot-Api-Secret", "")
            if not hmac.compare_digest(supplied.encode(), secret.encode()):
                print("MAX POST /max: 403, проверьте секрет вебхука", flush=True)
                return self.respond(403)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1024 * 1024:
                    return self.respond(413)
                update = json.loads(self.rfile.read(size))
                if not isinstance(update, dict):
                    return self.respond(400)
                if update.get("update_type") in ("message_created","message_callback"):
                    print("MAX POST /max:", update["update_type"], flush=True)
                answers = max_relay.store_events(path, chat, [update])
            except (ValueError, TypeError, AttributeError, KeyError):
                return self.respond(400)
            except sqlite3.Error:
                return self.respond(503)
            self.respond(200)
            max_relay.deliver_answers(answers, answer_callback)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "run", "cases", "show", "close", "outbox", "retry", "pause-vk", "resume-vk", "paused-vk"])
    parser.add_argument("id", nargs="?", type=int)
    args = parser.parse_args()
    if args.action in {"show", "close", "retry", "pause-vk", "resume-vk"} and args.id is None:
        parser.error("Укажите ID")
    try:
        if args.action in {"pause-vk", "resume-vk", "paused-vk"}:
            if args.action != "paused-vk" and not 0 < args.id < 2_000_000_000:
                parser.error("Укажите ID пользователя ВК")
            bot.initialize(DB)
            with bot.database(DB) as db:
                if args.action == "paused-vk":
                    for row in db.execute("SELECT peer FROM paused_peers ORDER BY peer"):
                        print(row["peer"])
                else:
                    enabled = args.action == "resume-vk"
                    bot.set_auto_replies(db, args.id, enabled)
                    print("Автоответы включены." if enabled else "Автоответы отключены.")
            return
        if args.action in {"cases", "show", "close", "outbox", "retry"}:
            bot.initialize(DB)
            vk_local.operator(args.action, args.id, DB)
            return
        group, secret, url = configuration()
        vk = vk_local.VK(vk_local.read_token())
        community = vk.community()
        if community["id"] != group:
            raise RuntimeError("VK_TOKEN не соответствует VK_GROUP_ID")
        delivery = vk_local.max_delivery(vk.token)
        delivery.check_max_chat()
        if max_request(delivery, f"/chats/{delivery.max_chat}/members/me").get("is_admin") is not True:
            raise RuntimeError("Бот MAX должен быть администратором рабочего чата")
        server = vk.server(group)
        print(f"PAWELL 5.1.1 · ВК · {community['name']} · ID {group}. Доступ к MAX подтверждён.", flush=True)
        if args.action == "check":
            return
        articles = bot.read_kb()
        bind_database(DB, group, delivery.max_chat)
        control.admins = {int(x) for x in vk_local.setting("MAX_ADMIN_IDS").split(",") if x.strip()}
        heartbeat = vk_local.setting("HEARTBEAT_URL")
        if heartbeat and not heartbeat.startswith("https://"):
            raise ValueError("HEARTBEAT_URL")
        stop = threading.Event()
        handler = webhook_handler(DB, delivery.max_chat, secret, partial(max_relay.answer_callback, delivery))
        with ThreadingHTTPServer(("127.0.0.1", 8081), handler) as http:
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                ensure_subscription(delivery, url, secret)
                server = vk.server(group)
                start_from_current_vk_position(DB, group, server["ts"])
                print("Вебхук MAX активен. Поддержка ВК запущена.", flush=True)
                def check():
                    delivery.check_max_chat()
                    subs = max_request(delivery, "/subscriptions")["subscriptions"]
                    if not any(x["url"] == url and set(UPDATE_TYPES) <= set(x.get("update_types") or []) for x in subs):
                        raise RuntimeError("MAX subscription")
                threading.Thread(target=control.monitor, args=(delivery,stop,heartbeat,check), daemon=True).start()
                vk_local.listen(DB, articles, vk, group, server, stop, delivery, max_poll=False)
            finally:
                stop.set()
                http.shutdown()
                thread.join()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
        # RuntimeError from our code and API includes only safe messages, not tokens or user data.
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        parser.exit(1, f"Запуск не удался: {detail}\n")


if __name__ == "__main__":
    main()
