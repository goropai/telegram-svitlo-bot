"""Бот: читає графіки з каналу, попереджає про відключення/включення світла.

Telethon-клієнт під вашим акаунтом читає канал (підписаний акаунт),
а повідомлення надсилає окремий бот (BOT_TOKEN).
"""
import asyncio
import json
import logging
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from telethon import TelegramClient, events, functions, types

from ocr_date import image_date
from parser import fmt, parse_outages
from plug import PowerTracker, find_by_mac, mac_of, probe, tcp_open

log = logging.getLogger("svitlo")


def _load_env(path=Path(__file__).with_name(".env")):
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition("=")
            if sep and not k.lstrip().startswith("#"):
                os.environ.setdefault(k.strip(), v.strip())


_load_env()

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
# Значення з .env - лише початкові; потім їх можна змінити командами /queue і /channel.
DEFAULT_CHANNEL = os.environ.get("CHANNEL", "")  # @username або числовий id каналу
OWNER_ID = int(os.environ["OWNER_ID"]) if os.environ.get("OWNER_ID") else None  # єдиний, кому дозволено керувати
DEFAULT_SUBQUEUE = os.environ.get("SUBQUEUE", "6-2")
WARN_BEFORE_OFF = int(os.environ.get("WARN_BEFORE_OFF_MIN", "10"))
WARN_BEFORE_ON = int(os.environ.get("WARN_BEFORE_ON_MIN", "0"))
PLUG_IP = os.environ.get("PLUG_IP", "")  # розумна розетка; порожньо - працюємо лише за графіком
ROUTER_IP = os.environ.get("ROUTER_IP") or PLUG_IP.rpartition(".")[0] + ".1"
PLUG_POLL_SEC = 15
PLUG_SEARCH_SEC = 60  # як часто шукати розетку за новою адресою, поки світла немає
CAPTION_RE = re.compile(r"графік\w*\s+відключен", re.I)
STATE = Path(os.environ.get("STATE_FILE", "state.json"))

MONTHS = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5, "червня": 6,
    "липня": 7, "серпня": 8, "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
}

# state: {"subscribers": [chat_id, ...], "subqueue": "6-2", "channel": "@name", "schedules": {"2026-12-16": [[510, 660], ...]}, "sent": [keys]}
state = {"subscribers": [], "subqueue": DEFAULT_SUBQUEUE, "channel": DEFAULT_CHANNEL, "schedules": {}, "sent": [],
         "power": None, "power_since": None, "home_mac": None,
         "plug_env": None, "plug_ip": None, "plug_mac": None, "pending": []}
tracker = PowerTracker()


def queue_sub():
    q, s = state["subqueue"].split("-")
    return int(q), int(s)


def reset_schedules():
    state["schedules"] = {}
    state["sent"] = []
    save_state()


def load_state():
    if STATE.exists():
        state.update(json.loads(STATE.read_text(encoding="utf-8")))


def save_state():
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def caption_date(text, msg_date):
    """Дата графіка з підпису: 'на 16 грудня', 'на завтра', 'на сьогодні'. Рік - з дати повідомлення."""
    low = text.lower()
    base = msg_date.astimezone().date()  # локальна дата публікації
    if re.search(r"на\s+завтра", low):
        return base + timedelta(days=1)
    if re.search(r"на\s+сьогодні", low):
        return base
    m = re.search(r"на\s+(\d{1,2})\s+([а-яіїєґ]+)", low)
    if not m or m.group(2) not in MONTHS:
        return None
    d = date(base.year, MONTHS[m.group(2)], int(m.group(1)))
    if (base - d).days > 180:  # грудень -> січень
        d = d.replace(year=d.year + 1)
    return d


WEEKDAYS_ACC = ["понеділок", "вівторок", "середу", "четвер", "п'ятницю", "суботу", "неділю"]


def day_label(day):
    """'на сьогодні 19.12', 'на завтра 20.12', 'на післязавтра 21.12', 'на п'ятницю 25.12', 'на наступний тиждень 29.12'."""
    today = date.today()
    diff = (day - today).days
    if diff == 0:
        when = "на сьогодні"
    elif diff == 1:
        when = "на завтра"
    elif diff == 2:
        when = "на післязавтра"
    elif diff < 0:
        when = "за"
    elif day >= today - timedelta(days=today.weekday()) + timedelta(days=7):
        when = "на наступний тиждень"
    else:
        when = f"на {WEEKDAYS_ACC[day.weekday()]}"
    return f"{when} {day:%d.%m}"


def merged_outages():
    """Усі відключення як [(start_dt, end_dt)], з'єднані через північ."""
    out = []
    for day, ivs in sorted(state["schedules"].items()):
        midnight = datetime.fromisoformat(day)
        for a, b in ivs:
            s, e = midnight + timedelta(minutes=a), midnight + timedelta(minutes=b)
            if out and out[-1][1] == s:
                out[-1] = (out[-1][0], e)
            else:
                out.append((s, e))
    return out


def schedules_text():
    parts = []
    today = date.today().isoformat()
    for key, ivs in sorted(state["schedules"].items()):
        if key < today:
            continue
        lines = "\n".join(f"• {fmt(a)} – {fmt(b) if b < 1440 else '24:00'}" for a, b in ivs) or "відключень немає"
        parts.append(f"📅 Графік {day_label(date.fromisoformat(key))} (черга {state['subqueue']}):\n{lines}")
    return "\n\n".join(parts) or "Графіків поки немає."


async def handle_post(msg, announce="new"):
    """announce: "new" - слати завжди, "edit" - лише якщо змінився, None - не слати."""
    text = msg.message or ""
    if not msg.photo or not CAPTION_RE.search(text):
        return
    day = caption_date(text, msg.date)
    data = await msg.download_media(bytes)
    if not day:  # у підписі дати немає - шукаємо в заголовку картинки
        try:
            day = await asyncio.to_thread(image_date, data)
        except Exception:
            log.exception("OCR дати не вдався (msg %s)", msg.id)
    if not day:
        log.warning("не розібрав дату в підписі: %r", text)
        if announce:
            await notify(f"⚠️ Бачу пост із графіком, але не зміг визначити дату: {text[:80]!r}")
        return
    try:
        ivs = parse_outages(data, *queue_sub())
    except Exception:
        log.exception("не вдалось розібрати картинку (msg %s)", msg.id)
        await notify(f"⚠️ Не зміг розібрати графік на {day:%d.%m}, перевір вручну.")
        return
    key = day.isoformat()
    changed = state["schedules"].get(key) != [list(i) for i in ivs]
    state["schedules"][key] = [list(i) for i in ivs]
    # старі дні не потрібні
    cutoff = (date.today() - timedelta(days=2)).isoformat()
    state["schedules"] = {k: v for k, v in state["schedules"].items() if k >= cutoff}
    save_state()
    log.info("графік на %s: %s", key, [(fmt(a), fmt(b)) for a, b in ivs])
    if announce == "new" or (announce == "edit" and changed):
        lines = "\n".join(f"• {fmt(a)} – {fmt(b) if b < 1440 else '24:00'}" for a, b in ivs) or "відключень немає"
        await notify(f"📅 Графік {day_label(day)} (черга {state['subqueue']}):\n{lines}")


bot = TelegramClient("bot_session", API_ID, API_HASH)
user = TelegramClient("user_session", API_ID, API_HASH)


def _http_send(chat_id, text):
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    resp = urllib.request.urlopen(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", data, timeout=20).read()
    return json.loads(resp)["result"]["message_id"]


async def send_to(chat_id, text):
    """Надсилає одному чату через Bot API (HTTP); при збої - через Telethon. True при успіху."""
    try:
        mid = await asyncio.to_thread(_http_send, chat_id, text)
        log.info("надіслано в %s (http, msg_id=%s)", chat_id, mid)
        return True
    except Exception:
        log.exception("HTTP-відправка(%s) не вдалась, пробую через Telethon", chat_id)
    try:
        msg = await asyncio.wait_for(bot.send_message(chat_id, text), 20)
        log.info("надіслано в %s (telethon, msg_id=%s)", chat_id, msg.id)
        return True
    except Exception:
        log.exception("send_message(%s) теж не вдалось", chat_id)
        return False


async def notify(text):
    """Надсилає всім підписникам; True, якщо дійшло хоча б комусь."""
    if not state["subscribers"]:
        log.warning("немає підписників (напиши боту /start): %s", text)
        return False
    results = [await send_to(c, text) for c in list(state["subscribers"])]
    return any(results)


LATE_TOLERANCE = timedelta(minutes=30)


async def scheduler():
    while True:
        try:
            await check_events()
        except Exception:
            log.exception("збій у планувальнику")
        try:
            await flush_pending()
        except Exception:
            log.exception("збій надсилання подій розетки")
        await asyncio.sleep(15)


def outage_at(t, early=timedelta(0)):
    """Відключення за графіком, на яке припадає момент t (early - допуск на ранній початок)."""
    return next(((s, e) for s, e in merged_outages() if s - early <= t < e), None)


def duration_text(delta):
    h, m = divmod(max(1, round(delta.total_seconds() / 60)), 60)
    return " ".join(filter(None, [h and f"{h} год", m and f"{m} хв"]))


def power_text(kind, when, exact, off_since):
    if kind == "off":
        planned = outage_at(when, early=timedelta(minutes=30))
        if planned:
            note = f"За графіком - до {planned[1]:%H:%M}."
        elif when.date().isoformat() in state["schedules"]:
            note = "Це поза графіком."
        else:
            note = "Графіка на цей день немає."
        return f"🔌 Світло зникло о {when:%H:%M}. {note}"
    if not exact:  # бот не бачив самого моменту
        return f"✅ Світло вже є (станом на {when:%H:%M})."
    text = f"✅ Світло з'явилося о {when:%H:%M} (не було {duration_text(when - off_since)})."
    planned = outage_at(when)
    if planned and planned[1] - when > timedelta(minutes=5):
        text += f" За графіком відключення - до {planned[1]:%H:%M}."
    return text


async def plug_monitor():
    """Опитує розетку. Повідомлення кладе в чергу, щоб вони не губились, якщо інтернету тимчасово немає."""
    if state["power"] is not None:
        tracker.power, tracker.since = state["power"], datetime.fromisoformat(state["power_since"])
    if state["plug_env"] != PLUG_IP:  # PLUG_IP у .env - початкова адреса; далі бот оновлює її сам
        state.update(plug_env=PLUG_IP, plug_ip=PLUG_IP, plug_mac=None)
        save_state()
    prev = "?"
    searched = None
    while True:
        try:
            raw = await asyncio.to_thread(probe, state["plug_ip"], ROUTER_IP, state["home_mac"], state["plug_mac"])
            if raw is False and state["plug_mac"] and (tracker.about_to_go_off() or (
                    not tracker.power
                    and (not searched or datetime.now() - searched >= timedelta(seconds=PLUG_SEARCH_SEC)))):
                # можливо, світло є, а роутер просто видав розетці іншу адресу
                new_ip = await find_by_mac(state["plug_mac"])
                searched = datetime.now()
                if new_ip:
                    log.info("розетка змінила адресу: %s -> %s", state["plug_ip"], new_ip)
                    state["plug_ip"] = new_ip
                    save_state()
                    raw = True
            if raw != prev:
                log.info("розетка %s: %s", state["plug_ip"], {True: "на зв'язку", False: "не відповідає"}.get(raw, "невідомо"))
                if raw:  # запам'ятовуємо домашній роутер
                    state["home_mac"] = await asyncio.to_thread(mac_of, ROUTER_IP) or state["home_mac"]
                    if not state["plug_mac"] and await asyncio.to_thread(tcp_open, state["plug_ip"]):
                        state["plug_mac"] = await asyncio.to_thread(mac_of, state["plug_ip"])
                    save_state()
                prev = raw
            before = tracker.power
            event = tracker.update(raw, datetime.now())
            if event:
                state["pending"] = (state["pending"] + [power_text(*event)])[-20:]
            if tracker.power != before:
                state["power"], state["power_since"] = tracker.power, tracker.since.isoformat()
                save_state()
        except Exception:
            log.exception("збій опитування розетки")
        await asyncio.sleep(PLUG_POLL_SEC)


async def flush_pending():
    while state["pending"]:
        text = state["pending"][0]
        if not await notify(text):
            return
        log.info("подія розетки надіслана: %s", text)
        state["pending"].remove(text)
        save_state()


async def check_events():
    now = datetime.now()
    for start, end in merged_outages():
        events_ = [
            ("off", f"off:{start:%Y%m%d%H%M}", start - timedelta(minutes=WARN_BEFORE_OFF), start,
             f"⚠️ Через {WARN_BEFORE_OFF} хв відключення світла о {start:%H:%M} (до {end:%H:%M})."),
            ("on", f"on:{end:%Y%m%d%H%M}", end - timedelta(minutes=WARN_BEFORE_ON), end,
             f"💡 Світло має з'явитися о {end:%H:%M}." if WARN_BEFORE_ON == 0
             else f"💡 Через {WARN_BEFORE_ON} хв світло має з'явитися (о {end:%H:%M})."),
        ]
        for kind, key, when, deadline, text in events_:
            if key in state["sent"] or now < when:
                continue
            late = now - when
            # попередження про відключення вже безглузде, якщо воно почалось; про включення - ще корисне
            if late > LATE_TOLERANCE or (kind == "off" and now >= deadline):
                log.info("%s: пропущено як застаріле (запізнення %s)", key, late)
                state["sent"].append(key)
            elif kind == "on" and tracker.current(now) is True:
                # світло є: або не вимикали, або про фактичне включення вже повідомлено
                log.info("%s: пропущено, світло фактично є", key)
                state["sent"].append(key)
            else:
                if late > timedelta(minutes=2):
                    text += f" (із запізненням {int(late.total_seconds() // 60)} хв)"
                if not await notify(text):
                    log.warning("%s: не надіслано, повторю", key)
                    continue
                log.info("%s: надіслано", key)
                state["sent"].append(key)
            state["sent"] = state["sent"][-200:]
            save_state()


def normalize_channel(arg):
    arg = arg.strip().removeprefix("https://").removeprefix("http://").removeprefix("t.me/")
    arg = arg.split("/")[0].lstrip("@")
    return int(arg) if arg.lstrip("-").isdigit() else "@" + arg


watch = {"handlers": []}


async def catch_up():
    """Розбираємо графіки, опубліковані поки бот не працював (або після зміни налаштувань)."""
    async for m in user.iter_messages(watch["entity"], limit=40):
        await handle_post(m, None)


async def watch_channel(spec):
    entity = await user.get_entity(spec)
    for cb, ev in watch["handlers"]:
        user.remove_event_handler(cb, ev)

    async def on_new(ev):
        await handle_post(ev.message, "new")

    async def on_edit(ev):
        await handle_post(ev.message, "edit")

    watch["entity"] = entity
    watch["handlers"] = [(on_new, events.NewMessage(chats=entity)), (on_edit, events.MessageEdited(chats=entity))]
    for cb, ev in watch["handlers"]:
        user.add_event_handler(cb, ev)
    return entity


def allowed(ev):
    """Підписник: отримує сповіщення і може дивитись /status."""
    return ev.is_private and ev.chat_id in state["subscribers"]


def is_owner(ev):
    """Власник: керує налаштуваннями (чергою, каналом) і списком підписників."""
    return ev.is_private and ev.chat_id == (OWNER_ID or (state["subscribers"] or [None])[0])


HELP = (
    "Команди:\n"
    "/status - найближче відключення і графіки\n"
    "/settings - поточні налаштування\n"
    "Лише власник:\n"
    "/queue 6-2 - задати чергу (1-1 ... 6-2)\n"
    "/channel @username - канал, з якого читати графіки\n"
    "/users - підписники; /allow <id>, /remove <id>"
)


async def main():
    handlers = [logging.FileHandler(Path(__file__).with_name("bot.log"), encoding="utf-8")]
    if sys.stderr:  # у pythonw консолі немає
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    load_state()
    if OWNER_ID and OWNER_ID not in state["subscribers"]:
        state["subscribers"].insert(0, OWNER_ID)
    save_state()
    await bot.start(bot_token=BOT_TOKEN)
    await user.start()  # перший запуск спитає телефон і код

    try:
        await bot(functions.bots.SetBotCommandsRequest(
            scope=types.BotCommandScopeDefault(), lang_code="",
            commands=[types.BotCommand(c, d) for c, d in [
                ("queue", "Задати чергу, напр. /queue 6-2"),
                ("channel", "Задати канал, напр. /channel @name"),
                ("status", "Найближче відключення і графіки"),
                ("settings", "Поточні налаштування"),
            ]]))
    except Exception:
        log.exception("не вдалось оновити меню команд")

    @bot.on(events.NewMessage(pattern=r"/start(\s|$)"))
    async def _start(ev):
        if not ev.is_private:
            return
        if not state["subscribers"] and not OWNER_ID:  # перший /start стає власником
            state["subscribers"].append(ev.chat_id)
            save_state()
        if not allowed(ev):
            who = ev.sender
            name = " ".join(filter(None, [getattr(who, "first_name", None), getattr(who, "last_name", None)]))
            if getattr(who, "username", None):
                name += f" @{who.username}"
            for o in ([OWNER_ID] if OWNER_ID else state["subscribers"][:1]):
                await send_to(o, f"🔔 Запит на підписку від {name.strip() or 'невідомого'} (id {ev.chat_id}).\n"
                                 f"Дозволити: /allow {ev.chat_id}")
            return await ev.reply("Запит надіслано власнику бота. Зачекайте на підтвердження.")
        await ev.reply(f"Ок, буду писати про відключення для черги {state['subqueue']}.\n\n" + HELP
                       + "\n\n" + schedules_text())

    @bot.on(events.NewMessage(pattern=r"/(allow|remove)(\s|$)"))
    async def _allow(ev):
        if not is_owner(ev):
            return
        cmd, _, arg = ev.raw_text.partition(" ")
        if not arg.strip().lstrip("-").isdigit():
            return await ev.reply(f"Вкажіть id, напр. {cmd} 123456789")
        uid = int(arg.strip())
        if cmd.startswith("/allow"):
            if uid not in state["subscribers"]:
                state["subscribers"].append(uid)
            save_state()
            await ev.reply(f"Додано {uid}.")
            await send_to(uid, "✅ Вас підключено до сповіщень про світло.\n\n" + HELP)
        else:
            if uid == ev.chat_id:
                return await ev.reply("Себе видалити не можна.")
            state["subscribers"] = [c for c in state["subscribers"] if c != uid]
            save_state()
            await ev.reply(f"Видалено {uid}.")

    @bot.on(events.NewMessage(pattern=r"/users(\s|$)"))
    async def _users(ev):
        if is_owner(ev):
            await ev.reply("Підписники:\n" + "\n".join(f"• {c}" for c in state["subscribers"]))

    @bot.on(events.NewMessage(pattern=r"/help(\s|$)"))
    async def _help(ev):
        if allowed(ev):
            await ev.reply(HELP)

    @bot.on(events.NewMessage(pattern=r"/settings(\s|$)"))
    async def _settings(ev):
        if allowed(ev):
            await ev.reply(f"Черга: {state['subqueue']}\nКанал: {state['channel']}")

    @bot.on(events.NewMessage(pattern=r"/status(\s|$)"))
    async def _status(ev):
        if not allowed(ev):
            return
        now = datetime.now()
        nxt = [(s, e) for s, e in merged_outages() if e > now]
        power = tracker.current(now)
        head = ""
        if power is not None:
            head = f"{'✅ Світло є' if power else '🔌 Світла немає'} (з {tracker.since:%d.%m %H:%M}, за розеткою)\n\n"
        elif PLUG_IP:
            head = "❔ Фактичний стан невідомий: немає зв'язку з розеткою\n\n"
        if not nxt:
            return await ev.reply(head + "Немає відомих майбутніх відключень.\n\n" + schedules_text())
        s, e = nxt[0]
        now_label = "Зараз немає світла" if power is None else "Зараз за графіком відключення"
        await ev.reply(head + (now_label if s <= now else "Найближче відключення")
                       + f": {s:%d.%m %H:%M} – {e:%H:%M}\n\n" + schedules_text())

    @bot.on(events.NewMessage(pattern=r"/queue(\s|$)"))
    async def _queue(ev):
        if not is_owner(ev):
            return
        arg = ev.raw_text.partition(" ")[2].strip().replace(".", "-")
        if not re.fullmatch(r"[1-6]-[12]", arg):
            return await ev.reply("Вкажіть чергу й підчергу, напр. /queue 6-2 (черги 1-6, підчерги 1-2).")
        state["subqueue"] = arg
        reset_schedules()
        await ev.reply(f"Черга {arg}. Читаю графіки з каналу...")
        await catch_up()
        await ev.reply(schedules_text())

    @bot.on(events.NewMessage(pattern=r"/channel(\s|$)"))
    async def _channel(ev):
        if not is_owner(ev):
            return
        arg = ev.raw_text.partition(" ")[2].strip()
        if not arg:
            return await ev.reply("Вкажіть канал, напр. /channel @uzgorodtruexa або посилання t.me/...")
        spec = normalize_channel(arg)
        try:
            await watch_channel(spec)
        except Exception as e:
            log.exception("не вдалось відкрити канал %s", spec)
            return await ev.reply(f"Не вдалось відкрити канал {spec}: {e}"
                                  "\nПереконайтесь, що акаунт, під яким працює бот, підписаний на нього.")
        state["channel"] = str(spec)
        reset_schedules()
        await ev.reply(f"Канал {spec}. Читаю графіки...")
        await catch_up()
        await ev.reply(schedules_text())

    spec = state["channel"]
    await watch_channel(int(spec) if spec.lstrip("-").isdigit() else spec)
    await catch_up()
    await notify(f"🔄 Бот запущено (черга {state['subqueue']}).\n\n" + schedules_text())

    log.info("працюю, черга %s, канал %s", state["subqueue"], state["channel"])
    tasks = [scheduler(), user.run_until_disconnected()]
    if PLUG_IP:
        tasks.append(plug_monitor())
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
