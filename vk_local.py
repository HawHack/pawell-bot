"""Run the Pawell pilot locally via VK Bots Long Poll."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import threading
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import bot
import control
import max_relay

ROOT = Path(__file__).resolve().parent
DB = ROOT / "vk-local.sqlite3"
VERSION = "5.199"


class VKError(RuntimeError):
    pass


class VK:
    def __init__(self, token):
        self.token = token

    def call(self, method, **params):
        request = Request("https://api.vk.com/method/" + method, data=urlencode(
            {**params, "access_token": self.token, "v": VERSION}).encode())
        result = bot.request_json(request)
        if "response" not in result:
            code = result.get("error", {}).get("error_code", "?")
            raise VKError(f"{method}: VK API код {code}")
        return result["response"]

    def community(self):
        result = self.call("groups.getById")
        groups = result["groups"] if isinstance(result, dict) else result
        if len(groups) != 1:
            raise VKError("Ключ должен определять одно сообщество ВК")
        return groups[0]

    def settings(self, group):
        return self.call("groups.getLongPollSettings", group_id=group)

    def enable(self, group):
        existing = self.settings(group)
        events = dict(existing.get("events") or {})
        if existing.get("is_enabled") and events.get("message_new") and events.get("message_edit"):
            return
        events["message_new"] = 1
        events["message_edit"] = 1
        result = self.call("groups.setLongPollSettings", group_id=group, enabled=1,
                           api_version=VERSION, **{k: int(v) for k, v in events.items()
                                                   if isinstance(v, (int, bool))})
        if result != 1:
            raise VKError("ВК не подтвердил изменение настроек Long Poll")

    def server(self, group):
        result = self.call("groups.getLongPollServer", group_id=group)
        url = urlparse(result["server"])
        if (url.scheme != "https" or not url.hostname or not url.hostname.endswith((".vk.com", ".vk.ru"))
                or url.username or url.password or url.query or url.fragment):
            raise VKError("ВК вернул неожиданный адрес Long Poll")
        return result

    def wait(self, server, cursor, wait=20):
        query = urlencode({"act": "a_check", "key": server["key"], "ts": cursor, "wait": wait})
        with urlopen(server["server"] + "?" + query, timeout=wait + 8) as response:
            return json.load(response)


class LocalDelivery:
    def __init__(self, vk):
        self.vk = bot.Delivery(vk.token, VERSION, "", 0)

    def send(self, item):
        if item["channel"] == "local":
            print(f"Ручная проверка #{item['case_id']} · vk_local.py show {item['case_id']}", flush=True)
        elif item["channel"] == "vk":
            self.vk.send(item)
        else:
            raise RuntimeError("Для доставки этой карточки запустите режим run-max")


def setting(name):
    value = os.environ.get(name, "").strip()
    config = ROOT / ".env"
    if not value and config.exists():
        for line in config.read_text(encoding="utf-8-sig").splitlines():
            key, separator, candidate = line.partition("=")
            if separator and key.strip() == name:
                return candidate.strip()
    return value


def required_setting(name):
    value = setting(name)
    if not value:
        raise VKError(f"Укажите {name} в локальном файле .env")
    return value


def read_token():
    return required_setting("VK_TOKEN")


def max_delivery(vk_token=""):
    token = required_setting("MAX_TOKEN")
    try:
        chat_id = int(required_setting("MAX_CHAT_ID"))
    except ValueError:
        raise VKError("MAX_CHAT_ID должен быть числовым ID группы MAX") from None
    if not chat_id:
        raise VKError("MAX_CHAT_ID не может быть равен 0")
    return bot.Delivery(vk_token, VERSION, token, chat_id, setting("MAX_CA_FILE"))


def discover_max_chats():
    token = required_setting("MAX_TOKEN")
    delivery = bot.Delivery("", VERSION, token, 0, setting("MAX_CA_FILE"))
    base_url = bot.MAX_URL.rsplit("/", 1)[0]
    headers = {"Authorization": token}
    subscriptions = bot.request_json(Request(base_url + "/subscriptions", headers=headers), delivery.tls)
    if subscriptions.get("subscriptions"):
        raise VKError("У бота уже есть вебхук. Возьмите chat_id из его событий bot_added.")
    query = urlencode({"types": "bot_added", "timeout": 0, "limit": 100})
    events = bot.request_json(Request(base_url + "/updates?" + query, headers=headers), delivery.tls)
    ids = {event["chat_id"] for event in events.get("updates", [])
           if event.get("update_type") == "bot_added" and event.get("is_channel") is False
           and type(event.get("chat_id")) is int}
    if not ids:
        raise VKError("Событие добавления в групповой чат не найдено. Проверьте права бота в MAX.")
    print("ID найденных групп MAX: " + ", ".join(map(str, sorted(ids))))


def handle_update(path, articles, group, event, handoff_channel="local"):
    event_type = event.get("type")
    if event_type not in {"message_new", "message_edit"} or event.get("group_id", group) != group:
        return
    msg = event.get("object", {}).get("message", {})
    peer, event_id = msg.get("peer_id"), msg.get("id")
    if (msg.get("out") or type(peer) is not int or not 0 < peer < 2_000_000_000
            or msg.get("from_id") != peer or type(event_id) is not int or event_id <= 0):
        return
    body = msg.get("text") or "[сообщение без текста]"
    if not isinstance(body, str):
        return
    attachments = bool(msg.get("attachments") or msg.get("fwd_messages") or msg.get("reply_message"))
    if event_type == "message_edit":
        if not attachments:
            bot.reply_to_edit(path, articles, event_id, peer, body[:4000])
        return
    source_event = None
    if body.strip() == bot.SPECIALIST:
        try:
            payload = json.loads(msg.get("payload") or "{}")
        except (ValueError, TypeError):
            payload = {}
        value = payload.get("specialist") if isinstance(payload, dict) else None
        if type(value) is int and 0 < value < event_id:
            source_event = value
        attachments = bool(msg.get("attachments") or msg.get("fwd_messages"))
    bot.accept(path, articles, event_id, peer, body[:4000], group, attachments,
               handoff_channel=handoff_channel, source_event=source_event)


def read_cursor(path, group):
    with bot.database(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS local_cursor (group_id INTEGER PRIMARY KEY, ts TEXT NOT NULL)")
        row = db.execute("SELECT ts FROM local_cursor WHERE group_id=?", (group,)).fetchone()
        return row["ts"] if row else None


def save_cursor(path, group, ts):
    with bot.database(path) as db:
        db.execute("INSERT INTO local_cursor VALUES(?,?) ON CONFLICT(group_id) DO UPDATE SET ts=excluded.ts",
                   (group, str(ts)))


def listen(path, articles, vk, group, server, stop, delivery=None, max_poll=True):
    cursor = read_cursor(path, group) or server["ts"]
    handoff_channel = "max" if delivery is not None else "local"
    if delivery is None:
        delivery = LocalDelivery(vk)
    task = threading.Thread(target=bot.worker, args=(path, delivery, stop), daemon=True)
    task.start()
    relay = None
    if handoff_channel == "max" and max_poll:
        relay = threading.Thread(target=max_relay.listen, args=(path, delivery, stop), daemon=True)
        relay.start()
    try:
        while not stop.is_set():
            try:
                result = vk.wait(server, cursor)
                failed = result.get("failed")
                if failed == 2:
                    server = vk.server(group)
                    continue
                if failed == 3:
                    server = vk.server(group)
                    cursor = server["ts"]
                    save_cursor(path, group, cursor)
                    print("ВК больше не хранит старую очередь. Проверьте непрочитанные диалоги в ВК.", flush=True)
                    continue
                if failed not in (None, 1):
                    raise VKError(f"Long Poll вернул код {failed}")
                for event in result.get("updates", []):
                    handle_update(path, articles, group, event, handoff_channel)
                control.last_poll = control.time.monotonic()
                cursor = result["ts"]
                save_cursor(path, group, cursor)
            except (OSError, ValueError, KeyError, sqlite3.Error, VKError) as exc:
                print(f"Повтор соединения с ВК ({type(exc).__name__})", flush=True)
                stop.wait(4)
    finally:
        stop.set()
        task.join()
        if relay:
            relay.join()


def operator(action, case, path=DB):
    with bot.database(path) as db:
        if action == "cases":
            rows = db.execute("SELECT id,reason FROM cases WHERE open=1 ORDER BY id").fetchall()
            if not rows:
                print("Открытых обращений нет.")
            for row in rows:
                print(*row, sep=" | ")
        elif action == "show":
            rows = db.execute("SELECT body FROM outbox WHERE case_id=? AND channel IN ('local','max') ORDER BY id",
                              (case,)).fetchall()
            for row in rows:
                print(row["body"])
            if not rows:
                print("Обращение не найдено.")
        elif action == "outbox":
            for row in db.execute("SELECT id,state FROM outbox WHERE state IN ('failed','sending')"):
                print(*row, sep=" | ")
        elif action == "retry":
            count = db.execute("UPDATE outbox SET state='pending' WHERE id=? AND state IN ('failed','sending')",
                               (case,)).rowcount
            print("Возвращено в очередь" if count else "Запись для повтора не найдена")
        else:
            print("Закрыто" if bot.close_case(db, case) else "Открытое обращение не найдено")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "enable", "run", "check-max", "test-max", "discover-max", "run-max",
                                           "cases", "show", "close", "outbox", "retry"])
    parser.add_argument("id", nargs="?", type=int)
    args = parser.parse_args()
    if args.action in {"show", "close", "retry"} and args.id is None:
        parser.error("Укажите ID")
    try:
        if args.action in {"cases", "show", "close", "outbox", "retry"}:
            bot.initialize(DB)
            operator(args.action, args.id)
            return
        if args.action == "discover-max":
            discover_max_chats()
            return
        if args.action in {"check-max", "test-max"}:
            delivery = max_delivery()
            delivery.check_max_chat()
            if args.action == "test-max":
                delivery.send({"channel": "max", "body": (
                    "ТЕСТ Pawell.ru · проверка доставки\n"
                    "Клиент: тестовый пример. Ситуация: нужны данные о готовности фото.\n"
                    "Ответ клиенту не отправляется."
                )})
                print("Тестовая карточка доставлена в MAX.")
            else:
                print("Доступ к групповому чату MAX подтверждён.")
            return
        vk = VK(read_token())
        community = vk.community()
        group = community["id"]
        if args.action == "enable":
            vk.enable(group)
        print(f"ВК · {community['name']} · ID {group}", flush=True)
        server = vk.server(group)
        if args.action in {"run", "run-max"}:
            delivery = None
            if args.action == "run-max":
                if group != 243018614:
                    raise VKError("Режим run-max предназначен только для сообщества «Тест фотостудия»")
                delivery = max_delivery(vk.token)
                delivery.check_max_chat()
            bot.initialize(DB)
            mode = "MAX" if delivery else "локальная очередь"
            print(f"Бот запущен и ждёт личные сообщения ВК. Передача сотруднику: {mode}.", flush=True)
            listen(DB, bot.read_kb(), vk, group, server, threading.Event(), delivery)
        else:
            result = vk.wait(server, server["ts"], wait=1)
            if result.get("failed"):
                raise VKError(f"Long Poll вернул код {result['failed']}")
            print("Соединение с Long Poll проверено. Сообщения не отправлялись.", flush=True)
    except KeyboardInterrupt:
        pass
    except VKError as exc:
        parser.exit(1, f"{exc}\n")
    except RuntimeError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Запуск не удался ({type(exc).__name__}). Проверьте доступ к ВК и конфигурацию.\n")


if __name__ == "__main__":
    main()


