"""Handle operator replies and close buttons in the configured MAX chat."""
import json
import sqlite3
from urllib.parse import urlencode
from urllib.request import Request

import bot
import control


def handle_button(db, chat_id, update):
    callback = update.get("callback") or {}
    actor = callback.get("user") or {}
    message = update.get("message") or {}
    recipient = message.get("recipient") or {}
    body = message.get("body") or {}
    callback_id, mid = callback.get("callback_id"), body.get("mid")
    if (recipient.get("chat_id") != chat_id or recipient.get("chat_type") != "chat"
            or actor.get("is_bot") is not False
            or not all(isinstance(value, str) and value.strip() for value in (callback_id, mid))):
        return None
    payload = callback.get("payload")
    actor_id = actor.get("user_id")
    if isinstance(payload, str) and payload.startswith(("send:", "discard:")):
        action, _, draft_id = payload.partition(":")
        if not draft_id.isascii() or not draft_id.isdigit() or len(draft_id) > 18:
            return None
        draft = db.execute("""SELECT o.*, cases.open FROM max_reply_previews p
                              JOIN outbox o ON o.id=p.outbox_id
                              JOIN cases ON cases.id=o.case_id
                              WHERE p.outbox_id=? AND p.chat_id=? AND p.mid=? AND o.state='sent'""",
                           (int(draft_id), chat_id, mid)).fetchone()
        if not draft or type(actor_id) is not int:
            return callback_id, {"notification": "Черновик уже обработан или недоступен."}
        content = json.loads(draft["body"])
        if content["actor"] != actor_id:
            return callback_id, {"notification": "Подтвердить может только автор черновика."}
        if action == "send" and not draft["open"]:
            return callback_id, {"notification": "Обращение уже закрыто."}
        db.execute("UPDATE outbox SET state=? WHERE id=?",
                   ("confirmed" if action == "send" else "cancelled", draft["id"]))
        status = "Поставлено в очередь ВК" if action == "send" else "Черновик отменён"
        if action == "send":
            bot.enqueue(db, draft["event"], draft["peer"], "vk", content["text"], case_id=draft["case_id"])
        return callback_id, {"message": {
            "text": f"{status} · №{draft['case_id']}\n\n{content['text'][:3500]}",
            "attachments": [], "notify": False,
        }}
    card = db.execute("""SELECT cases.id, cases.open, max_cards.vk_peer FROM max_cards JOIN cases ON cases.id=max_cards.case_id
                         WHERE chat_id=? AND mid=?""", (chat_id, mid)).fetchone()
    if not card:
        return None
    if payload == "bot:status" and type(actor_id) is int:
        control.command(db, chat_id, {"sender": actor, "recipient": recipient,
            "body": {"mid": "status:" + callback_id, "text": "/status"}})
        return callback_id, {"notification": "Статус запрошен"}
    if payload == f"reply:{card['id']}" and type(actor_id) is int:
        if not card["open"]:
            return callback_id, {"notification": "Обращение уже закрыто."}
        db.execute("INSERT OR IGNORE INTO max_reply_intents VALUES (?,?,?)", (chat_id, mid, actor_id))
        return callback_id, {"notification": "Ответьте на эту карточку текстом. Затем подтвердите отправку черновика."}
    if not isinstance(payload, str):
        return None
    if payload in {f"pause:{card['id']}", f"resume:{card['id']}"}:
        enabled = payload == f"resume:{card['id']}"
        bot.set_auto_replies(db, card["vk_peer"], enabled)
        status = "включены" if enabled else "отключены"
        print(f"Автоответы {status} из MAX · обращение №{card['id']}", flush=True)
        return callback_id, {"notification": f"Автоответы в диалоге ВК {status}."}
    if payload != f"close:{card['id']}":
        return None
    if bot.close_case(db, card["id"]):
        print(f"Обращение №{card['id']} закрыто из MAX", flush=True)
    status = f"✅ Обращение №{card['id']} закрыто"
    text = body.get("text") or ""
    if text and not text.startswith(status):
        text = f"{status}\n\n{text}"
    text = text.replace("🟠 Ожидает ответа специалиста", "").replace("\n\n\n", "\n\n")
    return callback_id, {"_close_mid": mid, "message": {"text": (text or status)[:4000], "attachments": [], "notify": False}}


def store_updates(path, chat_id, result, answer_callback=None):
    marker = result["marker"]
    if type(marker) is not int:
        raise ValueError("MAX returned no cursor")
    answers = store_events(path, chat_id, result.get("updates", []), marker)
    deliver_answers(answers, answer_callback)
    return marker


def store_events(path, chat_id, updates, marker=None):
    answers = []
    with bot.database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        for update in updates:
            if update.get("update_type") == "message_callback":
                answer = handle_button(db, chat_id, update)
                if not answer:
                    print("MAX: кнопка отклонена, проверьте чат, отправителя и привязку карточки.", flush=True)
                if answer:
                    answers.append(answer)
                continue
            if update.get("update_type") != "message_created":
                continue
            msg = update.get("message") or {}
            if control.command(db, chat_id, msg):
                continue
            recipient = msg.get("recipient") or {}
            sender = msg.get("sender") or {}
            link = msg.get("link") or {}
            if (recipient.get("chat_id") != chat_id or recipient.get("chat_type") != "chat"
                    or sender.get("is_bot") is not False or link.get("type") != "reply"):
                continue
            body = msg.get("body") or {}
            text, mid = body.get("text"), body.get("mid")
            parent = (link.get("message") or {}).get("mid")
            if not all(isinstance(x, str) and x.strip() for x in (text, mid, parent)):
                continue
            if any(item.get("type") != "share" for item in (body.get("attachments") or [])):
                continue
            card = db.execute(
                """SELECT vk_peer,case_id,cases.open FROM max_cards JOIN cases ON cases.id=max_cards.case_id
                   WHERE chat_id=? AND mid=?""", (chat_id, parent)
            ).fetchone()
            if not card or not card["open"] or not 0 < card["vk_peer"] < 2_000_000_000:
                continue
            actor_id = sender.get("user_id")
            confirmed_flow = db.execute("SELECT 1 FROM max_confirm_cards WHERE chat_id=? AND mid=?",
                                        (chat_id, parent)).fetchone()
            if type(actor_id) is not int or (confirmed_flow and not db.execute(
                "SELECT 1 FROM max_reply_intents WHERE chat_id=? AND mid=? AND actor=?", (chat_id, parent, actor_id)
            ).fetchone()):
                continue
            saved = db.execute("INSERT OR IGNORE INTO max_operator_messages(chat_id,mid) VALUES (?,?)",
                               (chat_id, mid))
            if saved.rowcount and len(text.strip()) > 3500:
                bot.enqueue(db, -saved.lastrowid, card["vk_peer"], "max",
                            f"№{card['case_id']} · Ответ длиннее 3500 символов. Сократите текст и повторите ответ.")
            elif saved.rowcount:
                db.execute("DELETE FROM max_reply_intents WHERE chat_id=? AND mid=? AND actor=?",
                           (chat_id, parent, actor_id))
                draft = json.dumps({"actor": actor_id, "text": text.strip()}, ensure_ascii=False)
                bot.enqueue(db, -saved.lastrowid, card["vk_peer"], "max_preview", draft, case_id=card["case_id"])
        if marker is not None:
            db.execute("""INSERT INTO max_cursors VALUES (?,?)
                          ON CONFLICT(chat_id) DO UPDATE SET marker=excluded.marker""", (chat_id, marker))
    return answers


def deliver_answers(answers, answer_callback):
    if answer_callback:
        for callback_id, payload in answers:
            try:
                answer_callback(callback_id, payload)
            except (OSError, RuntimeError, ValueError, TypeError):
                print("MAX не подтвердил ответ на кнопку.", flush=True)


def answer_callback(delivery, callback_id, payload):
    payload = dict(payload)
    mid = payload.pop("_close_mid", None)
    base_url = bot.MAX_URL.rsplit("/", 1)[0]
    params = urlencode({"callback_id": callback_id, "disable_link_preview": "true"})
    request = Request(base_url + "/answers?" + params,
                      data=json.dumps(payload, ensure_ascii=False).encode(),
                      headers={"Authorization": delivery.max_token, "Content-Type": "application/json"})
    try:
        if bot.request_json(request, delivery.tls).get("success") is True:
            return
        raise RuntimeError("MAX не подтвердил ответ на кнопку")
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        print(f"MAX /answers: {type(exc).__name__} {getattr(exc, 'code', '')}", flush=True)
        if not mid:
            raise
    edit = Request(bot.MAX_URL + "?" + urlencode({"message_id": mid}),
                   data=json.dumps(payload["message"], ensure_ascii=False).encode(),
                   headers={"Authorization": delivery.max_token, "Content-Type": "application/json"},
                   method="PUT")
    if bot.request_json(edit, delivery.tls).get("success") is not True:
        raise RuntimeError("MAX: карточка не обновлена")


def listen(path, delivery, stop):
    payload = dict(payload)
    mid = payload.pop("_close_mid", None)
    base_url = bot.MAX_URL.rsplit("/", 1)[0]
    chat_id = delivery.max_chat
    headers = {"Authorization": delivery.max_token}

    def get(path):
        request = Request(base_url + path, headers=headers)
        return bot.request_json(request, delivery.tls)

    with bot.database(path) as db:
        cursor = db.execute("SELECT marker FROM max_cursors WHERE chat_id=?", (chat_id,)).fetchone()
    marker = cursor["marker"] if cursor else None
    ready = False
    while not stop.is_set():
        try:
            if not ready:
                if get("/subscriptions").get("subscriptions"):
                    print("Ответы из MAX отключены: для этого бота уже настроен вебхук.", flush=True)
                    return
                if not get(f"/chats/{chat_id}/members/me").get("is_admin"):
                    print("Ответы из MAX ждут роли администратора в тестовом чате.", flush=True)
                    stop.wait(30)
                    continue
                ready = True
                print("Приём ответов из тестового MAX включён.", flush=True)
            params = {"timeout": 5, "limit": 100}
            if marker is not None:
                params["marker"] = marker
            result = get("/updates?" + urlencode(params))
            # A fresh listener skips old chat traffic. Saved markers resume normal delivery.
            if marker is None:
                result = {**result, "updates": []}
            marker = store_updates(path, chat_id, result,
                                   lambda callback_id, payload: answer_callback(delivery, callback_id, payload))
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            print(f"Повтор соединения MAX ({type(exc).__name__})", flush=True)
            stop.wait(4)

