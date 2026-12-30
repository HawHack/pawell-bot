import argparse
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import control
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import ssl

ROOT = Path(__file__).resolve().parent
DB = ROOT / "pilot.sqlite3"
KB = ROOT / "Pawell-RAG.jsonl"
MAX_URL = "https://platform-api2.max.ru/messages"
INTRODUCTION = "Здравствуйте! Я Эдипаш, цифровой помощник Pawell.ru."
ACK = "Приняли обращение на проверку. Ответим вам в ближайшее время."
UPDATE_ACK = "Спасибо! Добавили ваше сообщение к обращению."
HANDOFF_DELAY = "Ваше сообщение получили. Передача сотруднику пока не подтверждена."


# Rules select the scenario and the example within the existing knowledge base.
RULES = [
    (r"награжден|репортаж|где.*галере", "gallery", 0),
    (r"поштуч|отдельн\w+ (?:фото|кадр)", "gallery", 1),
    (r"\bофп\b", "gallery", 2),
    (r"пример\w*.*(?:съ[её]м|фото|видео)", "gallery", 3),
    (r"трансляци|прямой эфир|запис[ьи]\s+(?:эфира|соревнован\w*|турнира)", "live", 0),
    (r"сколько стоит|стоимость|(?:^|\s)цена\b|какая цена", "payment", 0),
    (r"(?:заказ\w*|оформ\w*)[^.!?]{0,50}после выступлен", "order", 1),
    (r"срочн\w* обработ|получить.*быстрее|фото.*быстрее", "order", 2),
    (r"как (?:можно |мне |нам )?(?:заказать|оформить заказ|оплатить)|где заказать", "order", 0),
    (r"будете.*(?:снима|фотограф)|будет ли съ[её]м", "event", 0),
    (r"стартов\w* спис|(?:где|ссылк\w+ на|пришлите)\s+расписани", "schedule", 0),
    (r"(?:по ссылке|в ссылке|в папке|пришл[оаи]|получил[аи]?)\W{0,8}(?:лишь |только |одно )видео?\b|почему\s+только\s+видео?\b|(?:видео|видос)\w*\s+есть.{0,40}(?:фото|фоток)\s+(?:пока\s+|ещ[её]\s+)?нет|видео пришло.*фото", "status", 1),
    (r"срок\w*.*(?:отдач|готов|обработ)|когда.*(?:готов|пришл|будет|фото|видео)|когда\s+фотк\w*\s+будут|сколько ждать", "status", 0),
    (r"(?:не приш|нет|не получил\w*).{0,22}(?:письм|ссылк)|не пришло на почту|(?:не могу найти|не нахожу|потерял[аи]?|куда делась|где искать)\s+(?:письм\w*|ссылк\w*)", "mail", 0),
    (r"ссылка не открыва|не могу открыть ссылку|ссылка пустая", "tech", 0),
]
REFERRALS = [
    (r"водян\w*\s+знак|не скачива|не могу скачать|хрип\w*|не слышно|нет звука|"
     r"без звука|не грузится|выключил\w*\s+(?:эфир|трансляц)|прервал\w*\s+трансляц",
     "Нужна проверка файла или трансляции"),
    (r"(?:заявка|заказ)\s+(?:дош[её]л|дошла|поступил)|"
     r"(?:удалось ли|успели ли)\s+снят|(?:вы|вы\s+нас)\s+сняли|"
     r"(?:оплати(?:л[аи]?|ли)|заказал[аи]?)\b.{0,90}(?:нет обратной связи|не получ|не приш|не скач|"
     r"заказом|уже готов|провер|была ли|будет ли съ[её]мка)|"
     r"проверил\w*\s+(?:все\s+)?(?:папки|спам|почту)|(?:нет|не вижу)\s+ответа|"
     r"одним\s+заказом|по\s+одному\s+виду\s+уже",
     "Проверка заявки или материалов"),
    (r"на\s+диван\w*|фотозон\w*", "Вопрос по материалам фотозоны"),
    (r"чуж\w*\s+(?:фото|видео|файл|материал)|друг\w*\s+гимнаст", "Пришёл чужой материал"),
    (r"возврат|верн\w*\s+(?:деньги|оплат)|отмен\w*\s+заказ", "Возврат или отмена"),
    (r"списал|дважды оплат|оплат\w+.{0,30}(?:не прош|нет подтверж|не приш)|прошла ли оплата", "Проверка платежа"),
    (r"просроч|ист[её]к|восстанови", "Проверка архива"),
    (r"проверьте|перешлите.*ссылк|продублируйте|повторно.*ссылк|не хватает|пропустили срок|мой заказ|моего заказа|рилс|reels|нет.*выступления", "Проверка заявки или материалов"),
]
EMAIL = re.compile(r"[\w.!#$%&'*+/=?^_−-]+@[\w.-]+\.[a-zа-я]{2,}", re.I)
PHONE = re.compile(r"(?<![\d+])(?:\+7|7|8)[ \t().-]*(?:\d[ \t().-]*){10}(?!\d)")
URL = re.compile(r"https?://[^\s<>]+", re.I)


WAIT_REASON = "Проверка ссылки на конкретную съёмку"
WAIT_REPLY = (
    "Здравствуйте! Сроки сортировки и обработки материалов указаны на странице заказа. "
    "Мы стараемся отдавать материалы раньше указанных сроков. "
    "Если вы хотите получить материалы быстрее, на странице заказа можно оплатить услугу «СРОЧНАЯ СОРТИРОВКА»."
)
WAITING = re.compile(
    r"\b(?:жду|жд[её]м|ожидаю|ожидаем|жд[её]тся)\b[^.!?\n]{0,65}"
    r"\b(?:ссылк\w*|фото\w*|видео|материал\w*)\b", re.I)
ORDER_NAME = re.compile(r"\b(?i:заказ(?:\s+оформлен)?\s+на)\s+([А-ЯЁ][а-яё-]+ [А-ЯЁ][а-яё-]+)")
ORDER_LOCATION = re.compile(r"\b(?i:выступлени[яеи]|соревнования)\s+в\s+([А-ЯЁ][а-яё-]+)\b")

ORDER_REASONS = {
    WAIT_REASON,
    "Возврат или отмена", "Проверка платежа", "Проверка архива",
    "Проверка заявки или материалов", "Пришёл чужой материал",
}
ORDER_CONTEXT = re.compile(
    r"\b(?:заказ\w*|заявк\w*|оплат\w*|купил\w*)\b|по моей ссылке", re.I)
NO_DETAILS = re.compile(
    r"не (?:знаю|помню|могу (?:указать|найти)|хочу (?:указывать|сообщать))|"
    r"нет (?:этих )?данных|передайте (?:сотруднику|оператору)", re.I)
LOOKUP_LABELS = {
    "athlete": "ФИО гимнастки",
    "parent": "ФИО родителя",
    "date": "Дата выступления",
    "event": "Мероприятие",
    "email": "Email из заказа",
    "phone": "Телефон из заказа",
    "city": "Город",
    "routine": "Вид программы или снаряд",
    "order_number": "Номер заказа",
}
LOOKUP_REQUIRED = ("athlete", "event", "email", "phone")
SHORT_LABELS = dict(zip(LOOKUP_REQUIRED, ("ФИО гимнастки", "Мероприятие", "Почта", "Номер телефона")))
LEGACY_FIELDS = ("athlete", "parent", "date", "routine", "event", "city", "email", "phone", "order_number")
REFUND_REASON = "Возврат или отмена"
DATE = re.compile(r"\b(?:\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?|"
                  r"\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|"
                  r"сентября|октября|ноября|декабря))\b", re.I)
DETAIL_PATTERNS = {
    "athlete": r"(?:гимнастка|спортсменка|имя и фамилия|фамилия и имя|фио)\s*[:—-]?\s*([А-ЯЁа-яё-]+\s+[А-ЯЁа-яё-]+)",
    "event": r"(?:название мероприятия|мероприятие|турнир|соревнования)\s*[:—-]?\s*[«\"]([^»\"\n]+)[»\"]|(?:название мероприятия|мероприятие|турнир)\s*[:—]\s*([^,\n;.]+)",
    "city": r"(?:город|г\.)\s*[:—-]?\s*([А-ЯЁа-яё-]+(?:[ \t]+[А-ЯЁа-яё-]+){0,2})",
}


TITLED_NAME = re.compile(r"[А-ЯЁ][а-яё-]+(?:[ \t]+[А-ЯЁ][а-яё-]+){1,2}")
EVENT_LINE = re.compile(r'[«"][^»"\n]+[»"]|[А-ЯЁ][А-Яа-яЁё0-9-]+(?:[ \t]+[а-яё0-9-]+){1,6}')
PHONE_LINE = re.compile(r"\+?[\d ()-]{6,20}")
def lookup_step(details):
    skipped = set(details.get("_skipped", []))
    return tuple(key for key in LOOKUP_REQUIRED if key not in details and (key == "athlete" or key not in skipped))

def normalize_form(message, expected=()):
    lines = message.splitlines()
    numbered = re.compile(r"^\s*([1-9])[.)](?:\s+|(?=[А-Яа-яЁёA-Za-z+]))(.+)$")
    numbers = [int(m[1]) for line in lines if (m := numbered.match(line))]
    if not numbers or (not expected and len(numbers)==1):
        if len(lines) == 4 and EMAIL.search(lines[2]) and PHONE.search(lines[3]) and not any(":" in line for line in lines):
            return "\n".join(f"{SHORT_LABELS[k]}: {v}" for k,v in zip(LOOKUP_REQUIRED,lines))
        return message
    fields = expected or LOOKUP_REQUIRED
    if max(numbers) > len(fields):
        fields = LEGACY_FIELDS if max(numbers)>4 else LOOKUP_REQUIRED
    result = []
    for line in lines:
        match = numbered.match(line)
        if not match:
            result.append(line)
            continue
        key = fields[int(match[1]) - 1]
        value = match[2].strip()
        if ":" in value or " — " in value:
            result.append(value)
        else:
            result.append(f"{LOOKUP_LABELS[key]}: {value}")
    return "\n".join(result)


def update_lookup(details, message, expected=()):
    message = normalize_form(message, expected)
    original = details.pop("contact", "")
    for field, pattern in (("email", EMAIL), ("phone", PHONE)):
        match = pattern.search(message) or pattern.search(original)
        if match:
            details[field] = match.group().strip()
    date = DATE.search(PHONE.sub(" ", EMAIL.sub(" ", message)))
    if date:
        value = date.group()
        parts = re.split(r"[./-]", value)
        try:
            if len(parts) > 1:
                year = int(parts[2]) if len(parts) == 3 else 2000
                datetime(year + 2000 if year < 100 else year, int(parts[1]), int(parts[0]))
            elif not 1 <= int(value.split()[0]) <= 31:
                raise ValueError
        except ValueError:
            pass
        else:
            details["date"] = value
    for field, pattern in DETAIL_PATTERNS.items():
        match = re.search(pattern.replace(r"\s", r"[ \t]"), message, re.I)
        if match:
            details[field] = next(value.strip() for value in match.groups() if value)
    for field, pattern in (("athlete", ORDER_NAME), ("city", ORDER_LOCATION)):
        if field not in details:
            match = pattern.search(message)
            if match:
                details[field] = match.group(1)
    labels = {
        "athlete": r"фио(?: гимнастки)?|гимнастка",
        "parent": r"фио родителя|родитель",
        "date": r"дата(?: выступления)?",
        "event": r"(?:название )?мероприятия|мероприятие|турнир",
        "city": r"город",
        "routine": r"вид программы(?: или снаряд)?|снаряд|вид",
        "email": r"e-?mail(?: из заказа)?|почта",
        "phone": r"телефон(?: из заказа)?|номер телефона",
        "order_number": r"номер заказа",
    }
    for field, label in labels.items():
        match = re.search(rf"^\s*(?:\d+[.)]\s*)?(?:{label})[ \t]*[:—][ \t]*([^\n]+)", message, re.I | re.M)
        if not match:
            continue
        value = match.group(1).strip().strip('«»"')
        if value == "(если знаете)":
            continue
        if NO_DETAILS.search(value) or value in {"-", "—"}:
            details.pop(field, None)
            if field in LOOKUP_REQUIRED:
                details["_skipped"] = sorted(set(details.get("_skipped", ())) | {field})
        elif field not in {"date", "email", "phone"}:
            if field not in {"athlete", "parent"} or TITLED_NAME.fullmatch(value.title()):
                details[field] = value[:160]
    if NO_DETAILS.search(details.get("athlete", "")):
        details.pop("athlete", None)
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    if len(lines) >= 3 and any(DATE.fullmatch(line) or EMAIL.fullmatch(line) or PHONE_LINE.fullmatch(line)
                               for line in lines):
        names = [line for line in lines if TITLED_NAME.fullmatch(line)]
        events = [line.strip('«»"') for line in lines if EVENT_LINE.fullmatch(line)
                  and not re.match(r"^(?:спасибо|добрый|доброе|добрая|телефон|почта)\b", line, re.I)]
        if len(names) == 1:
            details.setdefault("athlete", names[0])
        if len(events) == 1:
            details.setdefault("event", events[0])
    if len(lines) == 1 and not NO_DETAILS.search(message):
        value = lines[0].strip('.«»"')
        if "athlete" in expected and TITLED_NAME.fullmatch(value):
            if not re.match(r"^(?:хочу|можно|добрый|доброе|это|не|уже|спасибо)\b", value, re.I):
                details.setdefault("athlete", value)
        if expected == ("event",) and not any((DATE.fullmatch(value), EMAIL.fullmatch(value),
                                                 PHONE_LINE.fullmatch(value))):
            if (re.fullmatch(r"[А-ЯЁа-яёA-Za-z0-9 -]{2,80}", value)
                    and not re.match(r"^(?:спасибо|хорошо|понятно|да|нет|уже|хочу|можно|не)\b", value, re.I)):
                details.setdefault("event", value)
        if expected == ("city",) and TITLED_NAME.fullmatch("Город " + value.title()):
            details.setdefault("city", value)
    if "event" in details and "city" not in details:
        city = re.search(r'[»"],\s*([А-ЯЁ][а-яё-]+(?: [А-ЯЁ][а-яё-]+){0,2})[.!]?\s*$', message)
        if city:
            details["city"] = city.group(1)
    if re.match(r"^(?:не|уже|ещё|еще|будет|выступала|выступила|по|на|из|в|у|мы|моя|наша|нет|можно|где|хочу|подскажите|когда|пока|как|только|пришлите|получила|спасибо|здравствуйте|добрый|доброе|добрая)\b", details.get("athlete", ""), re.I):
        details.pop("athlete", None)
    return lookup_step(details)


def lookup_identity(message):
    fields = {}
    update_lookup(fields, message)
    return fields


def lookup_prompt(step):
    lines = [f"{i}. {SHORT_LABELS[key]}:" for i,key in enumerate(step, 1)]
    return ("Пришлите, пожалуйста, одним сообщением:\n\n" + "\n".join(lines)
            + "\n\nУкажите контакты из заказа. Для отмены напишите «Отменить анкету».")


def read_kb(path=KB):
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    articles = {item["id"]: item for item in records}
    for _, topic, index in RULES:
        articles["pawell-" + topic]["replies"][index]["reply"]
    return articles


SOCIAL_PATTERNS = {
    "Приветствие": r"здравствуйте|здравствуй|здравствуте|здраствуйте|привет|приветствую|добрый (?:день|вечер)|доброе утро|доброй ночи|доброго (?:дня|вечера|времени суток)",
    "Благодарность": r"(?:(?:большое|огромное) )?(?:спасибо|спасибочки|спасибки|спс|благодарю|благодарим)(?: (?:вам|вас|большое|огромное|за ответ|за помощь|за информацию|за оперативность|за разъяснение)){0,3}",
    "Подтверждение": r"хорошо+|ок|ok|окей|понятно|ясно|понял[аи]?|принят[оа]|отлично|ладно|договорились|все понятно|все хорошо|будем ждать|хорошего дня|хорошего вечера|до свидания",
}
SOCIAL_REPLIES = {
    "Приветствие": "Здравствуйте! Чем могу помочь?",
    "Благодарность": "Пожалуйста! 😊",
    "Подтверждение": "Хорошо!",
    "Реакция": "😊",
}


QUIET_PHRASES = frozenset("""
да|нет|ага|угу|неа|конечно|все верно|так точно|именно|верно|подтверждаю|да да|все правильно|именно так|да все так|ну да|ага да|согласна|согласен|согласны|ок|ok|okay|окей|окейно|океюшки|оки|окк|окэ|окэй|хорошо|хорошо поняла|хорошо спасибо|хорошо поняли|хоршо|ладно|договорились|принято|приняла|принял|приняли|ясно|понятно|понятненько|понял|поняла|поняли|поняла вас|понял вас|поняли вас|я поняла|я понял|мы поняли|все понятно|все ясно|теперь понятно|все хорошо|все ок|все отлично|все в порядке|отлично|супер|класс|прекрасно|замечательно|чудесно|здорово|круто|ура|очень хорошо|очень здорово|очень красиво|очень приятно|спасибо|спс|спасиб|спасибки|спасибочки|спасибко|спасибочка|спасибки вам|спасбо|спсибо|спасиба|спасииибо|спасиб большое|спасибо большое|спасибо огромное|огромное спасибо|большое спасибо|огромнейшее спасибо|спасибо вам|вам спасибо|спасибо вам большое|спасибо вам огромное|большое вам спасибо|огромное вам спасибо|спасибо большое вам|спасибо огромное вам|благодарю|благодарим|благодарю вас|благодарим вас|очень благодарна|очень благодарен|очень благодарны|от души спасибо|спасибо за ответ|спасибо за помощь|спасибо за информацию|спасибо за оперативность|спасибо за разъяснение|спасибо за быстрый ответ|спасибо за обратную связь|спасибо жду|спасибо ждем|хорошо жду|хорошо ждем|буду ждать|будем ждать|хорошего дня|хорошего вечера|хороших выходных|всего доброго|всего хорошего|до свидания|до встречи|взаимно|и вам|спасибо и вам|нашла|нашел|нашли|все нашла|все нашел|все нашли|все получилось|получилось|все получила|все получили|все получил|все пришло|все скачала|все скачали|вопрос решен|разобралась|разобрался|разобрались|все работает
""".strip().split("|"))
REACTION = re.compile(r"[👍🙏😊☺🙂❤🤝🌷🌸💐🤗😍🥰👌🤍💕🔥👏💜💖🌹😁😀😄😘🫶🙌🤩💗💞💓💛💚💙💯✅]+[🏻🏼🏽🏾🏿️]*")


def quiet_reply(message):
    text = message.casefold().replace("ё", "е")
    clean = re.sub(r"[\s.,!…()]+", " ", REACTION.sub(" ", text)).strip()
    if not clean:
        return bool(REACTION.search(text))
    if social_kind(message) in {"Благодарность", "Подтверждение"}:
        return True
    clean = re.sub(r"\b(спасиб|хорош)о+\b", r"\1о", clean)
    clean = re.sub(r"\bспаси+бо\b", "спасибо", clean)
    clean = re.sub(r"\bда{2,}\b", "да", clean)
    words = clean.split()
    # Only silence a complete sequence of known phrases.
    ends = {0}
    for start in range(len(words)):
        if start in ends:
            for end in range(start+1, min(len(words), start+5)+1):
                if " ".join(words[start:end]) in QUIET_PHRASES:
                    ends.add(end)
    return len(words) in ends


def social_kind(message):
    if not message.strip() or re.search(r"[?？]", message):
        return None
    clean = re.sub(r"[\s.,!…()🤝🌇😊☺🙂❤️❤🙏👍🌷🌸💐🤗😍🥰👌🤍💕🔥👏💜💖🌹🏻🏼🏽🏾🏿]+", " ",
                   message.lower().replace("ё", "е")).strip()
    if not clean:
        return "Реакция" if re.search(r"[🙏👍❤👌🤝😊]", message) else None
    kinds = set()
    while clean:
        for kind, pattern in SOCIAL_PATTERNS.items():
            match = re.match(r"(?:" + pattern + r")(?= |$)", clean)
            if match:
                kinds.add(kind)
                clean = clean[match.end():].lstrip()
                break
        else:
            return None
    return next(kind for kind in ("Благодарность", "Подтверждение", "Приветствие") if kind in kinds)


GALLERY_SOURCE = re.compile(r"награжд|репортаж|поштуч|wfolio|вфолио|фотогалере|отдельн\w+ (?:фото|кадр)")
GALLERY_BUY = re.compile(r"купить|покуп|приобр|выкуп|заказат|стоимост|цена|сколько стоят|как оплатить|корзин|поштуч")
GALLERY_ISSUE = re.compile(
    r"входят|входит|в пакет|нет фото|нет снимк|фото с выступления|оплатил|оплачен|купил|приобрел|приобрёл|не (?:могу|получ|работ|приш|откры|вид|нажима)|"
    r"ошибк|проблем|неудач|не уда[её]тся|остал[аи]сь в корзине|не получается|нет доступ"
)


def order_check(text):
    text = " ".join(text.casefold().replace("ё", "е").split())
    if GALLERY_SOURCE.search(text) or re.search(r"\bофп\b|трансляц|эфир|расписани|стартов\w* спис", text):
        return False
    if any(topic == "status" and index == 1 and re.search(pattern, text)
           for pattern, topic, index in RULES):
        return False
    media = re.search(r"\b(?:фото(?:графи\w*|чки|чек|к)?|фотк\w*|снимк\w*|видео\w*|материал\w*|съемк\w*|ролик\w*|заказ\w*)\b", text)
    if media and re.search(r"\bготов(?:о|а|ы|ые)?\b|\bготовность\b", text):
        if not re.search(r"\b(?:когда|будут|будет|срок\w*|через сколько|буду|будем|готов[аы] (?:ли вы|заказать|оплатить|купить)|вы готовы|я готова)\b", text):
            return True
    if re.search(r"\b(?:ссылк\w*|письм\w*|почт\w*)\b", text):
        if re.search(r"все равно|до сих пор|так и не|по-прежнему|снова не|в спаме нет|повторно", text):
            return True
    return bool(media and re.search(r"где (?:же )?(?:мои|наши|мое|наше)|так и не (?:получ|приш)|до сих пор нет|не могу скачать|без звука|нет звука", text))


def route(message, articles):
    kind = social_kind(message)
    if kind:
        return "vk", SOCIAL_REPLIES[kind]
    normalized = " ".join(message.lower().split())
    if order_check(message) and not re.search(r"возврат|верн\w* деньги|чуж\w* (?:фото|видео)", normalized):
        return "max", "Проверка заявки или материалов"
    waiting = WAITING.search(message)
    if waiting and (ORDER_CONTEXT.search(message) or ORDER_LOCATION.search(message) or lookup_identity(message)):
        return "max", WAIT_REASON
    for pattern, reason in REFERRALS:
        if re.search(pattern, normalized):
            return "max", reason
    if EMAIL.search(message) or PHONE.search(message) or URL.search(message):
        return "max", "Клиент прислал контакт или ссылку"
    if GALLERY_SOURCE.search(normalized) or ("корзин" in normalized and "фото" in normalized):
        if GALLERY_ISSUE.search(normalized) and GALLERY_BUY.search(normalized):
            return "max", "Проверка заявки или материалов"
        if GALLERY_SOURCE.search(normalized) and GALLERY_BUY.search(normalized):
            return "vk", articles["pawell-gallery"]["replies"][1]["reply"]
    if waiting:
        return "vk", articles["pawell-status"]["replies"][0]["reply"]
    matches = [(topic, index) for pattern, topic, index in RULES if re.search(pattern, normalized)]
    if ("mail", 0) in matches:
        public_links = [item for item in matches if item[0] in {"gallery", "live"}]
        if public_links and not re.search(r"почт|письм|email|оплат|заказ", normalized):
            matches = [item for item in matches if item != ("mail", 0)]
    if len(matches) > 1:
        # A specific partial delivery question can also contain a general ETA question.
        if set(matches) == {("status", 0), ("status", 1)}:
            matches = [("status", 1)]
        else:
            return "max", "В сообщении несколько вопросов"
    if matches:
        topic, index = matches[0]
        if topic in {"gallery", "live", "payment", "event", "schedule"} and not re.search(
                r"\?|(?:^|\s)(?:где|как|когда|сколько|подскажите|покажите|ищу|не могу найти|не нахожу|нужна|нужен)(?:\s|$)",
                normalized):
            return "max", "Нет однозначного готового ответа"
        return "vk", articles["pawell-" + topic]["replies"][index]["reply"]
    return "max", "Нет однозначного готового ответа"


@contextmanager
def database(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize(path):
    with database(path) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS followup_batches(outbox_id INTEGER PRIMARY KEY, ready REAL);
            CREATE TABLE IF NOT EXISTS automation(id INTEGER PRIMARY KEY, paused INTEGER NOT NULL);
            INSERT OR IGNORE INTO automation VALUES(1,0);
            CREATE TABLE IF NOT EXISTS skipped_vk(event INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS team_commands(mid TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS max_reply_intents (
                chat_id INTEGER NOT NULL, mid TEXT NOT NULL, actor INTEGER NOT NULL,
                PRIMARY KEY (chat_id, mid, actor)
            );
            CREATE TABLE IF NOT EXISTS max_reply_previews (
                outbox_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, mid TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS max_confirm_cards (
                chat_id INTEGER NOT NULL, mid TEXT NOT NULL, PRIMARY KEY (chat_id, mid)
            );
            CREATE TABLE IF NOT EXISTS paused_peers (peer INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, peer INTEGER NOT NULL, body TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cases (
                id INTEGER PRIMARY KEY, peer INTEGER NOT NULL,
                reason TEXT NOT NULL, open INTEGER NOT NULL DEFAULT 1
            );
            DROP INDEX IF EXISTS one_open_case;
            CREATE INDEX IF NOT EXISTS open_cases_by_peer ON cases(peer,id) WHERE open=1;
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY, event INTEGER NOT NULL, peer INTEGER NOT NULL,
                channel TEXT NOT NULL, body TEXT NOT NULL, ack INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', case_id INTEGER
            );
            CREATE INDEX IF NOT EXISTS sent_auto_replies_by_peer ON outbox(peer)
                WHERE channel='vk' AND event>0 AND state='sent';

            CREATE TABLE IF NOT EXISTS max_cards (
                chat_id INTEGER NOT NULL, mid TEXT NOT NULL,
                vk_peer INTEGER NOT NULL, case_id INTEGER NOT NULL,
                PRIMARY KEY(chat_id,mid)
            );
            CREATE TABLE IF NOT EXISTS max_operator_messages (
                id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, mid TEXT NOT NULL,
                UNIQUE(chat_id,mid)
            );
            CREATE TABLE IF NOT EXISTS max_cursors (
                chat_id INTEGER PRIMARY KEY, marker INTEGER NOT NULL
            );
        """)
        if "lookup" not in {row["name"] for row in db.execute("PRAGMA table_info(cases)")}:
            db.execute("ALTER TABLE cases ADD COLUMN lookup TEXT")
        if "case_id" not in {row["name"] for row in db.execute("PRAGMA table_info(events)")}:
            db.execute("ALTER TABLE events ADD COLUMN case_id INTEGER")
            db.execute("""UPDATE events SET case_id=(SELECT o.case_id FROM outbox o
                       WHERE o.event=events.id AND o.peer=events.peer AND o.case_id IS NOT NULL
                       ORDER BY o.id DESC LIMIT 1)""")
        db.execute("CREATE INDEX IF NOT EXISTS events_by_case ON events(case_id,id)")


def close_case(db, case_id):
    closed = db.execute("UPDATE cases SET open=0 WHERE id=? AND open=1", (case_id,)).rowcount
    if closed:
        db.execute("""DELETE FROM max_reply_intents WHERE (chat_id,mid) IN
                      (SELECT chat_id,mid FROM max_cards WHERE case_id=?)""", (case_id,))
        db.execute("""UPDATE outbox SET state='cancelled' WHERE case_id=? AND channel='max_preview'
                      AND state IN ('pending','failed','sent')""", (case_id,))
        db.execute("""UPDATE outbox SET state='cancelled'
                      WHERE case_id=? AND event>0 AND state IN ('pending','failed')""", (case_id,))
        db.execute("""DELETE FROM followup_batches WHERE outbox_id IN
                      (SELECT id FROM outbox WHERE case_id=?)""", (case_id,))
    return bool(closed)


def enqueue(db, event, peer, channel, body, ack=False, case_id=None):
    db.execute("INSERT INTO outbox(event,peer,channel,body,ack,case_id) VALUES(?,?,?,?,?,?)",
               (event, peer, channel, body, int(ack), case_id))


def case_card(db, case, peer, reason, current, is_update, group, lookup=None):
    dialog = f"Диалог ВК: https://vk.com/gim{group}?sel={peer}"
    parent = (lookup or {}).get("parent")
    title = f"Обращение №{case}"
    if parent:
        title += f" · {parent}"
    elif lookup:
        title += " · ФИО родителя не указано"
    if is_update:
        return f"Дополнение к №{case}\n\n— {current[:3800]}"
    opening = db.execute("SELECT body FROM events WHERE id=?", (lookup["_opening"],)).fetchone() if lookup else None
    question = opening["body"] if opening else current
    sections = [title, f"🟠 Ожидает ответа специалиста\n{reason}", "💬 ВОПРОС КЛИЕНТА\n\n— " + question[:900]]
    if parent:
        sections.append(f"Родитель по анкете: {parent[:160]}")
    if lookup:
        sections.append(f"🤸 ГИМНАСТКА\n\n{lookup.get('athlete', 'не указано')}")
        performance = {"date": "Дата", "event": "Мероприятие", "city": "Город", "routine": "Снаряд или программа"}
        sections.append("🏆 ВЫСТУПЛЕНИЕ\n\n" + "\n".join(
            f"{label}: {lookup.get(field, 'не указано')}" for field, label in performance.items()
            if field != "routine" or field in lookup
        ))
        sections.append("📋 ДАННЫЕ ЗАКАЗА\n\n" + "\n".join(
            f"{LOOKUP_LABELS[field]}: {lookup.get(field, 'не указано')}"
            for field in ("order_number", "email", "phone") if field != "order_number" or field in lookup
        ))
    links = list(dict.fromkeys(link.rstrip(".,);]") for row in db.execute(
        "SELECT body FROM events WHERE case_id=? ORDER BY id DESC LIMIT 8", (case,)
    ) for link in URL.findall(row["body"])))
    if links:
        sections.append("ССЫЛКИ КЛИЕНТА\n\n" + "\n\n".join(links)[:600])
    sections.append(f"👤 КЛИЕНТ ВК\n\n  Профиль: https://vk.com/id{peer}\n{dialog}")
    return "\n\n".join(sections)


SPECIALIST = "Позвать специалиста"


def handle_message(db, articles, event, peer, message, group, attachments=False, handoff_channel="max",
                   source_event=None):
    channel, body = route(message, articles)
    if attachments:
        order_reason = body if channel != "vk" and body in ORDER_REASONS else None
        channel = "max"
        body = order_reason or "В сообщении есть вложение, его нужно посмотреть в ВК"
    opened = db.execute(
        "SELECT id,reason,lookup FROM cases WHERE peer=? AND open=1 ORDER BY id DESC LIMIT 1",
        (peer,),
    ).fetchone()
    requested = message.strip().casefold() == SPECIALIST.casefold() or source_event is not None
    opening_event = event
    if not requested and not attachments:
        if quiet_reply(message) or (opened and social_kind(message)):
            if not opened:
                return
            if opened["lookup"] and not json.loads(opened["lookup"]).get("_forwarded"):
                db.execute("UPDATE events SET case_id=? WHERE id=?", (opened["id"], event))
                return
    if requested and not attachments:
        if opened:
            delivered = db.execute("""SELECT 1 FROM outbox WHERE case_id=? AND ack=1
                                      AND state IN ('pending','sending','sent')""", (opened["id"],)).fetchone()
            if delivered or (opened["lookup"] and not json.loads(opened["lookup"]).get("_forwarded")):
                return
        channel, body = "max", "Клиент попросил подключить специалиста"
        original = db.execute("""SELECT e.id,e.body,o.body AS answer FROM events e JOIN outbox o ON o.event=e.id AND o.peer=e.peer
                                 WHERE e.peer=? AND e.id<? AND o.channel='vk' AND o.state='sent'
                                 AND o.case_id IS NULL AND (? IS NULL OR e.id=?)
                                 AND e.id>COALESCE((SELECT MAX(id) FROM events WHERE peer=? AND case_id IS NOT NULL),0)
                                 ORDER BY e.id DESC LIMIT 1""",
                              (peer, event, source_event, source_event, peer)).fetchone()
        if original:
            message = original["body"]
            opening_event = original["id"]
            order_answers = {reply["reply"] for topic in ("status", "mail", "tech")
                             for reply in articles["pawell-" + topic]["replies"]}
            if (original["answer"] in order_answers
                    or re.search(r"заказал|оплатил|купил|мо[йя] заказ|моей ссылке", message, re.I)):
                body = "Проверка заявки или материалов"
    if opened and opened["lookup"] and message.strip().casefold() in {"отменить анкету", "отмена анкеты"}:
        if not json.loads(opened["lookup"]).get("_forwarded"):
            close_case(db, opened["id"])
            enqueue(db, event, peer, "vk", "Анкета отменена. Можете задать новый вопрос.")
            return
    if channel == "vk" and not opened:
        enqueue(db, event, peer, channel, body)
        return
    case = opened["id"] if opened else db.execute(
        "INSERT INTO cases(peer,reason) VALUES(?,?)", (peer, body)).lastrowid
    db.execute("UPDATE events SET case_id=? WHERE id=? AND peer=?", (case, event, peer))
    reason = opened["reason"] if opened else body
    lookup = json.loads(opened["lookup"]) if opened and opened["lookup"] else None
    first_wait = not opened and reason == WAIT_REASON
    if not opened and (reason in ORDER_REASONS or (not requested and ORDER_CONTEXT.search(message))):
        lookup = {"_opening": opening_event}
    if lookup and not lookup.get("_forwarded"):
        # Convert contacts saved by the previous, single-contact questionnaire.
        update_lookup(lookup, "")
        expected = lookup_step(lookup) if opened and lookup.get("_step") else ()
        current = update_lookup(lookup, message, expected)
        if len(expected) == 1 and NO_DETAILS.fullmatch(message.strip().rstrip(".!")):
            forgotten = {field for field in expected if field not in lookup}
            if forgotten:
                lookup["_skipped"] = sorted(set(lookup.get("_skipped", [])) | forgotten)
                current = lookup_step(lookup)
        if current:
            prompt = lookup_prompt(current)
            if "phone" in current and any(PHONE_LINE.fullmatch(line.strip()) and
                    not PHONE.fullmatch(line.strip()) for line in message.splitlines()):
                prompt = "Похоже, в номере телефона не хватает цифр. " + prompt
            if first_wait:
                prompt = WAIT_REPLY + "\n\n" + prompt
            elif not opened and reason == REFUND_REASON:
                prompt = "Здравствуйте! Проверим, возможен ли возврат по вашей съёмке.\n\n" + prompt
            enqueue(db, event, peer, "vk", prompt, case_id=case)
            lookup["_step"] = list(current)
            lookup.pop("_asked", None)
            db.execute("UPDATE cases SET lookup=? WHERE id=?", (json.dumps(lookup), case))
            return
        lookup["_forwarded"] = True
        db.execute("UPDATE cases SET lookup=? WHERE id=?", (json.dumps(lookup), case))
        enqueue(db, event, peer, handoff_channel,
                case_card(db, case, peer, reason, message, False, group, lookup), True, case)
        return
    handed_off = opened and db.execute(
        """SELECT 1 FROM outbox WHERE case_id=? AND channel IN ('max','local')
           AND ack=1 AND state IN ('pending','sending','sent')""", (case,)
    ).fetchone()
    if opened and not handed_off:
        db.execute("""UPDATE outbox SET state='cancelled' WHERE case_id=? AND ack=1
                      AND channel IN ('max','local') AND state='failed'""", (case,))
    card = case_card(db, case, peer, reason, message, bool(handed_off), group, lookup)
    if handed_off and handoff_channel == "max":
        now = control.time.time()
        pending = db.execute("""SELECT o.id,o.body FROM outbox o JOIN followup_batches b ON b.outbox_id=o.id
            WHERE o.case_id=? AND o.peer=? AND o.state='pending' AND b.ready>?
            ORDER BY o.id DESC LIMIT 1""", (case, peer, now)).fetchone()
        if pending:
            combined = pending["body"] + "\n\n— " + message
            if len(combined) <= 3900:
                db.execute("UPDATE outbox SET body=? WHERE id=?", (combined, pending["id"]))
                return
        enqueue(db, event, peer, "max", card, False, case)
        db.execute("INSERT OR REPLACE INTO followup_batches VALUES(last_insert_rowid(),?)", (now + 5,))
        return
    enqueue(db, event, peer, handoff_channel, card, not handed_off, case)


def set_auto_replies(db, peer, enabled):
    if enabled:
        db.execute("DELETE FROM paused_peers WHERE peer=?", (peer,))
    else:
        db.execute("INSERT OR IGNORE INTO paused_peers VALUES (?)", (peer,))
        db.execute("""UPDATE outbox SET state='cancelled'
                      WHERE peer=? AND channel='vk' AND event>0 AND state IN ('pending','failed')""", (peer,))


def auto_replies_paused(db, peer):
    return db.execute("SELECT 1 FROM paused_peers WHERE peer=?", (peer,)).fetchone() is not None


def accept(path, articles, event, peer, message, group, attachments=False, handoff_channel="max", source_event=None):
    with database(path) as db:
        inserted = db.execute("INSERT OR IGNORE INTO events(id,peer,body) VALUES (?,?,?)",
                              (event, peer, message)).rowcount
        active_card = db.execute("""SELECT 1 FROM cases JOIN max_cards ON cases.id=max_cards.case_id
                                    WHERE cases.peer=? AND cases.open=1 LIMIT 1""", (peer,)).fetchone()
        if inserted and not active_card and control.paused(db):
            db.execute("INSERT INTO skipped_vk VALUES (?)",(event,))
            return
        if inserted and (active_card or (not control.paused(db) and not auto_replies_paused(db, peer))):
            handle_message(db, articles, event, peer, message, group, attachments, handoff_channel, source_event)


def reply_to_edit(path, articles, event, peer, message):
    channel, body = route(message, articles)
    if quiet_reply(message) or social_kind(message) or channel != "vk":
        return False
    with database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if control.paused(db) or auto_replies_paused(db, peer) or not db.execute(
            "SELECT 1 FROM events WHERE id=? AND peer=? AND id NOT IN (SELECT event FROM skipped_vk)", (event, peer)
        ).fetchone():
            return False
        if db.execute("SELECT 1 FROM cases WHERE peer=? AND open=1", (peer,)).fetchone():
            return False
        handled = db.execute(
            """SELECT 1 FROM outbox WHERE event=? AND peer=?
               AND (ack=1 OR (channel='vk' AND body NOT IN (?,?)))""",
            (event, peer, UPDATE_ACK, HANDOFF_DELAY)).fetchone()
        if handled:
            return False
        db.execute("UPDATE events SET body=? WHERE id=? AND peer=?", (message, event, peer))
        enqueue(db, event, peer, "vk", body)
        return True


def request_json(request, tls=None):
    try:
        with urlopen(request, timeout=10, context=tls) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from None


class Delivery:
    def __init__(self, vk_token, vk_version, max_token, max_chat, max_ca=None):
        self.vk_token, self.vk_version = vk_token, vk_version
        self.max_token, self.max_chat = max_token, max_chat
        self.tls = ssl.create_default_context()
        if max_ca:
            self.tls.load_verify_locations(cafile=max_ca)

    def check_max_chat(self):
        url = f"https://platform-api2.max.ru/chats/{self.max_chat}"
        result = request_json(Request(url, headers={"Authorization": self.max_token}), self.tls)
        if result.get("chat_id") != self.max_chat or result.get("type") != "chat":
            raise RuntimeError("MAX_CHAT_ID должен указывать на групповой чат")

    def vk_profile_name(self, peer):
        request = Request("https://api.vk.com/method/users.get", data=urlencode({
            "user_ids": peer, "access_token": self.vk_token, "v": self.vk_version,
        }).encode())
        try:
            profiles = request_json(request).get("response", [])
            profile = next((item for item in profiles if item.get("id") == peer), {})
            name = " ".join(str(profile.get(key) or "") for key in ("last_name", "first_name"))
            return " ".join(name.split())[:120] or "Имя профиля недоступно"
        except (OSError, RuntimeError, ValueError, AttributeError, TypeError):
            return "Имя профиля недоступно"

    def send(self, item):
        if item["channel"] in {"max", "max_preview"}:
            body = item["body"]
            payload = {}
            if item["channel"] == "max_preview":
                draft = json.loads(body)
                body = f"Черновик ответа · №{item['case_id']}\n\n{draft['text'][:3500]}"
                payload["attachments"] = [{"type": "inline_keyboard", "payload": {"buttons": [[
                    {"type": "callback", "text": "Отправить в ВК", "payload": f"send:{item['id']}"},
                    {"type": "callback", "text": "Отменить", "payload": f"discard:{item['id']}"},
                ]]}}]
            if item["channel"] == "max" and "case_id" in item.keys() and item["case_id"] and "reply_mid" not in item.keys():
                peer = item["peer"]
                name = self.vk_profile_name(peer)
                if name == "Имя профиля недоступно":
                    name = f"ВК id{peer}"
                body = f"Обращение №{item['case_id']} · {name}\n" + body.partition("\n")[2]
                payload["attachments"] = [{
                    "type": "inline_keyboard",
                    "payload": {"buttons": [[{
                        "type": "callback",
                        "text": "Ответить",
                        "payload": f"reply:{item['case_id']}",
                    }], [{
                        "type": "callback",
                        "text": "Закрыть обращение",
                        "payload": f"close:{item['case_id']}",
                    }], [{
                        "type": "callback",
                        "text": "Отключить автоответы",
                        "payload": f"pause:{item['case_id']}",
                    }, {
                        "type": "callback",
                        "text": "Включить автоответы",
                        "payload": f"resume:{item['case_id']}",
                    }]]},
                }]
                payload["attachments"][0]["payload"]["buttons"].append(
                    [{"type":"callback","text":"Статус бота","payload":"bot:status"}])
            if "reply_mid" in item.keys() and item["reply_mid"]:
                payload["link"] = {"type":"reply", "mid":item["reply_mid"]}
            payload["text"] = body
            request = Request(MAX_URL + "?" + urlencode({"chat_id": self.max_chat,
                              "disable_link_preview": "true"}),
                              data=json.dumps(payload, ensure_ascii=False).encode(),
                              headers={"Authorization": self.max_token, "Content-Type": "application/json"})
            try:
                result = request_json(request, self.tls)
            except RuntimeError as exc:
                if "link" not in payload or str(exc) not in ("HTTP 400", "HTTP 404"):
                    raise
                del payload["link"]
                request.data = json.dumps(payload, ensure_ascii=False).encode()
                result = request_json(request, self.tls)
            mid = result.get("message", {}).get("body", {}).get("mid")
            if not isinstance(mid, str) or not mid:
                raise RuntimeError("MAX не подтвердил отправку")
            return self.max_chat, mid
        else:
            key = f'{item["peer"]}:{item["event"]}'.encode()
            receipt_keys = {WAIT_REPLY: b":wait-eta", UPDATE_ACK: b":update",
                            HANDOFF_DELAY: b":handoff-delay"}
            key += receipt_keys.get(item["body"], b"")
            random_id = (int.from_bytes(hashlib.sha256(key).digest()[:4], "big") & 0x7fffffff) or 1
            message = item["body"]
            if "introduce" in item.keys() and item["introduce"]:
                answer = re.sub(r"^Здравствуйте[!.]\s*", "", message, count=1)
                message = f"{INTRODUCTION}\n\n{answer}" if answer else INTRODUCTION
            params = {
                "peer_id": item["peer"], "random_id": random_id, "message": message,
                "access_token": self.vk_token, "v": self.vk_version,
            }
            if (item["event"] > 0 and ("case_id" not in item.keys() or item["case_id"] is None)
                    and item["body"] not in SOCIAL_REPLIES.values()):
                action = {"type": "text", "label": SPECIALIST,
                          "payload": json.dumps({"specialist": item["event"]})}
                params["keyboard"] = json.dumps({
                    "inline": True, "buttons": [[{"action": action, "color": "primary"}]]
                }, ensure_ascii=False)
            request = Request("https://api.vk.com/method/messages.send", data=urlencode(params).encode())
            result = request_json(request)
            error = result.get("error") or {}
            code = error.get("error_code")
            if ("keyboard" in params and "response" not in result and
                    (code in (911, 912) or (code == 100 and "keyboard" in str(error.get("error_msg")).lower()))):
                print(f"VK messages.send: код {code}, повтор без клавиатуры", flush=True)
                del params["keyboard"]
                params["message"] += "\n\nДля связи с сотрудником напишите «Позвать специалиста»."
                result = request_json(Request(request.full_url, data=urlencode(params).encode()))
            if "response" not in result:
                raise RuntimeError(f"VK API: {result.get('error', {}).get('error_code', '?')}")


def add_context(path, item, delivery):
    peer = item["peer"]
    with database(path) as db:
        previous = db.execute("""SELECT MAX(id) FROM events WHERE peer=? AND case_id IS NOT NULL
                                 AND case_id<>? AND id<?""", (peer, item["case_id"], item["event"])).fetchone()[0] or 0
        opening = db.execute("SELECT MIN(id) FROM events WHERE case_id=?", (item["case_id"],)).fetchone()[0]
        automatic = {row[0] for row in db.execute(
            "SELECT body FROM outbox WHERE peer=? AND event>0 AND channel='vk' AND state='sent' ORDER BY id DESC LIMIT 30",
            (peer,))}
        fields = json.loads(db.execute("SELECT lookup FROM cases WHERE id=?", (item["case_id"],)).fetchone()[0] or "{}")
    request = Request("https://api.vk.com/method/messages.getHistory", data=urlencode({
        "peer_id": peer, "count": 30, "access_token": delivery.vk_token, "v": delivery.vk_version,
    }).encode())
    try:
        history = request_json(request)["response"]["items"]
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        history = []
        print("MAX: история ВК недоступна, используем сообщения обращения", flush=True)
    rows = []
    latest = next((m["date"] for m in history if m["id"] == item["event"]), None)
    if not latest:
        with database(path) as db:
            history = [dict(id=r[0], text=r[1], peer_id=peer, date=0) for r in db.execute(
                "SELECT id,body FROM events WHERE peer=? AND case_id=? AND id<=? ORDER BY id DESC LIMIT 10",
                (peer,item["case_id"],item["event"]))]
        latest = 0
    known = {str(value).strip().casefold() for value in fields.values()}
    for message in history:
        mid = message["id"]
        if mid > item["event"] or message.get("peer_id") != peer:
            continue
        if mid <= previous or latest - message["date"] > 86400:
            break
        text = (message.get("text") or "").strip()
        if not text or mid in (opening,item["event"],fields.get("_opening")) or text.casefold() in known:
            continue
        if message.get("out"):
            if "Отменить анкету" in text or text in (ACK, UPDATE_ACK, HANDOFF_DELAY) or "заполните, пожалуйста, одним сообщением" in text:
                continue
            short = text.removeprefix(INTRODUCTION).strip()
            author = "Эдипаш" if text in automatic or text.startswith(INTRODUCTION) else "Сотрудник"
            text = short
        else:
            if EMAIL.search(text) or PHONE.search(text) or re.search(r"(?im)^\s*(?:\d+[.)]\s*)?(?:фио|город|дата|мероприятие|турнир|снаряд|номер заказа)\s*[:—]", text):
                continue
            author = "Клиент"
        stamp = datetime.fromtimestamp(message["date"], timezone(timedelta(hours=7))).strftime("%H:%M")
        excerpt = " ".join(text.split())
        rows.append(f"{author}" + (f" · {stamp}" if latest else "") + f"\n— {excerpt[:180]}" + ("…" if len(excerpt) > 180 else ""))
        if len(rows) == 5:
            break
    if not rows:
        return item
    body = item["body"]
    end = next((body.index(label) for label in ("\n\nДиалог ВК:", "\n\n🤸 ", "\n\nССЫЛКИ КЛИЕНТА", "\n\n👤 ") if label in body), len(body))
    while rows:
        context = "\n\n📝 КОНТЕКСТ ПЕРЕПИСКИ\n\n" + "\n\n".join(reversed(rows))
        if len(body) + len(context) <= 3750:
            return dict(item, body=body[:end] + context + body[end:])
        rows.pop()
    return item


def process_one(path, delivery, *, batch=False):
    with database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        item = db.execute("""SELECT o.* FROM outbox o LEFT JOIN followup_batches b ON b.outbox_id=o.id
            WHERE o.state='pending' AND (b.ready IS NULL OR b.ready<=? OR ?) ORDER BY o.id LIMIT 1""",
            (control.time.time(), not batch)).fetchone()
        if item is None:
            return False
        if item["event"] > 0 and item["channel"] == "vk" and (control.paused(db) or auto_replies_paused(db, item["peer"])):
            db.execute("UPDATE outbox SET state='cancelled' WHERE id=?", (item["id"],))
            return True
        db.execute("UPDATE outbox SET state='sending' WHERE id=?", (item["id"],))
        db.execute("DELETE FROM followup_batches WHERE outbox_id=?", (item["id"],))
        introduce = item["channel"] == "vk" and item["event"] > 0 and not db.execute(
            """SELECT 1 FROM outbox WHERE peer=? AND channel='vk' AND event>0 AND state='sent' LIMIT 1""",
            (item["peer"],),
        ).fetchone()
    try:
        if item["channel"] == "max" and item["case_id"] and not item["ack"] and isinstance(delivery, Delivery):
            with database(path) as db:
                original = db.execute("SELECT mid FROM max_cards WHERE case_id=? AND vk_peer=? AND chat_id=? ORDER BY rowid LIMIT 1",
                    (item["case_id"],item["peer"],getattr(delivery,"max_chat",None))).fetchone()
            item = dict(item, reply_mid=original[0] if original else None)
        if item["channel"] == "max" and item["case_id"] and item["ack"] and isinstance(delivery, Delivery):
            try:
                item = add_context(path, item, delivery)
            except (KeyError, TypeError, ValueError, OSError, RuntimeError, AttributeError, OverflowError):
                print("История ВК недоступна, отправляем основную карточку.", flush=True)
        receipt = delivery.send(dict(item, introduce=True) if introduce else item)
    except (OSError, ValueError, RuntimeError, AttributeError, TypeError) as exc:
        # Do not log request URLs, API responses, credentials or customer text.
        if re.fullmatch(r"VK API: (?:[0-9]{1,6}|\?)|HTTP [0-9]{3}", str(exc)):
            print(f"Delivery #{item['id']} {item['channel']}: {exc}", flush=True)
        print(f"Delivery #{item['id']} {item['channel']} failed ({type(exc).__name__})", flush=True)
        with database(path) as db:
            db.execute("UPDATE outbox SET state='failed' WHERE id=?", (item["id"],))
            if item["event"] < 0 and item["channel"] in {"vk", "max_preview"}:
                enqueue(db, item["event"], item["peer"], "max",
                        f"⚠️ №{item['case_id']} · Отправка не подтверждена. Проверьте диалог ВК. Запись #{item['id']}.")
            if item["ack"] and item["channel"] in {"max", "local"} and not auto_replies_paused(db, item["peer"]) and not db.execute(
                "SELECT 1 FROM outbox WHERE event=? AND peer=? AND channel='vk' AND body=?",
                (item["event"], item["peer"], HANDOFF_DELAY)).fetchone():
                enqueue(db, item["event"], item["peer"], "vk", HANDOFF_DELAY, case_id=item["case_id"])
    else:
        with database(path) as db:
            db.execute("UPDATE outbox SET state='sent' WHERE id=?", (item["id"],))
            if item["channel"] == "max_preview" and isinstance(receipt, tuple):
                db.execute("INSERT INTO max_reply_previews VALUES (?,?,?)", (item["id"], *receipt))
            if item["channel"] == "max" and item["case_id"] and isinstance(receipt, tuple):
                chat_id, mid = receipt
                db.execute("INSERT OR IGNORE INTO max_cards VALUES (?,?,?,?)",
                           (chat_id, mid, item["peer"], item["case_id"]))
                db.execute("INSERT OR IGNORE INTO max_confirm_cards VALUES (?,?)", (chat_id, mid))
            if item["event"] < 0 and item["channel"] == "vk":
                print(f"Ответ отправлен в ВК · обращение №{item['case_id']}", flush=True)
                if db.execute("SELECT 1 FROM outbox WHERE event=? AND channel='max_preview' AND state='confirmed'",
                              (item["event"],)).fetchone():
                    enqueue(db, item["event"], item["peer"], "max",
                            f"№{item['case_id']} · Ответ отправлен в ВК.")
            if (item["ack"] and item["channel"] in {"max", "local"}
                    and not auto_replies_paused(db, item["peer"]) and db.execute(
                        "SELECT 1 FROM cases WHERE id=? AND open=1", (item["case_id"],)
                    ).fetchone()):
                already_answered = db.execute(
                    """SELECT 1 FROM outbox WHERE event=? AND peer=? AND channel='vk'
                       AND body NOT IN (?,?)""",
                    (item["event"], item["peer"], WAIT_REPLY, HANDOFF_DELAY)).fetchone()
                if not already_answered:
                    enqueue(db, item["event"], item["peer"], "vk", ACK, case_id=item["case_id"])
    return True


def worker(path, delivery, stop):
    while not stop.is_set():
        try:
            control.last_worker = control.time.monotonic()
            stop.wait(0.6 if process_one(path, delivery, batch=True) else 0.35)
        except sqlite3.Error as exc:
            print(f"Ошибка очереди: {type(exc).__name__}", flush=True)
            stop.wait(2)


def callback_handler(path, articles, group, secret, confirmation):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *_):
            pass

        def respond(self, status, body):
            value = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(value)))
            self.end_headers()
            self.wfile.write(value)

        def do_GET(self):
            self.respond(200, "ok") if self.path == "/health" else self.respond(404, "not found")

        def do_POST(self):
            if self.path != "/vk":
                return self.respond(404, "not found")
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 128 * 1024:
                    return self.respond(413, "invalid size")
                event = json.loads(self.rfile.read(size))
                if not isinstance(event, dict):
                    return self.respond(400, "invalid event")
                supplied = str(event.get("secret", "")).encode()
                if event.get("group_id") != group or not hmac.compare_digest(supplied, secret.encode()):
                    return self.respond(403, "forbidden")
                if event.get("type") == "confirmation":
                    return self.respond(200, confirmation)
                if event.get("type") == "message_new":
                    msg = event["object"]["message"]
                    peer, sender, message_id = msg["peer_id"], msg["from_id"], msg["id"]
                    if (not msg.get("out") and type(peer) is int and 0 < peer < 2_000_000_000
                            and sender == peer and type(message_id) is int and message_id > 0):
                        body = msg.get("text") or "[сообщение без текста]"
                        if not isinstance(body, str):
                            return self.respond(400, "invalid message")
                        has_attachment = bool(msg.get("attachments") or msg.get("fwd_messages")
                                              or msg.get("reply_message"))
                        accept(path, articles, message_id, peer, body[:4000], group, has_attachment)
            except (KeyError, TypeError, ValueError):
                return self.respond(400, "invalid event")
            except sqlite3.Error:
                return self.respond(503, "retry")
            self.respond(200, "ok")
    return Handler


def load_settings():
    config = ROOT / ".env"
    lines = config.read_text(encoding="utf-8-sig").splitlines() if config.exists() else []
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip() and not key.lstrip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip())
    required = ["VK_GROUP_ID", "VK_SECRET", "VK_CONFIRMATION", "VK_TOKEN",
                "MAX_TOKEN", "MAX_CHAT_ID"]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise SystemExit("Заполните в .env: " + ", ".join(missing))
    return os.environ


def main():
    parser = argparse.ArgumentParser(description="Pawell.ru: тестовый бот ВК и MAX")
    parser.add_argument("action", choices=["serve", "cases", "close", "outbox", "retry", "test-max"])
    parser.add_argument("id", nargs="?", type=int)
    args = parser.parse_args()
    if args.action in {"close", "retry"} and args.id is None:
        parser.error("Нужен ID из команды cases или outbox")
    initialize(DB)
    if args.action in {"serve", "test-max"}:
        env = load_settings()
        group = int(env["VK_GROUP_ID"])
        delivery = Delivery(env["VK_TOKEN"], env.get("VK_API_VERSION", "5.199"),
                            env["MAX_TOKEN"], int(env["MAX_CHAT_ID"]), env.get("MAX_CA_FILE"))
        delivery.check_max_chat()
        if args.action == "test-max":
            delivery.send({"channel": "max", "body": "Тест Pawell.ru: чат команды подключён."})
            print("Тестовое сообщение отправлено в MAX")
            return
        handler = callback_handler(DB, read_kb(), group, env["VK_SECRET"], env["VK_CONFIRMATION"])
        stop = threading.Event()
        with ThreadingHTTPServer(("127.0.0.1", int(env.get("PORT", "8080"))), handler) as server:
            task = threading.Thread(target=worker, args=(DB, delivery, stop), daemon=True)
            task.start()
            print(f"Пилот Pawell.ru · ВК {group} · порт {server.server_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                task.join()
        return
    with database(DB) as db:
        if args.action == "cases":
            rows = db.execute("SELECT id,reason FROM cases WHERE open=1 ORDER BY id")
        elif args.action == "close":
            print("Закрыто" if close_case(db, args.id) else "Открытое обращение не найдено")
            return
        elif args.action == "outbox":
            rows = db.execute("SELECT id,channel,state FROM outbox WHERE state IN ('failed','sending')")
        else:
            count = db.execute("UPDATE outbox SET state='pending' WHERE id=? AND state IN ('failed','sending')",
                               (args.id,)).rowcount
            print("Возвращено в очередь" if count else "Запись для повтора не найдена")
            return
        for row in rows:
            print(*row, sep=" | ")


if __name__ == "__main__":
    main()


