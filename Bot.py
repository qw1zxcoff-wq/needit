import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor

# Токен берётся ТОЛЬКО из переменной BOT_TOKEN (Render -> Environment). В код его не вставляй.
TOKEN = os.environ.get("BOT_TOKEN", "")
API = "https://api.telegram.org/bot%s/" % TOKEN

# Бот личный. Владелец: ID ниже. Друзей добавляй переменной ALLOWED_IDS (через запятую).
OWNER_IDS = {6870042918} | {int(x) for x in os.environ.get("OWNER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_IDS", "").replace(" ", "").split(",") if x.isdigit()}

# ================= НАСТРОЙКИ =================
CC = "ua"                  # страна магазина Steam (цены в гривнах)
LANG = "russian"
CHECK_INTERVAL = 1800      # как часто проверять цены в слежке (сек)
FREE_INTERVAL = 1800       # как часто проверять новые раздачи (сек)
CACHE_TTL = 600            # кэш скидок и раздач (сек)
MAX_WATCH = 30             # максимум игр в слежке на человека
DEFAULT_MIN_DISCOUNT = 20  # если цену не задали, сообщать при скидке от N процентов
SALES_DEFAULT_N = 10
SALES_MAX_N = 20
SALES_DEFAULT_MIN = 50     # минимальная скидка для /sales
STATE_FILE = "state.json"  # на бесплатном Render стирается при перезапуске
PING_INTERVAL = 35
CONFLICT_COUNT = 4
CONFLICT_WINDOW = 600
CONFLICT_COOLDOWN = 1800
# =============================================

STEAM_UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36"
GP_URL = "https://www.gamerpower.com/api/giveaways?platform=steam&type=game"
GP_CREDIT = "Раздачи: GamerPower.com"

lock = threading.RLock()
STARTED = time.time()
errlog = deque(maxlen=30)
conflicts = deque(maxlen=100)
last_conflict_alert = [0.0]
ping_stats = {"ok": 0, "fail": 0, "last": ""}
cache = {}                 # ключ -> (время, данные)
busy_until = {"steam": 0.0, "gp": 0.0}
busy_backoff = {"steam": 60, "gp": 60}

state = {
    "watch": {},           # str(chat_id) -> [{"appid", "name", "target", "last"}]
    "sub_free": [],        # кому присылать новые раздачи
    "seen_free": [],       # уже виденные раздачи (id)
}

HELP = (
    "Steam-помощник: раздачи, скидки и слежка за ценами (в гривнах).\n\n"
    "/free - бесплатные раздачи Steam прямо сейчас\n"
    "/freesub on|off - присылать новые раздачи сразу\n"
    "/sales [N] [мин.скидка] - лучшие скидки (по умолчанию 10 игр, от 50%%)\n"
    "/price название - цена игры\n"
    "/watch название [цена] - следить: напишу, когда цена упадёт\n"
    "   без цены - сообщу при скидке от %d%%\n"
    "/watchlist - мои слежки, /unwatch номер - убрать\n"
    "/status, /errors, /myid\n\n"
    "Примеры: /watch Elden Ring 800   или   /sales 15 70"
) % DEFAULT_MIN_DISCOUNT


class Busy(Exception):
    """Источник просит подождать."""

    def __init__(self, seconds):
        super().__init__("подожди %d сек" % seconds)
        self.seconds = int(seconds)


def logerr(text):
    print(text, flush=True)
    errlog.append("%s %s" % (time.strftime("%H:%M:%S"), text[:200]))


# ---------- состояние ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        with lock:
            for k in state:
                if k in data:
                    state[k] = data[k]
    except Exception:
        pass


def save_state():
    try:
        with lock:
            raw = json.dumps(state, ensure_ascii=False)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(raw)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        logerr("save error: %s" % e)


def saver():
    while True:
        time.sleep(120)
        save_state()


# ---------- Telegram ----------

def api(method, **params):
    data = json.dumps(params).encode("utf-8")
    for attempt in range(3):
        req = urllib.request.Request(API + method, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8"))
            except Exception:
                body = {}
            if e.code == 429 and attempt < 2:
                wait = int((body.get("parameters") or {}).get("retry_after", 3))
                logerr("Telegram 429: жду %d сек" % wait)
                if wait > 30:
                    raise RuntimeError("Telegram просит подождать %d сек" % wait)
                time.sleep(wait + 1)
                continue
            raise RuntimeError("HTTP Error %d: %s" % (e.code, body.get("description") or e.reason))
    raise RuntimeError("Telegram не отвечает")


def btn(text, data, style="", emoji=""):
    b = {"text": (emoji + " " + text) if emoji else text, "callback_data": data}
    if style:
        b["style"] = style
    return b


def main_kb():
    return {"inline_keyboard": [[
        btn("Бесплатно", "free", "success", "🆓"),
        btn("Скидки", "sales", "primary", "🔥"),
        btn("Слежка", "list", "", "👁"),
    ]]}


def send(chat_id, text, kb=None):
    params = {"chat_id": chat_id, "text": text[:3900], "disable_web_page_preview": True}
    if kb:
        params["reply_markup"] = kb
    for plain in (False, True):
        try:
            if plain and kb:  # запасной вариант: без цветов кнопок
                for row in kb.get("inline_keyboard", []):
                    for b in row:
                        b.pop("style", None)
            r = api("sendMessage", **params)
            return r["result"]["message_id"]
        except Exception as e:
            logerr("send error: %s" % e)
            if not kb:
                break
    return None


def answer(cb_id, text=None):
    try:
        if text:
            api("answerCallbackQuery", callback_query_id=cb_id, text=text)
        else:
            api("answerCallbackQuery", callback_query_id=cb_id)
    except Exception:
        pass


def is_owner(chat_id):
    return chat_id in OWNER_IDS


def allowed(chat_id):
    return is_owner(chat_id) or chat_id in ALLOWED


# ---------- запросы к Steam и GamerPower ----------

def fetch_json(url, source):
    """Ходит по адресу, учитывает паузы после лимитов. Бросает Busy, если источник просит подождать."""
    with lock:
        left = busy_until[source] - time.time()
    if left > 0:
        raise Busy(left)
    req = urllib.request.Request(url, headers={"User-Agent": STEAM_UA, "Accept-Language": "ru,en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        if e.code in (429, 403, 503):
            with lock:
                wait = busy_backoff[source]
                busy_until[source] = time.time() + wait
                busy_backoff[source] = min(wait * 2, 900)
            logerr("%s: HTTP %d, пауза %d сек" % (source, e.code, wait))
            raise Busy(wait)
        raise RuntimeError("%s ответил HTTP %d" % (source, e.code))
    with lock:
        busy_backoff[source] = 60
    try:
        return json.loads(body)
    except ValueError:
        raise RuntimeError("%s вернул не JSON" % source)


def cached(key, loader):
    with lock:
        hit = cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
    data = loader()
    with lock:
        cache[key] = (time.time(), data)
    return data


def money(cents, cur="UAH"):
    sym = "₴" if cur == "UAH" else " " + cur
    if cents % 100 == 0:
        return "%d%s" % (cents // 100, sym)
    return "%.2f%s" % (cents / 100.0, sym)


def app_link(appid):
    return "https://store.steampowered.com/app/%s" % appid


def search_games(term):
    url = "https://store.steampowered.com/api/storesearch/?term=%s&cc=%s&l=%s" % (
        urllib.parse.quote(term), CC, LANG)
    data = fetch_json(url, "steam")
    return [it for it in (data.get("items") or []) if it.get("type") in ("app", None) and it.get("id")]


def get_prices(appids):
    """appid -> price_overview (или None, если цены нет: бесплатная, не вышла, недоступна)."""
    out = {}
    ids = [str(a) for a in appids]
    for i in range(0, len(ids), 20):
        chunk = ids[i:i + 20]
        url = "https://store.steampowered.com/api/appdetails?appids=%s&cc=%s&filters=price_overview" % (
            ",".join(chunk), CC)
        data = fetch_json(url, "steam")
        for aid in chunk:
            entry = (data or {}).get(aid) or {}
            d = entry.get("data")
            out[aid] = d.get("price_overview") if isinstance(d, dict) else None
    return out


def get_specials():
    def load():
        url = "https://store.steampowered.com/api/featuredcategories?cc=%s&l=%s" % (CC, LANG)
        data = fetch_json(url, "steam")
        return (data.get("specials") or {}).get("items") or []
    return cached("specials", load)


def get_giveaways():
    def load():
        data = fetch_json(GP_URL, "gp")
        return data if isinstance(data, list) else []
    return cached("giveaways", load)


# ---------- форматирование ----------

def fmt_price_line(item):
    """Для результатов storesearch."""
    p = item.get("price")
    if not p:
        return "цены нет (бесплатно или не вышла)"
    cur = p.get("currency", "UAH")
    final, initial = p.get("final", 0), p.get("initial", 0)
    if initial and final < initial:
        pct = int(round((1 - final / float(initial)) * 100))
        return "-%d%%  %s (было %s)" % (pct, money(final, cur), money(initial, cur))
    return money(final, cur)


def fmt_giveaway(g):
    lines = ["🆓 %s" % g.get("title", "?")]
    worth = g.get("worth")
    if worth and worth != "N/A":
        lines.append("Стоимость: %s" % worth)
    end = g.get("end_date")
    lines.append("До: %s" % (end if end and end != "N/A" else "не указано"))
    lines.append(g.get("open_giveaway_url") or g.get("gamerpower_url") or "")
    return "\n".join(l for l in lines if l)


# ---------- слежка ----------

def my_watch(chat_id):
    with lock:
        return list(state["watch"].get(str(chat_id), []))


def watch_hit(entry, price):
    """Выполнено ли условие слежки по текущей цене (price_overview)."""
    if not price:
        return False
    final = price.get("final", 0)
    pct = price.get("discount_percent", 0)
    if entry.get("target") is not None:
        return final <= entry["target"] * 100
    return pct >= DEFAULT_MIN_DISCOUNT


def add_watch(chat_id, appid, name, target):
    appid = str(appid)
    with lock:
        lst = state["watch"].setdefault(str(chat_id), [])
        for e in lst:
            if e["appid"] == appid:
                e["target"] = target
                e["name"] = name
                break
        else:
            if len(lst) >= MAX_WATCH:
                return None
            lst.append({"appid": appid, "name": name, "target": target, "last": None})
        entry = [e for e in lst if e["appid"] == appid][0]
    save_state()
    return entry


def remove_watch(chat_id, index):
    with lock:
        lst = state["watch"].get(str(chat_id), [])
        if not (1 <= index <= len(lst)):
            return None
        e = lst.pop(index - 1)
    save_state()
    return e


def describe_watch(e):
    if e.get("target") is not None:
        return "до %d₴" % e["target"]
    return "скидка от %d%%" % DEFAULT_MIN_DISCOUNT


def start_watch(chat_id, appid, name, target):
    entry = add_watch(chat_id, appid, name, target)
    if entry is None:
        send(chat_id, "Максимум %d игр в слежке. Убери лишние: /unwatch номер" % MAX_WATCH)
        return
    note = ""
    try:
        price = get_prices([appid]).get(str(appid))
    except Busy as e:
        price = None
        note = "\n(Steam просит подождать %d сек, цену проверю позже)" % e.seconds
    except Exception as e:
        price = None
        logerr("watch price error: %s" % e)
    if price:
        cur = price.get("currency", "UAH")
        note = "\nСейчас: %s" % money(price.get("final", 0), cur)
        if price.get("discount_percent"):
            note += " (-%d%%)" % price["discount_percent"]
        if watch_hit(entry, price):
            note += "\nУсловие уже выполнено. Напишу, если станет ещё дешевле."
            with lock:
                entry["last"] = price.get("final", 0)
            save_state()
    elif not note:
        note = "\nЦены сейчас нет (бесплатная или ещё не вышла), буду проверять."
    send(chat_id, "👁 Слежу: %s (%s)%s\n%s" % (name, describe_watch(entry), note, app_link(appid)))


def check_watches():
    with lock:
        appids = sorted({e["appid"] for lst in state["watch"].values() for e in lst})
    if not appids:
        return
    prices = get_prices(appids)
    notes = []
    with lock:
        for chat, lst in state["watch"].items():
            for e in lst:
                price = prices.get(e["appid"])
                if not price:
                    continue
                final = price.get("final", 0)
                if watch_hit(e, price):
                    if e.get("last") is None or final < e["last"]:
                        e["last"] = final
                        notes.append((int(chat), e["name"], e["appid"], price))
                else:
                    e["last"] = None
    for chat, name, appid, price in notes:
        cur = price.get("currency", "UAH")
        txt = "🔔 %s\nСейчас %s" % (name, money(price.get("final", 0), cur))
        if price.get("discount_percent"):
            txt += " (-%d%%, было %s)" % (price["discount_percent"], money(price.get("initial", 0), cur))
        send(chat, txt + "\n" + app_link(appid))
    if notes:
        save_state()


def watch_worker():
    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            check_watches()
        except Busy as e:
            logerr("слежка: Steam просит подождать %d сек" % e.seconds)
        except Exception as e:
            logerr("слежка error: %s" % e)


# ---------- раздачи ----------

def check_new_giveaways(first_run=False):
    items = get_giveaways()
    with lock:
        seen = set(state["seen_free"])
        subs = list(state["sub_free"])
    new = [g for g in items if g.get("id") not in seen and g.get("status", "Active") == "Active"]
    with lock:
        state["seen_free"] = ([g.get("id") for g in items if g.get("id") is not None] + list(seen))[:300]
    save_state()
    if first_run and not seen:
        return  # при первом запуске запоминаем текущие, чтобы не слать всё подряд
    for g in new:
        for chat in subs:
            send(chat, fmt_giveaway(g) + "\n\n" + GP_CREDIT)


def free_worker():
    first = True
    while True:
        try:
            check_new_giveaways(first_run=first)
        except Busy as e:
            logerr("раздачи: подожди %d сек" % e.seconds)
        except Exception as e:
            logerr("раздачи error: %s" % e)
        first = False
        time.sleep(FREE_INTERVAL)


# ---------- команды ----------

def uptime():
    sec = int(time.time() - STARTED)
    return "%dч %dм %dс" % (sec // 3600, (sec % 3600) // 60, sec % 60)


def with_errors(chat_id, fn):
    try:
        fn()
    except Busy as e:
        send(chat_id, "⏳ Источник просит подождать %d сек, попробуй чуть позже." % e.seconds)
    except Exception as e:
        logerr("command error: %s" % e)
        send(chat_id, "⚠️ Не получилось: %s" % str(e)[:150])


def cmd_free(chat_id):
    items = get_giveaways()
    if not items:
        send(chat_id, "Сейчас раздач игр в Steam нет.\n\n" + GP_CREDIT, main_kb())
        return
    with lock:
        subscribed = chat_id in state["sub_free"]
    kb = {"inline_keyboard": [[btn("Новые раздачи: %s" % ("вкл" if subscribed else "выкл"), "sub", "success" if subscribed else "", "🔔")]]}
    text = "\n\n".join(fmt_giveaway(g) for g in items[:8])
    send(chat_id, "Бесплатные игры Steam (%d):\n\n%s\n\n%s" % (len(items), text, GP_CREDIT), kb)


def set_sub(chat_id, on):
    with lock:
        subs = state["sub_free"]
        if on and chat_id not in subs:
            subs.append(chat_id)
        if not on and chat_id in subs:
            subs.remove(chat_id)
    save_state()


def cmd_sales(chat_id, n=SALES_DEFAULT_N, min_pct=SALES_DEFAULT_MIN):
    items = [it for it in get_specials()
             if it.get("discounted") and it.get("discount_percent", 0) >= min_pct and it.get("name")]
    items.sort(key=lambda it: (-it.get("discount_percent", 0), it.get("final_price", 0)))
    if not items:
        send(chat_id, "Скидок от %d%% в подборке Steam сейчас нет. Попробуй меньший порог: /sales 10 30" % min_pct, main_kb())
        return
    lines = []
    for it in items[:n]:
        cur = it.get("currency", "UAH")
        lines.append("🔥 -%d%% %s\n%s (было %s)\n%s" % (
            it["discount_percent"], it["name"], money(it.get("final_price", 0), cur),
            money(it.get("original_price", 0), cur), app_link(it["id"])))
    send(chat_id, "Скидки Steam (%d из %d, от %d%%):\n\n%s" % (
        len(lines), len(items), min_pct, "\n\n".join(lines)), main_kb())


def cmd_price(chat_id, term):
    items = search_games(term)
    if not items:
        send(chat_id, "Ничего не нашёл по запросу «%s»." % term)
        return
    lines = ["%d. %s\n   %s\n   %s" % (i, it["name"], fmt_price_line(it), app_link(it["id"]))
             for i, it in enumerate(items[:5], 1)]
    kb = {"inline_keyboard": [[btn(it["name"][:28], "w:%s" % it["id"], "", "👁")] for it in items[:5]]}
    send(chat_id, "Результаты:\n\n%s\n\nНажми на игру, чтобы следить (цену можно задать командой /watch)." % "\n\n".join(lines), kb)


def cmd_watch(chat_id, args):
    if not args:
        send(chat_id, "Напиши так: /watch Elden Ring 800 (цена в гривнах необязательна)")
        return
    target = None
    if len(args) > 1 and args[-1].isdigit():
        target = int(args[-1])
        args = args[:-1]
    term = " ".join(args)
    items = search_games(term)
    if not items:
        send(chat_id, "Ничего не нашёл по запросу «%s»." % term)
        return
    if len(items) == 1 or items[0].get("name", "").lower() == term.lower():
        start_watch(chat_id, items[0]["id"], items[0]["name"], target)
        return
    suffix = ":%d" % target if target is not None else ""
    kb = {"inline_keyboard": [[btn(it["name"][:28], "w:%s%s" % (it["id"], suffix), "", "👁")] for it in items[:5]]}
    send(chat_id, "Какую игру имеешь в виду?", kb)


def cmd_watchlist(chat_id):
    lst = my_watch(chat_id)
    if not lst:
        send(chat_id, "Слежек нет. Добавь: /watch название [цена]", main_kb())
        return
    lines = ["%d. %s (%s)\n   %s" % (i, e["name"], describe_watch(e), app_link(e["appid"])) for i, e in enumerate(lst, 1)]
    send(chat_id, "Слежу за:\n\n%s\n\nУбрать: /unwatch номер" % "\n\n".join(lines), main_kb())


def cmd_status(chat_id):
    with lock:
        w = sum(len(v) for v in state["watch"].values())
        subs = len(state["sub_free"])
    send(chat_id, "Статус:\nАптайм: %s\nСлежек всего: %d\nПодписок на раздачи: %d\n"
                  "Самопинг: ок %d, ошибок %d, последний %s\nОшибок в журнале: %d" % (
                      uptime(), w, subs, ping_stats["ok"], ping_stats["fail"],
                      ping_stats["last"] or "-", len(errlog)), main_kb())


# ---------- обработка ----------

def handle(msg):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    parts = text.split()
    cmd = parts[0].split("@")[0][1:].lower()
    args = parts[1:]
    if cmd == "myid":
        send(chat_id, "Твой ID: %d" % chat_id)
        return
    if not allowed(chat_id):
        return  # личный бот: чужим не отвечаем

    if cmd in ("start", "help"):
        send(chat_id, HELP, main_kb())
    elif cmd == "free":
        with_errors(chat_id, lambda: cmd_free(chat_id))
    elif cmd == "freesub":
        if args and args[0].lower() in ("on", "off"):
            set_sub(chat_id, args[0].lower() == "on")
            send(chat_id, "Новые раздачи: %s." % ("буду присылать" if args[0].lower() == "on" else "выключено"))
        else:
            send(chat_id, "Напиши так: /freesub on или /freesub off")
    elif cmd == "sales":
        nums = [int(a) for a in args[:2] if a.isdigit()]
        n = max(1, min(nums[0], SALES_MAX_N)) if nums else SALES_DEFAULT_N
        pct = max(1, min(nums[1], 99)) if len(nums) > 1 else SALES_DEFAULT_MIN
        with_errors(chat_id, lambda: cmd_sales(chat_id, n, pct))
    elif cmd == "price":
        if not args:
            send(chat_id, "Напиши так: /price Elden Ring")
        else:
            with_errors(chat_id, lambda: cmd_price(chat_id, " ".join(args)))
    elif cmd == "watch":
        with_errors(chat_id, lambda: cmd_watch(chat_id, args))
    elif cmd == "watchlist":
        cmd_watchlist(chat_id)
    elif cmd == "unwatch":
        if args and args[0].isdigit():
            e = remove_watch(chat_id, int(args[0]))
            send(chat_id, "Убрал: %s" % e["name"] if e else "Нет такого номера. Список: /watchlist")
        else:
            send(chat_id, "Напиши так: /unwatch номер (см. /watchlist)")
    elif cmd == "status":
        cmd_status(chat_id)
    elif cmd == "errors":
        send(chat_id, "Последние ошибки:\n" + ("\n".join(errlog) if errlog else "ошибок нет"))


def handle_callback(cb):
    cb_id = cb["id"]
    msg = cb.get("message")
    data = cb.get("data", "")
    if not msg:
        answer(cb_id)
        return
    chat_id = msg["chat"]["id"]
    if not allowed(chat_id):
        answer(cb_id, "Личный бот")
        return
    if data == "free":
        answer(cb_id)
        with_errors(chat_id, lambda: cmd_free(chat_id))
    elif data == "sales":
        answer(cb_id)
        with_errors(chat_id, lambda: cmd_sales(chat_id))
    elif data == "list":
        answer(cb_id)
        cmd_watchlist(chat_id)
    elif data == "sub":
        with lock:
            now = chat_id not in state["sub_free"]
        set_sub(chat_id, now)
        answer(cb_id, "Новые раздачи: %s" % ("вкл" if now else "выкл"))
    elif data.startswith("w:"):
        bits = data[2:].split(":")
        if bits[0].isdigit():
            target = int(bits[1]) if len(bits) > 1 and bits[1].isdigit() else None
            answer(cb_id, "Добавляю в слежку")
            appid = bits[0]
            name = None
            for row in (msg.get("reply_markup") or {}).get("inline_keyboard", []):
                for b in row:
                    if b.get("callback_data") == data:
                        name = re.sub(r"^👁\s*", "", b.get("text", ""))
            with_errors(chat_id, lambda: start_watch(chat_id, appid, name or "Игра %s" % appid, target))
        else:
            answer(cb_id)
    else:
        answer(cb_id)


# ---------- параллельная обработка: чаты независимы, порядок внутри чата сохраняется ----------

executor = ThreadPoolExecutor(max_workers=6)
chat_queues = {}
queue_guard = threading.Lock()


def drain_chat(chat_id):
    while True:
        with queue_guard:
            q = chat_queues.get(chat_id)
            if not q:
                chat_queues.pop(chat_id, None)
                return
            fn, arg = q.popleft()
        try:
            fn(arg)
        except Exception as e:
            logerr("handle error: %s" % e)


def dispatch(chat_id, fn, arg):
    with queue_guard:
        q = chat_queues.get(chat_id)
        if q is not None:
            q.append((fn, arg))
            return
        chat_queues[chat_id] = deque([(fn, arg)])
    executor.submit(drain_chat, chat_id)


def dispatch_update(upd):
    if "message" in upd:
        dispatch(upd["message"]["chat"]["id"], handle, upd["message"])
    elif "callback_query" in upd:
        cb = upd["callback_query"]
        m = cb.get("message")
        dispatch(m["chat"]["id"] if m else 0, handle_callback, cb)


# ---------- хостинг ----------

def keepalive():
    port = os.environ.get("PORT")
    if not port:
        return
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(("ok, uptime " + uptime()).encode())

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("0.0.0.0", int(port)), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def pinger():
    url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("SELF_URL")
    if not url:
        return
    while True:
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                r.read()
                ping_stats["ok"] += 1
                ping_stats["last"] = time.strftime("%H:%M:%S")
                print("ping ok", r.status, ping_stats["last"], flush=True)
        except Exception as e:
            ping_stats["fail"] += 1
            logerr("ping error: %s" % e)
        time.sleep(PING_INTERVAL)


def note_conflict():
    now = time.time()
    conflicts.append(now)
    recent = [t for t in conflicts if now - t < CONFLICT_WINDOW]
    if len(recent) >= CONFLICT_COUNT and now - last_conflict_alert[0] > CONFLICT_COOLDOWN:
        last_conflict_alert[0] = now
        for owner in OWNER_IDS:
            send(owner, "⚠️ Похоже, твой токен используют ещё где-то (ошибка 409 повторяется %d раз).\n\n"
                        "Сделай /revoke в @BotFather и вставь новый токен в Render -> Environment (BOT_TOKEN)."
                        % len(recent))


def main():
    if not TOKEN:
        print("Нет токена: добавь BOT_TOKEN в Render -> Environment", flush=True)
        return
    load_state()
    keepalive()
    for fn in (pinger, saver, watch_worker, free_worker):
        threading.Thread(target=fn, daemon=True).start()
    print("Бот запущен", flush=True)
    for owner in OWNER_IDS:
        send(owner, "♻ Steam-бот запущен.", main_kb())
    offset = 0
    while True:
        try:
            r = api("getUpdates", offset=offset, timeout=30, allowed_updates=["message", "callback_query"])
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    dispatch_update(upd)
                except Exception as e:
                    logerr("dispatch error: %s" % e)
        except KeyboardInterrupt:
            break
        except Exception as e:
            logerr("poll error: %s" % e)
            if "409" in str(e):
                note_conflict()
            time.sleep(5)


if __name__ == "__main__":
    main()
