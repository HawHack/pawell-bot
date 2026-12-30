"""Team controls and service health. State lives in the existing SQLite database."""
import time
import logging
from urllib.request import urlopen

admins = set()
started = time.monotonic()
last_poll = last_worker = last_max = 0


def paused(db):
    return bool(db.execute("SELECT paused FROM automation WHERE id=1").fetchone()[0])


def problems():
    now = time.monotonic()
    return [label for label, stamp in (("ВК", last_poll), ("очередь", last_worker), ("API MAX", last_max))
            if not stamp or now - stamp > 90]


def command(db, chat, msg):
    import bot
    recipient = msg.get("recipient") or {}
    sender = msg.get("sender") or {}
    actor = sender.get("user_id")
    body = msg.get("body") or {}
    mid = body.get("mid")
    cmd = (body.get("text") or "").strip().lower()
    if cmd not in ("/pause", "/resume", "/status", "/whoami"):
        return False
    if (recipient.get("chat_id") != chat or recipient.get("chat_type", "chat") != "chat"
            or sender.get("is_bot") is not False or type(actor) is not int or not mid):
        print("MAX: команда отклонена по чату или отправителю", flush=True)
        return True
    if msg.get("link") and (msg["link"].get("type") != "reply" or cmd in ("/pause","/resume")):
        print("MAX: отправьте команду отдельным сообщением", flush=True)
        return True
    print(f"MAX: получена команда {cmd}", flush=True)
    if not db.execute("INSERT OR IGNORE INTO team_commands VALUES (?)", (mid,)).rowcount:
        return True
    stamp = msg.get("timestamp")
    if cmd == "/whoami":
        text = f"Ваш ID MAX: {actor}"
    elif cmd in ("/pause", "/resume") and admins and actor not in admins:
        text = "Управление доступно только назначенным сотрудникам."
    elif cmd != "/status" and (not isinstance(stamp, int) or abs(time.time()-stamp/1000)>120):
        text = "Команда устарела. Проверьте /status и повторите команду."
    else:
        if cmd != "/status":
            db.execute("UPDATE automation SET paused=? WHERE id=1", (cmd == "/pause",))
        if cmd == "/pause":
            db.execute("""UPDATE outbox SET state='cancelled' WHERE event>0 AND state IN ('pending','failed')
                          AND (channel='vk' OR (channel='max' AND ack=1))""")
            db.execute("UPDATE cases SET open=0 WHERE open=1 AND NOT EXISTS (SELECT 1 FROM max_cards WHERE case_id=cases.id) AND NOT EXISTS (SELECT 1 FROM outbox WHERE case_id=cases.id AND state='sending' AND channel='max')")
        mode = "⏸ Пауза. Новые сообщения проверяйте в ВК вручную." if paused(db) else "▶ Автоответы и новые обращения включены."
        issues = problems()
        health = "Нет свежего подтверждения: " + ", ".join(issues) if issues else "ВК, очередь и API MAX на связи."
        count = db.execute("SELECT count(*) FROM cases WHERE open=1").fetchone()[0]
        text = f"PAWELL · 5.1.3\n{mode}\n{health}\nОткрыто обращений: {count}\n/pause · /resume · /status"
    bot.enqueue(db, 0, 0, "max", text)
    return True


def monitor(delivery, stop, heartbeat, check):
    global last_max
    reported = set()
    while not stop.is_set():
        try:
            check()
            last_max = time.monotonic()
        except Exception as exc:
            logging.warning("MAX check: %s", type(exc).__name__)
        issues = set(problems())
        if time.monotonic()-started > 90 and issues != reported:
            try:
                notice = "⚠ Нет связи: " + ", ".join(sorted(issues)) if issues else "✅ Связь восстановлена."
                delivery.send({"channel":"max","body":notice})
                reported = issues
            except Exception:
                logging.warning("MAX alert unavailable")
        if not issues and heartbeat:
            try:
                with urlopen(heartbeat, timeout=6):
                    pass
            except Exception:
                logging.warning("Heartbeat failed")
        stop.wait(30)
