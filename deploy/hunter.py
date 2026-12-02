#!/usr/bin/env python3
"""
Охотник за билетами: уведомления в Telegram о появлении мест. Работает внутри
seats_windows.py (тот же опрос, те же события — отдельного опроса «для бота» нет),
только на стандартной библиотеке.

Подписки — файл subs.json в каталоге состояния (/var/lib/tabloda-seats/subs.json, путь
задаёт HUNT_CONFIG), правится ботом (/watch, /unwatch) или вручную через sudo,
перечитывается раз в минуту без перезапуска сервиса:

    {"subs": [
      {"chat": 123456789, "name": "Sean",
       "from": "Ташкент", "to": "Самарканд",
       "dates": ["2026-10-25", "2026-10-27..2026-10-29"],
       "time": "06:00-12:00",     # необязательно: отправление со станции «from»
       "min": 1,                  # необязательно: сколько мест минимум (по умолчанию 1)
       "cooldown": 120,           # необязательно: не повторять про тот же поезд раньше, сек (по умолчанию HUNT_COOL=120)
       "new": false}              # необязательно: сообщать об открытии продаж на любые даты
    ]}

События:
  seats   у поезда было 0 мест, стало >= min — на даты и время из подписки
  opened  пара+дата, которая отвечала «поездов нет», получила поезда с местами:
          продажа открылась (подписчикам на эту дату и тем, у кого new: true)
  new     у пары+даты, где поезда уже были, появился ещё один поезд (возможно,
          замена номера: 778Ф → 778Ж)

Опрос подписок — «hunt», раз в HUNT_EVERY секунд (по умолчанию 120: одиночные возвраты
живут 1–5 минут, при шаге 4 минуты половина пролетала бы мимо), только даты в пределах
срока подписки SUB_DAYS (по умолчанию 30 дней вперёд, продажа открыта до 59). Потолки: MAX_PER_CHAT пар «направление+дата» на
человека и MAX_TOTAL всего, лишнее не опрашивается (владельцу — одно ⚠).

    python3 seats_windows.py --who            # кто писал боту: id чатов для subs.json
    python3 seats_windows.py --hunt-status    # что сейчас по подпискам (--send — разослать)

Бот слушает сообщения (поток Listener внутри сервиса, getUpdates):
  кнопка «Купил — снять эту дату» под сообщением — пара+дата снимается у этого
          человека (mutes.json в каталоге состояния), опрос по ней прекращается,
          если больше никому не нужна; остальные подписки и подписчики не затронуты
  /class  класс мест, о появлении которых сообщать: любой (по умолчанию) / эконом / бизнес;
          выбор хранится по чату (classes.json в каталоге состояния). С выбранным классом бот
          пишет, когда именно в нём стало 0 → N, даже если в другом классе места уже были
  /start  отвечает человеку его id, владельцу (TG_CHAT) сообщает, кто пришёл
  /list   подписки человека и снятые даты
  /resume вернуть снятые даты
  /pay_test, /refund_test  только владелец: счёт на 1 звезду (Telegram Stars) и возврат —
          проверка механики оплаты, платежи пишутся в payments.json каталога состояния
  STAR_PRICE=N (alert.env) — платные подписки: N звёзд за дату, счёт на каждую выбранную дату;
          подписка включается после оплаты; если до даты отправления ни разу не пришло «Появились
          места» (0 → N), на следующий день звезда возвращается сама. /paysupport — вопросы по оплате,
          владельцу ещё /payments и /refund_pay N (ручной возврат)
Пока работает сервис, `--who` может получить 409: обновления разбирает сервис —
достаточно, чтобы человек нажал /start.
"""

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.environ.get("HUNT_CONFIG") or os.path.join(os.environ.get("STATE_DIRECTORY") or HERE, "subs.json")
TG_API = os.environ.get("TG_API", "https://api.telegram.org")
TG_HOST = urllib.parse.urlsplit(TG_API).hostname

# На сервере IPv6 до Telegram иногда не отвечает. urllib пробует адреса по очереди, и когда
# первым идёт IPv6, каждый вызов ждёт весь таймаут (15 с), потом уходит на IPv4: кнопки
# отвечают с задержкой, ответ на нажатие приходит «слишком старым». Для хоста Telegram ставим
# IPv4 первым; IPv6 остаётся запасным. Остальные хосты не трогаем.
_getaddrinfo = socket.getaddrinfo


def _ipv4_first(host, *args, **kw):
    res = _getaddrinfo(host, *args, **kw)
    if host == TG_HOST:
        res = sorted(res, key=lambda r: r[0] != socket.AF_INET)
    return res


socket.getaddrinfo = _ipv4_first
SITE = "https://eticket.uzrailpass.uz"
TZ = timezone(timedelta(hours=5))
HUNT_EVERY = int(os.environ.get("HUNT_EVERY", 120))   # сек между опросами одной пары+даты (HUNT_EVERY в alert.env)
COOL_DEFAULT = int(os.environ.get("HUNT_COOL", 120))   # сек: пауза между сообщениями про один поезд; мест ≥ 10 — без паузы
STALE = 900               # сек: если прошлый опрос пары+даты был раньше — «было 0» не доверяем
HORIZON = 59              # дней вперёд, где продажа открыта
SUB_DAYS = max(1, min(HORIZON, int(os.environ.get("SUB_DAYS", 30))))   # подписка и опрос — только на даты не дальше (SUB_DAYS в alert.env)
MAX_PER_CHAT = 8
MAX_TOTAL = 12
MAX_PER_ROUTE = int(os.environ.get("MAX_PER_ROUTE", 2))   # дат на одно направление (кроме владельца)
STAR_PRICE = int(os.environ.get("STAR_PRICE", 0))         # звёзд за одну дату подписки; 0 — подписки бесплатные (alert.env)
PAY_OWNER = os.environ.get("PAY_OWNER") == "1"            # владелец тоже платит (проверка механики); иначе он бесплатно
WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def seats_word(n):
    """1 место, 2–4 места, 5+ мест (11–14 — мест)."""
    n = abs(int(n))
    if n % 100 in range(11, 15):
        return f"{n} мест"
    return f"{n} " + ("место" if n % 10 == 1 else "места" if n % 10 in (2, 3, 4) else "мест")


# ---------------------------------------------------------------- Telegram

def tg(token, method, body, timeout=15):
    req = urllib.request.Request(f"{TG_API}/bot{token}/{method}", method="POST",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def tg_err(e):
    """Текст ошибки Telegram из HTTPError (description), без токена."""
    try:
        return f"HTTP {e.code} " + str(json.loads(e.read().decode("utf-8", "replace")).get("description", ""))[:150]
    except Exception:
        return type(e).__name__


def tg_send(token, chat, text, markup=None):
    """-> (ok, пояснение). Токена в пояснении нет. markup — inline-клавиатура."""
    body_ = {"chat_id": chat, "text": text, "disable_web_page_preview": True}
    if markup:
        body_["reply_markup"] = markup
    for attempt in (1, 2):
        try:
            tg(token, "sendMessage", body_)
            return True, ""
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code == 429 and attempt == 1:
                try:
                    wait = int(json.loads(body).get("parameters", {}).get("retry_after", 3))
                except Exception:
                    wait = 3
                time.sleep(min(wait, 10))
                continue
            return False, f"HTTP {e.code} {body[:120]}"
        except Exception as e:
            if attempt == 1:
                time.sleep(2)
                continue
            return False, type(e).__name__
    return False, ""


def who(token):
    """Кто писал боту (getUpdates): id чата для subs.json."""
    seen = {}
    for u in tg(token, "getUpdates", {"timeout": 0}).get("result", []):
        m = u.get("message") or {}
        c = m.get("chat") or {}
        if c.get("id") is not None:
            seen[c["id"]] = (c.get("first_name") or "", c.get("username") or "",
                             (m.get("text") or "")[:40])
    return seen


# ---------------------------------------------------------------- конфиг

def parse_dates(v):
    out = set()
    for item in ([v] if isinstance(v, str) else list(v)):
        a, _, b = str(item).partition("..")
        d0 = date.fromisoformat(a.strip())
        d1 = date.fromisoformat(b.strip()) if b else d0
        if d1 < d0 or (d1 - d0).days > 30:
            raise ValueError(f"диапазон {item}")
        out |= {(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)}
    return out


def parse_time(v):
    if not v:
        return None
    a, b = str(v).split("-")
    f = lambda s: int(s[:2]) * 60 + int(s[3:5])
    return f(a.strip()), f(b.strip())


def load_subs(path, codes):
    """-> (подписки, проблемы). Битая подписка пропускается, остальные работают."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    subs, problems = [], []
    for i, s in enumerate(data.get("subs", [])):
        who_ = s.get("name") or s.get("chat")
        try:
            dep, arv = codes[s["from"]], codes[s["to"]]
            subs.append(dict(chat=int(s["chat"]), name=str(s.get("name", s["chat"])),
                             dep=dep, arv=arv, dates=parse_dates(s["dates"]),
                             tr=parse_time(s.get("time")), min=max(int(s.get("min", 1)), 1),
                             cool=int(s.get("cooldown", COOL_DEFAULT)), new=bool(s.get("new", False))))
        except Exception as e:
            problems.append(f"subs.json: подписка №{i + 1} ({who_}) пропущена: "
                            f"{type(e).__name__} {e}")
    return subs, problems


# ---------------------------------------------------------------- охотник

class Hunter:
    def __init__(self, codes, token, send=None, alert=print, api=None, owner=None, state_dir=None):
        self.codes = codes
        self.names = {v: k for k, v in codes.items()}
        self.send = send or (lambda chat, text, markup=None: tg_send(token, chat, text, markup))
        self.api = api or (lambda method, body: tg(token, method, body))
        self.alert = alert                     # сообщение владельцу (сбои конфига, чат недоступен)
        self.owner = int(owner) if str(owner or "").lstrip("-").isdigit() else None
        self.subs, self.mtime, self.checked = [], None, 0
        self.active, self.active_key = {}, None
        self.cool, self.said, self.dead = {}, set(), set()
        self.lock = threading.Lock()
        self.mutes_path = os.path.join(state_dir or os.environ.get("STATE_DIRECTORY") or HERE, "mutes.json")
        self.mutes = self._load_mutes()
        self.pay_path = os.path.join(state_dir or os.environ.get("STATE_DIRECTORY") or HERE, "payments.json")
        self.cls_path = os.path.join(state_dir or os.environ.get("STATE_DIRECTORY") or HERE, "classes.json")
        self.classes = self._load_classes()

    # --- класс мест по чатам: нет записи = любой (прежнее поведение)
    CLASS_CHOICES = (("any", "Любой"), ("2Е", "Эконом"), ("1С", "Бизнес"))

    def _load_classes(self):
        try:
            with open(self.cls_path, encoding="utf-8") as f:
                data = json.load(f)
            ok = {c for c, _ in self.CLASS_CHOICES if c != "any"}
            return {int(k): v for k, v in data.items() if v in ok}
        except (OSError, ValueError, AttributeError):
            return {}

    def set_class(self, chat, cls):
        with self.lock:
            if cls in (None, "any"):
                self.classes.pop(chat, None)
            else:
                self.classes[chat] = cls
            try:
                tmp = self.cls_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({str(k): v for k, v in self.classes.items()}, f, ensure_ascii=False)
                os.replace(tmp, self.cls_path)
            except OSError as e:
                self.warn(f"classes.json не записан: {e}")

    def _class_text(self, chat):
        cur = self.classes.get(chat)
        name = self.CLASS_NAMES.get(cur, "любой") if cur else "любой"
        text = (f"Класс мест: {name}.\n"
                "• Любой — сообщаю, когда на поезде, где мест не было, они появились (в любом классе).\n"
                "• Эконом / Бизнес — сообщаю, когда мест именно в этом классе стало с нуля больше, "
                "даже если в другом классе они уже были.")
        row = [{"text": ("✓ " if (cur or "any") == c else "") + n, "callback_data": f"k|{c}"}
               for c, n in self.CLASS_CHOICES]
        return text, {"inline_keyboard": [row]}

    # --- снятые кнопкой даты: (чат, откуда, куда, дата)
    def _load_mutes(self):
        try:
            with open(self.mutes_path, encoding="utf-8") as f:
                today = datetime.now(TZ).date().isoformat()
                return {tuple(x) for x in json.load(f) if x[3] >= today}
        except (OSError, ValueError, IndexError, TypeError):
            return set()

    def _save_mutes(self):
        tmp = self.mutes_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(self.mutes), f, ensure_ascii=False)
        os.replace(tmp, self.mutes_path)

    def set_mute(self, chat, dep, arv, d, on=True):
        with self.lock:
            (self.mutes.add if on else self.mutes.discard)((chat, dep, arv, d))
            self.active_key = None            # список задач пересчитается
            try:
                self._save_mutes()
            except OSError as e:
                self.warn(f"mutes.json не записан: {e}")

    # --- конфиг и список опрашиваемых задач
    def reload(self):
        if time.time() - self.checked < 60:
            return
        self.checked = time.time()
        try:
            m = os.stat(CONF).st_mtime
        except FileNotFoundError:
            self.subs, self.mtime, self.active_key = [], None, None
            return
        if m == self.mtime:
            return
        self.mtime, self.active_key = m, None
        try:
            subs, problems = load_subs(CONF, self.codes)
            self.subs = subs
        except Exception as e:                 # файл битый — остаёмся на прежних подписках
            problems = [f"subs.json не разобран, работаю по прежним подпискам: {type(e).__name__} {e}"]
        for p in problems:
            self.warn(p)

    def warn(self, text):
        if text not in self.said:
            self.said.add(text)
            self.alert(text)

    def tasks(self, today):
        """-> {«откуда|куда|дата»: [подписки]} — что опрашивать «охотой» сегодня."""
        self.reload()
        if self.active_key == (today, self.mtime):
            return self.active
        per_chat, chosen = {}, {}
        lim = today + timedelta(days=SUB_DAYS)
        for s in self.subs:
            for d in sorted(s["dates"]):
                if (s["chat"], s["dep"], s["arv"], d) in self.mutes:
                    continue
                if today.isoformat() <= d <= lim.isoformat():
                    per_chat.setdefault(s["chat"], []).append((d, s))
        for chat, lst in per_chat.items():
            lst.sort(key=lambda x: x[0])
            if chat != self.owner:               # не больше MAX_PER_ROUTE дат на направление
                seen, kept = {}, []
                for d, s in lst:
                    k = (s["dep"], s["arv"])
                    seen[k] = seen.get(k, 0) + 1
                    if seen[k] <= MAX_PER_ROUTE:
                        kept.append((d, s))
                    else:
                        self.warn(f"subs.json: у чата {chat} больше {MAX_PER_ROUTE} дат на направление "
                                  f"{self.names.get(s['dep'], s['dep'])} → {self.names.get(s['arv'], s['arv'])}, "
                                  f"{d} не опрашивается")
                lst = kept
            if len(lst) > MAX_PER_CHAT:
                self.warn(f"subs.json: у чата {chat} {len(lst)} дат, опрашиваю первые {MAX_PER_CHAT}")
            for d, s in lst[:MAX_PER_CHAT]:
                task = f"{s['dep']}|{s['arv']}|{d}"
                chosen.setdefault(task, []).append(s)
        if len(chosen) > MAX_TOTAL:
            self.warn(f"subs.json: {len(chosen)} уникальных пар «направление+дата», потолок "
                      f"{MAX_TOTAL}: опрашиваю ближайшие по дате")
            keep = sorted(chosen, key=lambda k: k.split("|")[2])[:MAX_TOTAL]
            chosen = {k: chosen[k] for k in keep}
        self.active, self.active_key = chosen, (today, self.mtime)
        return chosen

    # --- события
    @staticmethod
    def total(seats, key):
        return sum(v for k, v in seats.get(key, {}).items() if k.startswith("car:"))

    class Snap(dict):
        """Снимок «ключ поезда → всего мест» + разбивка по классам (.cls) для триггера по классу."""
        cls = None

    def snapshot(self, seats, task):
        pre = task + "|"
        snap = self.Snap((k, self.total(seats, k)) for k in seats if k.startswith(pre))
        snap.cls = {k: {a[4:]: v for a, v in seats[k].items() if a.startswith("cls:") and v > 0}
                    for k in snap}
        return snap

    def _match(self, s, key, tot):
        if tot < s["min"]:
            return False
        if s["tr"]:
            h, m = key.split("|")[4][:2], key.split("|")[4][3:5]
            if not (s["tr"][0] <= int(h) * 60 + int(m) <= s["tr"][1]):
                return False
        return True

    CLASS_NAMES = {"2Е": "эконом", "1С": "бизнес"}      # прочие коды (например 1В) показываем как пришли

    @staticmethod
    def _money(vals):
        vals = sorted(vals)
        f = lambda v: f"{v:,}".replace(",", " ")
        return f"{f(vals[0])} сум" if len(vals) == 1 else f"{f(vals[0])}–{f(vals[-1])} сум"

    def note(self, task, by_key):
        """Свежий ответ источника по паре+дате: цены по классам и поезда, что есть в выдаче сейчас.
        Хранится только в памяти (формат состояния и журнала не меняется)."""
        cur = {}
        for key, t in by_key.items():
            prices = {}
            for c in t.get("cars") or []:
                for tf in c.get("tariffs") or []:
                    try:
                        if int(tf.get("freeSeats") or 0) <= 0:
                            continue
                        p = int(float(str(tf.get("tariff")).replace(" ", "")))
                    except (TypeError, ValueError):
                        continue
                    if p > 0:
                        prices.setdefault(str(tf.get("classServiceType", "?")), set()).add(p)
            cur[key] = prices
        self.__dict__.setdefault("_cur", {})[task] = cur

    def _only_cls(self, key, cls, cur):
        """«, эконом, 311 000 сум» для сообщения по выбранному классу (число мест уже только этого класса)."""
        pr = cur.get(key, {}).get(cls)
        return f", {self.CLASS_NAMES.get(cls, cls)}" + (f", {self._money(pr)}" if pr else "")

    def _cls_part(self, key, tot, seats, cur):
        """«, эконом, 311 000 сум» или « (бизнес 3 по 455 000 сум, эконом 33 по 311 000 сум)»; пусто, если
        разбивка по классам не сходится с итогом (она верна не у всех поездов)."""
        cls = {k[4:]: v for k, v in seats.get(key, {}).items() if k.startswith("cls:")}
        if not cls or sum(cls.values()) != tot:
            return ""
        pr = cur.get(key, {})
        parts = [(self.CLASS_NAMES.get(k, k), v, self._money(pr[k]) if pr.get(k) else "")
                 for k, v in sorted(cls.items())]
        if len(parts) == 1:
            return f", {parts[0][0]}" + (f", {parts[0][2]}" if parts[0][2] else "")
        return " (" + ", ".join(f"{n} {v}" + (f" по {m}" if m else "") for n, v, m in parts) + ")"

    # --- отчёт «что есть сейчас» сразу после добавления подписки
    def _want_info(self, chat, dep, arv, dates):
        today = datetime.now(TZ).date()
        lim = (today + timedelta(days=SUB_DAYS)).isoformat()
        tasks = []
        for d in sorted(dates):
            if today.isoformat() <= d <= lim:
                if (chat, dep, arv, d) in self.mutes:       # человек снова просит дату, снятую «Купил»
                    self.set_mute(chat, dep, arv, d, on=False)
                tasks.append(f"{dep}|{arv}|{d}")
        if tasks:
            with self.lock:
                self.__dict__.setdefault("_batches", []).append(
                    {"chat": chat, "dep": dep, "arv": arv, "tasks": tasks, "res": {}, "ts": time.time()})

    def _day_lines(self, task, seats, cur, now_dt):
        dep, arv, d = task.split("|")
        dd = date.fromisoformat(d)
        out = [f"{WD[dd.weekday()]} {dd:%d.%m}:"]
        gone = lambda k: d == now_dt.date().isoformat() and k.split("|")[4] < f"{now_dt:%H:%M}"
        keys = sorted((k for k in cur if not gone(k)), key=lambda k: k.split("|")[4])
        if not keys:
            return out + ["  скоростных поездов в выдаче пока нет (продажа, возможно, ещё не открыта)"]
        have = [(k, self.total(seats, k)) for k in keys]
        zero = [k for k, t in have if t <= 0]
        have = [(k, t) for k, t in have if t > 0]
        for k, t in have[:8]:
            num, tm = k.split("|")[3:5]
            out.append(f"  {num} {tm} — {seats_word(t)}" + self._cls_part(k, t, seats, cur))
        if len(have) > 8:
            out.append(f"  и ещё поездов с местами: {len(have) - 8}")
        if zero:
            out.append("  Мест нет: " + ", ".join(f"{k.split('|')[3]} {k.split('|')[4]}" for k in zero))
        return out

    def info(self, task, seats):
        """После note(): если по этой дате ждёт отчёт — собрать его; когда ответили все даты пачки —
        отправить одним сообщением. Ошибки не должны останавливать опрос."""
        try:
            self._info(task, seats)
        except Exception as e:
            print(f"✗ отчёт «сейчас»: {type(e).__name__} {e}", flush=True)

    def _info(self, task, seats):
        self._just = set()                    # чаты, которым этот опрос уже показан в отчёте (after их не дублирует)
        if not self.__dict__.get("_batches"):
            return
        cur = self.__dict__.get("_cur", {}).get(task, {})
        now_dt, ready = datetime.now(TZ), []
        with self.lock:
            for b in list(self._batches):
                if task in b["tasks"]:
                    self._just.add((b["chat"], task))
                    b["res"].setdefault(task, self._day_lines(task, seats, cur, now_dt))
                if len(b["res"]) == len(b["tasks"]) or time.time() - b["ts"] > 1800:
                    self._batches.remove(b)
                    ready.append(b)
        for b in ready:
            if not b["res"]:
                continue
            body = [ln for t in b["tasks"] for ln in b["res"].get(t, [])]
            text = (f"{self.names.get(b['dep'], b['dep'])} → {self.names.get(b['arv'], b['arv'])}: "
                    "что есть сейчас на выбранные даты\n" + "\n".join(body) +
                    "\nДальше бот пришлёт сообщение, когда места появятся там, где сейчас 0.")
            res = self.send(b["chat"], text[:3900], {"inline_keyboard": [[{"text": "Открыть сайт", "url": SITE}]]})
            if isinstance(res, tuple) and not res[0]:
                self.warn(f"в чат {b['chat']} отчёт не доставлен: {res[1]}")

    def _text(self, task, items, seats, resumed=False, chat=None, cls=None):
        """Одно сообщение на пару+дату: что случилось за этот опрос (полночная пачка — один абзац)."""
        dep, arv, d = task.split("|")
        dd = date.fromisoformat(d)
        titles = {"opened": "Открылась продажа" + (" после паузы" if resumed else ""),
                  "seats": "Появились места", "new": "Новый поезд в выдаче (возможно, замена номера)",
                  "now": "Сейчас есть места (прошлая проверка была давно — когда они появились, неизвестно)"}
        cur = self.__dict__.get("_cur", {}).get(task, {})
        hist = self.__dict__.get("_hist", {})
        now_ts = time.time()
        out = [f"{self.names.get(dep, dep)} → {self.names.get(arv, arv)}, {WD[dd.weekday()]} {dd:%d.%m}"
               + (f" · {self.CLASS_NAMES.get(cls, cls)}" if cls else "")]
        shown = set()
        for kind in ("opened", "seats", "new", "now"):
            rows = [(k, tot) for kd, k, tot, prev in items if kd == kind]
            if not rows:
                continue
            out.append(titles[kind] + ":")
            for key, tot in sorted(rows, key=lambda r: r[0].split("|")[4]):
                shown.add(key)
                num, tm = key.split("|")[3:5]
                row = f"  {num} {tm} — {seats_word(tot)}" + (
                    self._only_cls(key, cls, cur) if cls else self._cls_part(key, tot, seats, cur))
                if kind == "seats" and chat is not None:
                    n_ = 1 + sum(1 for t_ in hist.get((chat, key), []) if now_ts - t_ < 86400)
                    if n_ >= 2:
                        row += f" · снова, {n_}-й раз за сутки"
                out.append(row)
        if cur:                                            # только поезда из свежего ответа, ушедшие не показываем
            now_dt = datetime.now(TZ)
            gone = lambda k: d == now_dt.date().isoformat() and k.split("|")[4] < f"{now_dt:%H:%M}"
            more = sorted(((k, t) for k, t in self.snapshot(seats, task).items()
                           if k in cur and k not in shown and t > 0 and not gone(k)
                           and (not cls or seats.get(k, {}).get("cls:" + cls, 0) > 0)),
                          key=lambda x: x[0].split("|")[4])
            if more:
                out.append("Ещё на эту дату: " + "; ".join(
                    f"{k.split('|')[3]} {k.split('|')[4]} — {seats_word(t)}" for k, t in more[:4])
                    + (f" и ещё {len(more) - 4}" if len(more) > 4 else ""))
        out.append(f"Замечено {datetime.now(TZ):%H:%M:%S}.")
        return "\n".join(out)

    def _deliver(self, s, task, items, seats, resumed=False, cool=True, button=False, cls=None):
        """-> число отправленных сообщений (0 или 1)."""
        if s["chat"] in self.dead:
            return 0
        now = time.time()
        if cool:   # не повторять про тот же поезд (мигающие места), если мест много — всё равно сообщаем
            items = [i for i in items
                     if now - self.cool.get((s["chat"], i[1]), 0) >= s["cool"] or i[2] >= 10]
        if not items:
            return 0
        markup = {"inline_keyboard": [[{"text": "Открыть сайт", "url": SITE}]]}
        if button:                               # снять эту дату после покупки
            dep_, arv_, d_ = task.split("|")
            markup["inline_keyboard"].append([{"text": "Купил — снять эту дату",
                                            "callback_data": f"d|{dep_}|{arv_}|{d_}"}])
        ok, why = self.send(s["chat"], self._text(task, items, seats, resumed, chat=s["chat"], cls=cls), markup)
        if ok:
            if any(i[0] in ("seats", "opened", "new") for i in items):    # 0 → N: оплаченная дата «нашла» место
                self._mark_found(s["chat"], task)
            for kd_, key, _, _ in items:
                self.cool[(s["chat"], key)] = now
                if kd_ == "seats":                       # для пометки «снова, N-й раз за сутки»
                    h_ = self.__dict__.setdefault("_hist", {}).setdefault((s["chat"], key), [])
                    h_[:] = [t_ for t_ in h_ if now - t_ < 86400] + [now]
            return 1
        if why.startswith("HTTP 403"):          # пользователь заблокировал бота / не нажал /start
            self.dead.add(s["chat"])
        self.warn(f"в чат {s['chat']} ({s['name']}) не доставлено: {why}")
        return 0

    def after(self, task, before, was_empty, seats, stale=False):
        """Вызывать после применения ответа по задаче. before — snapshot до diff,
        was_empty — раньше на эту пару+дату приходил пустой список, stale — прошлый
        опрос был слишком давно (первый после подписки, рестарта или сбоя): тогда «было 0»
        устарело, и времени появления мест мы не знаем. -> число отправленных."""
        dep, arv, d = task.split("|")
        now_t = self.snapshot(seats, task)
        had = bool(before)
        bcls = getattr(before, "cls", None)      # разбивка «до»; у обычного dict её нет — по классам молчим
        cache = {}

        def events(cls):                         # [(вид, ключ, мест, было)]; cls=None — всего по поезду
            if cls in cache:
                return cache[cls]
            if cls and bcls is None:
                return []
            ev = []
            for key, tot in sorted(now_t.items()):
                n = seats.get(key, {}).get("cls:" + cls, 0) if cls else tot
                pt = before.get(key)
                was0 = (pt is not None and bcls.get(key, {}).get(cls, 0) == 0) if cls else pt == 0
                if pt is None and was_empty and not had:
                    if n > 0:
                        ev.append(("opened", key, n, None))
                elif pt is None and had and n > 0:
                    ev.append(("new", key, n, None))
                elif was0 and n > 0:
                    ev.append(("seats", key, n, 0))
            if stale:                            # честно: «есть», а не «появились»
                ev = [("now", key, n, None) for _, key, n, _ in ev]
            cache[cls] = ev
            return ev

        sent, told, resumed = 0, set(), None
        prevday = (date.fromisoformat(d) - timedelta(days=1)).isoformat()

        def was_paused():                        # дорогая проверка — только когда есть кому писать
            return not any(k.startswith(f"{dep}|{arv}|{prevday}|") for k in seats)

        for s in self.active.get(task, []):      # подписки на эту дату
            cls = self.classes.get(s["chat"])
            mine = [e for e in events(cls) if self._match(s, e[1], e[2])]
            if mine and (s["chat"], task) not in self.__dict__.get("_just", ()):   # уже показано в отчёте «сейчас»
                resumed = was_paused() if resumed is None else resumed
                sent += self._deliver(s, task, mine, seats, resumed, button=True, cls=cls)
                told.add(s["chat"])
        for s in self.subs:                      # «новые даты» по направлению
            if s["new"] and s["dep"] == dep and s["arv"] == arv and s["chat"] not in told:
                cls = self.classes.get(s["chat"])
                mine = [e for e in events(cls) if e[0] == "opened" and self._match(s, e[1], e[2])]
                if mine:
                    resumed = was_paused() if resumed is None else resumed
                    sent += self._deliver(s, task, mine, seats, resumed, cool=False, cls=cls)
        return sent


    # --- сообщения и кнопки от людей
    def handle_update(self, u):
        pq = u.get("pre_checkout_query")
        if pq:
            return self._on_pre_checkout(pq)
        cq = u.get("callback_query")
        if cq:
            if (cq.get("data") or "").startswith("w|"):
                return self._on_menu(cq)
            if (cq.get("data") or "").startswith("k|"):
                return self._on_class(cq)
            return self._on_button(cq)
        m = u.get("message") or {}
        if m.get("successful_payment"):
            return self._on_paid(m)
        chat = (m.get("chat") or {}).get("id")
        text = (m.get("text") or "").strip()
        text = self.MENU_TEXTS.get(text, text)      # кнопки под полем ввода
        if chat is None or not text.startswith("/"):
            return
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/start":
            known = self._allowed(chat)
            self.send(chat, f"Закрытая бета: бот сообщает о появлении мест на скоростные поезда. "
                            f"Ваш id: {chat}." + ("" if known else " Передайте его владельцу бота, "
                            "если хотите получать уведомления."),
                      self.MENU_KB if known else None)
            if not known:
                f = m.get("from") or {}
                self.warn(f"/start от нового пользователя: id {chat}, {f.get('first_name', '')} "
                          f"@{f.get('username', '')}")
        elif cmd == "/menu" or (cmd == "/watch" and len(text.split()) == 1):
            if not self._allowed(chat):
                self.send(chat, f"Доступ по приглашению. Ваш id: {chat} — передайте его владельцу бота.")
            elif cmd == "/watch":
                self._w()[chat] = {"f": None, "t": None, "ds": set(), "pg": 0}
                t_, rows_ = self._from_screen()
                self.send(chat, t_, {"inline_keyboard": rows_})
            else:
                self.send(chat, "Кнопки меню — под полем ввода.", self.MENU_KB)
        elif cmd == "/list":
            self.send(chat, self._list_text(chat), self._kb(self._list_markup(chat)))
        elif cmd == "/class":
            if not self._allowed(chat):
                self.send(chat, f"Доступ по приглашению. Ваш id: {chat} — передайте его владельцу бота.")
            else:
                arg = (text.split() + [""])[1].lower()
                pick = {"любой": "any", "any": "any", "эконом": "2Е", "бизнес": "1С"}.get(arg)
                if pick:
                    self.set_class(chat, pick)
                t_, kb_ = self._class_text(chat)
                self.send(chat, t_, kb_)
        elif cmd == "/resume":
            with self.lock:
                mine = [x for x in self.mutes if x[0] == chat]
            for x in mine:
                self.set_mute(*x, on=False)
            self.send(chat, f"Возвращено дат: {len(mine)}." if mine else "Снятых дат нет.")
        elif cmd in ("/invite", "/uninvite"):
            try:
                reply = self._invite(chat, text.split()[1:], add=(cmd == "/invite"))
            except Exception as e:
                print(f"✗ {cmd}: {type(e).__name__} {e}", flush=True)
                reply = "Не получилось обработать команду."
            self.send(chat, reply)
        elif cmd in ("/pay_test", "/refund_test") and chat == self.owner:
            try:
                reply = self._pay_test(chat) if cmd == "/pay_test" else self._refund_test(chat)
            except Exception as e:
                print(f"✗ {cmd}: {type(e).__name__} {e}", flush=True)
                reply = "Не получилось обработать команду."
            if reply:
                self.send(chat, reply)
        elif cmd == "/paysupport":
            self._paysupport(chat, m, text)
        elif cmd in ("/payments", "/refund_pay") and chat == self.owner:
            try:
                reply = self._payments(text.split()[1:], refund=(cmd == "/refund_pay"))
            except Exception as e:
                print(f"✗ {cmd}: {type(e).__name__} {e}", flush=True)
                reply = "Не получилось обработать команду."
            self.send(chat, reply)
        elif cmd == "/watch" and self._paid(chat):
            self.send(chat, f"Подписка платная: {STAR_PRICE} ⭐ за дату. Оформить: /menu → «➕ Добавить подписку» "
                            "(выбираете направление и даты, бот выставит счёт).")
        elif cmd in ("/watch", "/unwatch"):
            try:
                reply = self._edit_subs(chat, m, text.split()[1:], add=(cmd == "/watch"))
            except Exception as e:
                print(f"✗ {cmd}: {type(e).__name__} {e}", flush=True)
                reply = "Не получилось обработать команду."
            self.send(chat, reply)
        else:
            self.send(chat, "Команды: /list — ваши подписки, /watch — добавить, /unwatch — убрать, "
                            "/resume — вернуть снятые даты, /class — класс мест, /menu — кнопки, /start — ваш id."
                            + (" /paysupport — вопрос по оплате." if STAR_PRICE > 0 else ""))

    # --- оплата звёздами (Telegram Stars): пока только проверка механики для владельца
    PAY_PREFIX = "test|"

    def _pay_rows(self):
        try:
            with open(self.pay_path, encoding="utf-8") as f:
                rows = json.load(f)
            return rows if isinstance(rows, list) else []
        except (OSError, ValueError):
            return []

    def _pay_write(self, rows):
        tmp = self.pay_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        os.replace(tmp, self.pay_path)

    def _pay_test(self, chat):
        """Счёт на 1 звезду. -> текст ответа при ошибке, None если счёт отправлен."""
        try:
            self.api("sendInvoice", {
                "chat_id": chat, "title": "Тест оплаты звёздами",
                "description": "Проверка механики: 1 звезда. Вернуть её можно командой /refund_test.",
                "payload": f"{self.PAY_PREFIX}{chat}|{int(time.time())}",
                "currency": "XTR", "provider_token": "",
                "prices": [{"label": "Тест", "amount": 1}]})
            return None
        except urllib.error.HTTPError as e:
            return f"Счёт не создан: {tg_err(e)}"
        except Exception as e:
            return f"Счёт не создан: {type(e).__name__}"

    def _on_pre_checkout(self, pq):
        """Ответить на pre_checkout_query (Telegram ждёт 10 с). Принимаем только тестовый счёт владельца."""
        uid = (pq.get("from") or {}).get("id")
        payload = str(pq.get("invoice_payload") or "")
        if payload.startswith(self.SUB_PREFIX):
            ok, why = self._sub_ok(uid, pq.get("currency"), pq.get("total_amount"), payload)
        else:
            ok, why = (pq.get("currency") == "XTR" and pq.get("total_amount") == 1
                       and payload.startswith(self.PAY_PREFIX)
                       and uid is not None and uid == self.owner), "Оплата сейчас недоступна."
        body = {"pre_checkout_query_id": pq.get("id"), "ok": bool(ok)}
        if not ok:
            body["error_message"] = why
        try:
            self.api("answerPreCheckoutQuery", body)
        except Exception as e:
            print(f"✗ answerPreCheckoutQuery: {type(e).__name__} {getattr(e, 'code', '')}", flush=True)

    def _on_paid(self, m):
        """Сообщение successful_payment: записать платёж (charge id нужен для возврата)."""
        chat = (m.get("chat") or {}).get("id")
        sp = m.get("successful_payment") or {}
        if chat is None or not sp.get("telegram_payment_charge_id"):
            return self.warn(f"successful_payment без чата или charge id: {str(m)[:200]}")
        row = {"ts": int(time.time()), "chat": chat, "cur": sp.get("currency"),
               "amount": sp.get("total_amount"), "payload": sp.get("invoice_payload"),
               "charge": sp.get("telegram_payment_charge_id"), "refunded": False}
        sub = self._sub_payload(row["payload"])
        if sub and sub[0] == chat:
            row.update(kind="sub", dep=sub[1], arv=sub[2], date=sub[3])
        else:
            sub = None
        with self.lock:
            self._pay_write(self._pay_rows() + [row])
        if sub:
            return self._paid_sub(chat, m, row)
        test = str(row["payload"] or "").startswith(self.PAY_PREFIX)
        if not test:       # неожиданный платёж не теряем молча
            self.warn(f"неожиданный платёж: чат {chat}, {row['amount']} {row['cur']}, "
                      f"payload {row['payload']!r}, charge {row['charge']}")
        self.send(chat, f"Оплата получена: {row['amount']} ⭐." + (" Вернуть: /refund_test" if test else ""))

    def _refund_test(self, chat):
        """Вернуть последнюю невозвращённую тестовую оплату этого чата. -> текст ответа."""
        with self.lock:
            mine = [r for r in self._pay_rows() if r.get("chat") == chat and not r.get("refunded")
                    and str(r.get("payload") or "").startswith(self.PAY_PREFIX) and r.get("charge")]
        if not mine:
            return "Нечего возвращать: тестовых оплат без возврата нет."
        charge, amount = mine[-1]["charge"], mine[-1].get("amount")
        ok, why = self._refund_charge(chat, charge)
        return f"Возвращено: {amount} ⭐." if ok else why

    def _pay_update(self, charge, **fields):
        with self.lock:
            rows = self._pay_rows()
            for r in rows:
                if r.get("charge") == charge:
                    r.update(fields)
            self._pay_write(rows)

    def _refund_charge(self, chat, charge):
        """refundStarPayment + пометка в payments.json. -> (успех, текст ошибки «Возврат не прошёл: …»)."""
        try:                                       # сеть — вне замка, чтобы не задерживать охоту
            res = self.api("refundStarPayment", {"user_id": chat, "telegram_payment_charge_id": charge})
        except urllib.error.HTTPError as e:
            return False, f"Возврат не прошёл: {tg_err(e)}"
        except Exception as e:
            return False, f"Возврат не прошёл: {type(e).__name__}"
        if not (res.get("ok") and res.get("result") is True):
            return False, f"Возврат не прошёл: ответ Telegram {str(res)[:120]}"
        self._pay_update(charge, refunded=int(time.time()))
        return True, ""

    # --- платные подписки: 1 дата = STAR_PRICE звёзд; звезда остаётся, если на дату хоть раз пришло 0 → N
    SUB_PREFIX = "sub|"

    def _paid(self, chat):
        return STAR_PRICE > 0 and (chat != self.owner or PAY_OWNER)

    @staticmethod
    def _sub_payload(payload):
        """«sub|чат|откуда|куда|дата|время» -> (чат, откуда, куда, дата) или None."""
        p = str(payload or "").split("|")
        try:
            if len(p) == 6 and p[0] == "sub":
                date.fromisoformat(p[4])
                return int(p[1]), p[2], p[3], p[4]
        except ValueError:
            pass
        return None

    def _route_dates(self, chat, dep, arv, iso_today):
        return {d for s in self.subs if s["chat"] == chat and s["dep"] == dep and s["arv"] == arv
                for d in s["dates"] if d >= iso_today and (chat, dep, arv, d) not in self.mutes}

    def _sub_ok(self, uid, cur, total, payload):
        """pre_checkout_query по подписке (ответить надо за 10 с — без сети). -> (ок, причина)."""
        sub = self._sub_payload(payload)
        if not sub:
            return False, "Счёт не распознан, откройте меню заново."
        chat, dep, arv, d = sub
        if cur != "XTR" or STAR_PRICE <= 0 or total != STAR_PRICE or uid != chat or not self._paid(chat):
            return False, "Цена или условия изменились, откройте меню заново."
        today = datetime.now(TZ).date()
        if not today <= date.fromisoformat(d) <= today + timedelta(days=SUB_DAYS):
            return False, f"Подписка — на даты не дальше {SUB_DAYS} дней вперёд, откройте меню заново."
        if dep not in self.names or arv not in self.names or dep == arv:
            return False, "Направление не распознано."
        have = self._route_dates(chat, dep, arv, today.isoformat())
        if d in have:
            return False, "Эта дата уже в подписке."
        if chat != self.owner and len(have | {d}) > MAX_PER_ROUTE:
            return False, f"Не больше {MAX_PER_ROUTE} дат на направление."
        with self.lock:
            if any(r.get("kind") == "sub" and r.get("chat") == chat and (r.get("dep"), r.get("arv"), r.get("date")) == (dep, arv, d)
                   and not r.get("refunded") and not r.get("settled") for r in self._pay_rows()):
                return False, "Эта дата уже оплачена."
        return True, ""

    def _sub_invoices(self, chat, fname, tname, dates):
        """Счёт на каждую дату. -> текст для экрана."""
        dep, arv = self.codes[fname], self.codes[tname]
        today = datetime.now(TZ).date().isoformat()
        have = self._route_dates(chat, dep, arv, today)
        lines, sent_n = [], 0
        for d in sorted(dates):
            dd = f"{d[8:10]}.{d[5:7]}"
            if d in have:
                lines.append(f"{dd}: уже в подписке.")
                continue
            if chat != self.owner and len(have | {d}) > MAX_PER_ROUTE:
                lines.append(f"{dd}: не больше {MAX_PER_ROUTE} дат на направление.")
                continue
            have = have | {d}
            try:
                self.api("sendInvoice", {
                    "chat_id": chat, "title": f"Подписка {fname}–{tname} {dd}"[:32],
                    "description": (f"Бот следит за местами {fname} → {tname} на {dd} и напишет, когда места появятся "
                                    "там, где сейчас 0. Если до даты отправления ни разу не появятся, звезда "
                                    "вернётся на следующий день.")[:255],
                    "payload": f"{self.SUB_PREFIX}{chat}|{dep}|{arv}|{d}|{int(time.time())}",
                    "currency": "XTR", "provider_token": "",
                    "prices": [{"label": f"Подписка {dd}", "amount": STAR_PRICE}]})
                sent_n += 1
            except urllib.error.HTTPError as e:
                lines.append(f"{dd}: счёт не создан ({tg_err(e)}).")
            except Exception as e:
                lines.append(f"{dd}: счёт не создан ({type(e).__name__}).")
        head = (f"{fname} → {tname}: выставлено счетов: {sent_n} по {STAR_PRICE} ⭐. Подписка на дату включится "
                "после оплаты. Если до даты отправления ни разу не появятся места, звезда вернётся сама."
                if sent_n else f"{fname} → {tname}: счёт не выставлен.")
        return head + ("\n" + "\n".join(lines) if lines else "")

    def _paid_sub(self, chat, m, row):
        """Оплата прошла: включить подписку; не получилось — сразу вернуть звезду."""
        d = row["date"]
        reply = self._edit_subs(chat, m, [self.names[row["dep"]], self.names[row["arv"]], f"{d[8:10]}.{d[5:7]}"], add=True)
        if reply.startswith("Добавлено"):
            self.send(chat, f"Оплата получена: {row['amount']} ⭐. " + reply + "\n\nЕсли до даты отправления ни разу "
                                                                         "не появятся места, звезда вернётся сама.")
            return
        ok, why = self._refund_charge(chat, row["charge"])
        self.send(chat, "Оплата получена, но подписку включить не удалось: " + reply.split("\n")[0]
                  + (" Звезда возвращена." if ok else " Возврат не прошёл, владельцу сообщено."))
        if not ok:
            self.warn(f"оплата подписки без подписки, возврат не прошёл: чат {chat}, charge {row['charge']}: {why}")

    def _mark_found(self, chat, task):
        """Сообщение 0 → N ушло: оплаченная дата «нашла» место, звезда остаётся."""
        try:
            dep, arv, d = task.split("|")
            with self.lock:
                rows = self._pay_rows()
                hit = [r for r in rows if r.get("kind") == "sub" and r.get("chat") == chat and not r.get("refunded")
                       and not r.get("found") and (r.get("dep"), r.get("arv"), r.get("date")) == (dep, arv, d)]
                for r in hit:
                    r["found"] = int(time.time())
                if hit:
                    self._pay_write(rows)
        except Exception as e:
            print(f"✗ отметка «нашли»: {type(e).__name__} {e}", flush=True)

    def settle(self):
        """Раз в час, в отдельном потоке: оплаченные даты, прошедшие без «Появились места», — вернуть звезду."""
        if time.time() - self.__dict__.get("_settled", 0) < 3600:
            return
        self._settled = time.time()
        threading.Thread(target=self._settle_run, daemon=True).start()

    def _settle_run(self):
        try:
            today = datetime.now(TZ).date().isoformat()
            with self.lock:
                due = [r for r in self._pay_rows() if r.get("kind") == "sub" and not r.get("refunded")
                       and not r.get("settled") and str(r.get("date")) < today]
            for r in due:
                if r.get("found"):
                    self._pay_update(r["charge"], settled=int(time.time()))        # звезда остаётся
                    continue
                ok, why = self._refund_charge(r["chat"], r["charge"])
                if not ok:
                    self.warn(f"возврат за подписку не прошёл: чат {r['chat']}, {r['date']}: {why}")
                    continue
                d = r["date"]
                self.send(r["chat"], f"{self.names.get(r['dep'], r['dep'])} → {self.names.get(r['arv'], r['arv'])}, "
                                     f"{d[8:10]}.{d[5:7]}: места ни разу не появились, звезда возвращена.")
        except Exception as e:
            print(f"✗ возвраты за подписки: {type(e).__name__} {e}", flush=True)

    def _paysupport(self, chat, m, text):
        """/paysupport (требование Telegram): ответить человеку, обращение — владельцу."""
        arg = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        self.send(chat, "Оплата звёздами: бот выставляет счёт на каждую дату подписки. Если до даты отправления ни "
                        "разу не появились места, звезда возвращается сама на следующий день. Другая проблема с оплатой: "
                        "напишите одним сообщением «/paysupport что случилось», владелец бота ответит."
                        + ("" if not arg else "\n\nВаше обращение передано владельцу."))
        if arg and self.owner and chat != self.owner:
            f = m.get("from") or {}
            self.send(self.owner, f"/paysupport от {f.get('first_name', '')} @{f.get('username', '')} (чат {chat}): {arg[:500]}")

    def _payments(self, args, refund):
        """Владельцу: /payments — последние платежи с номерами, /refund_pay N — вернуть платёж N вручную."""
        with self.lock:
            rows = self._pay_rows()
        if refund:
            if len(args) != 1 or not args[0].isdigit() or not 1 <= int(args[0]) <= len(rows):
                return "Формат: /refund_pay N — номер из /payments."
            r = rows[int(args[0]) - 1]
            if r.get("refunded"):
                return "Этот платёж уже возвращён."
            ok, why = self._refund_charge(r["chat"], r["charge"])
            if not ok:
                return why
            if r.get("kind") == "sub":
                self.send(r["chat"], "Платёж за подписку возвращён владельцем бота.")
            return f"Возвращено: {r.get('amount')} ⭐ (чат {r['chat']})."
        if not rows:
            return "Платежей нет."
        out = []
        for i, r in enumerate(rows, 1):
            if i <= len(rows) - 10:
                continue
            st = ("возвращён" if r.get("refunded") else "звезда остаётся" if r.get("found") or r.get("settled")
                  else "ждёт даты" if r.get("kind") == "sub" else "тест")
            what = (f"{self.names.get(r.get('dep'), r.get('dep'))}→{self.names.get(r.get('arv'), r.get('arv'))} {r.get('date')}"
                    if r.get("kind") == "sub" else "тест")
            out.append(f"{i}. чат {r.get('chat')}, {r.get('amount')} ⭐, {what}: {st}")
        return "Последние платежи:\n" + "\n".join(out)

    # --- подписки из бота: /watch и /unwatch (патч seats-watch-cmd)
    def _allowed(self, chat):
        return (chat == self.owner or any(s["chat"] == chat for s in self.subs)
                or chat in self._invited_ids())

    def _station_key(self, word):
        norm = lambda x: x.strip().lower().replace("ё", "е")
        w = norm(word)
        cand = [k for k in self.codes if norm(k) == w] or [k for k in self.codes if norm(k).startswith(w)]
        return cand[0] if cand and len({self.codes[k] for k in cand}) == 1 else None

    def _user_dates(self, tokens, today, past_ok=False):
        """«25.10» или «25.10..27.10» -> множество ISO-дат. ValueError — текст для человека."""
        import re
        out = set()
        for t in tokens:
            a, _, b = t.partition("..")
            ds = []
            for part in (a, b or a):
                m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})", part)
                if not m:
                    raise ValueError(f"Не понял дату «{t}», нужен вид 25.10 или 25.10..27.10.")
                try:
                    d = date(today.year, int(m.group(2)), int(m.group(1)))
                except ValueError:
                    raise ValueError(f"Нет такой даты: «{part}».")
                if d < today and (today - d).days > 200:     # 05.01 в конце декабря — это следующий год
                    d = d.replace(year=d.year + 1)
                ds.append(d)
            if ds[1] < ds[0] or (ds[1] - ds[0]).days > 30:
                raise ValueError(f"Диапазон «{t}» неверный или длиннее 31 дня.")
            if ds[0] < today and not past_ok:
                raise ValueError(f"Дата {ds[0]:%d.%m} уже прошла.")
            out |= {(ds[0] + timedelta(days=i)).isoformat() for i in range((ds[1] - ds[0]).days + 1)}
        return out

    @staticmethod
    def _fmt_dates(ds):
        ds = sorted(ds)
        f = lambda d: f"{d[8:10]}.{d[5:7]}"
        return ", ".join(f(d) for d in ds) if len(ds) <= 6 else f"{f(ds[0])}…{f(ds[-1])} ({len(ds)} дат)"

    def _edit_subs(self, chat, m, args, add):
        """/watch Откуда Куда дата [мин_мест] и /unwatch Откуда Куда [дата] -> текст ответа."""
        import re
        if not self._allowed(chat):
            return f"Доступ по приглашению. Ваш id: {chat} — передайте его владельцу бота."
        today = datetime.now(TZ).date()
        usage = ("Формат: /watch Откуда Куда дата [мин_мест]\n"
                 "Пример: /watch Ташкент Самарканд 25.10 2\n"
                 "Диапазон дат: 25.10..27.10. Убрать: /unwatch Откуда Куда [дата].")
        dtok = [a for a in args if re.fullmatch(r"\d{1,2}\.\d{1,2}(\.\.\d{1,2}\.\d{1,2})?", a)]
        rest = [a for a in args if a not in dtok]
        nums = [a for a in rest if a.isdigit()]
        words = [a for a in rest if not a.isdigit()]
        if len(words) != 2 or len(nums) > 1 or (add and not dtok) or (nums and not add):
            return usage
        n = int(nums[0]) if nums else None
        if n is not None and not 1 <= n <= 50:
            return "Мин. мест — число от 1 до 50."
        keys = [self._station_key(w) for w in words]
        for w, k in zip(words, keys):
            if k is None:
                return f"Не знаю станцию «{w}». Доступные: " + ", ".join(sorted(self.codes))[:600]
        fk, tk = keys
        dep, arv = self.codes[fk], self.codes[tk]
        if dep == arv:
            return "Откуда и куда совпадают."
        try:
            dates = self._user_dates(dtok, today, past_ok=not add)
        except ValueError as e:
            return str(e)
        iso_today = today.isoformat()
        last = today + timedelta(days=SUB_DAYS)
        if add and max(dates) > last.isoformat():
            return (f"Подписка — на даты не дальше {SUB_DAYS} дней вперёд (до {last:%d.%m}). "
                    "Более поздние добавьте, когда они войдут в этот срок.")
        with self.lock:
            try:
                with open(CONF, encoding="utf-8") as f:
                    data = json.load(f)
            except FileNotFoundError:               # свежий сервер: файла ещё нет, начинаем с пустого
                data = {"subs": []}
            except (OSError, ValueError) as e:
                self.warn(f"/watch: subs.json не прочитан: {type(e).__name__} {e}")
                return "Не получилось прочитать файл подписок, владельцу сообщено."
            raw = data.setdefault("subs", [])
            same = [x for x in raw if str(x.get("chat")) == str(chat)
                    and self.codes.get(x.get("from")) == dep and self.codes.get(x.get("to")) == arv]
            if add:
                if same:
                    e0 = same[0]
                    try:
                        old = parse_dates(e0["dates"])
                    except Exception:
                        old = set()
                    e0["dates"] = sorted(d for d in old | dates if d >= iso_today)
                    if n:
                        e0["min"] = n
                    shown_min = e0.get("min", 1)
                else:
                    nm = (next((x.get("name") for x in raw if str(x.get("chat")) == str(chat) and x.get("name")), None)
                          or (m.get("from") or {}).get("first_name") or str(chat))
                    raw.append({"chat": chat, "name": nm, "from": fk, "to": tk,
                                "dates": sorted(dates), "min": n or 1})
                    shown_min = n or 1
                done = f"Добавлено: {self.names.get(dep, dep)} → {self.names.get(arv, arv)}, " \
                       f"{self._fmt_dates(dates)}. Мест от {shown_min}."
            else:
                if not same:
                    return "Такой подписки нет."
                removed = set()
                for x in same:
                    try:
                        old = parse_dates(x["dates"])
                    except Exception:
                        old = set()
                    if dates:
                        left = old - dates
                        removed |= old & dates
                        if left:
                            x["dates"] = sorted(left)
                        else:
                            raw.remove(x)
                    else:
                        removed |= old
                        raw.remove(x)
                if dates and not removed:
                    return "Этих дат в подписке нет."
                done = f"Снято: {self.names.get(dep, dep)} → {self.names.get(arv, arv)}" + \
                       (f", {self._fmt_dates(removed)}." if dates else ", вся подписка.")
            tmp = CONF + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                subs, _ = load_subs(tmp, self.codes)
                if add:                           # потолки — те же, что в tasks()
                    lim = (today + timedelta(days=SUB_DAYS)).isoformat()
                    trip = lambda ss: {(s["dep"], s["arv"], d) for s in ss for d in s["dates"]
                                       if iso_today <= d <= lim
                                       and (s["chat"], s["dep"], s["arv"], d) not in self.mutes}
                    if chat != self.owner:                # лимит дат на одно направление (снятые «Купил» не считаются)
                        route = {d for s in subs if s["chat"] == chat and s["dep"] == dep and s["arv"] == arv
                                 for d in s["dates"] if d >= iso_today and (chat, dep, arv, d) not in self.mutes}
                        if len(route) > MAX_PER_ROUTE:
                            os.remove(tmp)
                            return (f"Лимит: не больше {MAX_PER_ROUTE} дат на одно направление, с этой подпиской "
                                    f"вышло {len(route)}. Уберите лишнюю кнопкой ✖ в «Мои подписки» "
                                    "(или /unwatch Откуда Куда дата).")
                    mine = trip([s for s in subs if s["chat"] == chat])
                    if len(mine) > MAX_PER_CHAT:
                        os.remove(tmp)
                        return (f"Потолок: не больше {MAX_PER_CHAT} дат на человека, с этой подпиской вышло "
                                f"{len(mine)}. Уберите лишнее: /unwatch Откуда Куда дата.")
                    if len(trip(subs)) > MAX_TOTAL:
                        os.remove(tmp)
                        return "Общий потолок опроса исчерпан, подписка не добавлена. Напишите владельцу бота."
                os.replace(tmp, CONF)
            except OSError as e:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                self.warn(f"/watch: subs.json не записан: {type(e).__name__} {e}")
                return "Не получилось сохранить подписку, владельцу сообщено."
            self.subs, self.mtime, self.checked, self.active_key = subs, None, 0, None
        if add:
            self._want_info(chat, dep, arv, dates)
            done += "\nСейчас проверю, есть ли места на эти даты, и пришлю отдельным сообщением."
        return done + "\n\n" + self._list_text(chat)

    # --- приглашения (патч seats-invite): владелец пускает людей без правки файла
    def _invited_ids(self):
        try:
            with open(CONF, encoding="utf-8") as f:
                return {int(x["chat"]) for x in json.load(f).get("invited", [])}
        except Exception:
            return set()

    def _invite(self, chat, args, add):
        """/invite id [имя], /invite (список), /uninvite id — только владельцу -> текст ответа."""
        if self.owner is None or chat != self.owner:
            return "Команда только для владельца бота."
        usage = "/invite id [имя] — пригласить, /invite — список, /uninvite id — убрать вместе с подписками."
        target = None
        if args or not add:
            try:
                target = int(args[0])
            except (ValueError, IndexError):
                return usage
        name = " ".join(args[1:]).strip()
        notify = False
        with self.lock:
            try:
                with open(CONF, encoding="utf-8") as f:
                    data = json.load(f)
            except FileNotFoundError:
                data = {"subs": []}
            except (OSError, ValueError) as e:
                self.warn(f"/invite: subs.json не прочитан: {type(e).__name__} {e}")
                return "Не получилось прочитать файл подписок, владельцу сообщено."
            inv = data.setdefault("invited", [])
            raw = data.setdefault("subs", [])
            if add and target is None:               # список
                names = {}
                for x in raw:
                    names.setdefault(str(x.get("chat")), x.get("name") or "")
                lines = [f"{x.get('chat')} {x.get('name') or ''}".strip() for x in inv]
                out = "Приглашены:\n" + "\n".join(lines) if lines else "Приглашённых нет."
                if names:
                    out += "\n\nЕсть подписки у:\n" + "\n".join(f"{c} {n}".strip() for c, n in names.items())
                return out
            if add:
                found = [x for x in inv if str(x.get("chat")) == str(target)]
                if found:
                    if name:
                        found[0]["name"] = name
                    done = f"{target} уже приглашён."
                else:
                    inv.append({"chat": target, "name": name or str(target)})
                    done = f"Приглашён: {target}" + (f" ({name})." if name else ".")
                    notify = True
            else:
                if target == self.owner:
                    return "Владельца убирать нельзя."
                n_inv = len(inv)
                data["invited"] = [x for x in inv if str(x.get("chat")) != str(target)]
                n_subs = sum(1 for x in raw if str(x.get("chat")) == str(target))
                data["subs"] = [x for x in raw if str(x.get("chat")) != str(target)]
                if n_inv == len(data["invited"]) and not n_subs:
                    return "Такого id нет среди приглашённых и подписчиков."
                done = f"Убрано: {target}, подписок удалено: {n_subs}."
            tmp = CONF + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                subs, _ = load_subs(tmp, self.codes)
                os.replace(tmp, CONF)
            except OSError as e:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                self.warn(f"/invite: subs.json не записан: {type(e).__name__} {e}")
                return "Не получилось сохранить, владельцу сообщено."
            self.subs, self.mtime, self.checked, self.active_key = subs, None, 0, None
        if notify:                                   # сообщить приглашённому (если он уже нажал /start)
            res = self.send(target, "Вас пригласили в закрытую бету бота: он сообщает о появлении мест на "
                                    "скоростные поезда. Добавить подписку: /watch Откуда Куда дата, например "
                                    "/watch Ташкент Самарканд 25.10. Ваши подписки: /list.", self.MENU_KB)
            if isinstance(res, tuple) and not res[0]:
                done += (f"\nБот не смог написать ему ({res[1]}): пусть сначала нажмёт /start, "
                         "приглашение уже сохранено.")
        return done

    # --- кнопочное меню (патч seats-menu): станции и даты выбираются нажатиями
    MENU_KB = {"keyboard": [[{"text": "➕ Добавить подписку"}, {"text": "📋 Мои подписки"}]],
               "resize_keyboard": True, "is_persistent": True}
    MENU_TEXTS = {"➕ Добавить подписку": "/watch", "📋 Мои подписки": "/list"}
    MENU_CITIES = ("Ташкент", "Самарканд", "Бухара", "Ургенч")    # где ходят скоростные поезда
    PAGE_DAYS = 14

    def _w(self):
        if not hasattr(self, "_wiz"):
            self._wiz = {}                      # чат -> выбор в процессе; после рестарта старые кнопки «устарели»
        return self._wiz

    def _cities(self):
        return [k for k in self.MENU_CITIES if k in self.codes]

    def _screen(self, chat, mid, text, rows):
        body = {"chat_id": chat, "message_id": mid, "text": text, "disable_web_page_preview": True}
        if rows is not None:
            body["reply_markup"] = {"inline_keyboard": rows}
        try:
            self.api("editMessageText", body)
        except Exception as e:                  # «message is not modified» и т. п. — не страшно
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            print(f"✗ меню: {type(e).__name__} {getattr(e, 'code', '')} {detail}", flush=True)

    @staticmethod
    def _kb(rows):
        return None if rows is None else {"inline_keyboard": rows}

    @staticmethod
    def _grid(btns, n):
        return [btns[j:j + n] for j in range(0, len(btns), n)]

    def _from_screen(self):
        btns = [{"text": c, "callback_data": f"w|f|{i}"} for i, c in enumerate(self._cities())]
        rows = self._grid(btns, 2) + [[{"text": "Отмена", "callback_data": "w|c"}]]
        return "Откуда едем?", rows

    def _to_screen(self, st):
        cs = self._cities()
        btns = [{"text": c, "callback_data": f"w|t|{i}"} for i, c in enumerate(cs) if i != st["f"]]
        rows = self._grid(btns, 2) + [[{"text": "‹ Назад", "callback_data": "w|b"},
                                        {"text": "Отмена", "callback_data": "w|c"}]]
        return f"Откуда: {cs[st['f']]}. Куда?", rows

    def _dates_screen(self, st, note=""):
        cs = self._cities()
        today = datetime.now(TZ).date()
        wd = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
        total = SUB_DAYS + 1
        a = st["pg"] * self.PAGE_DAYS
        b = min(a + self.PAGE_DAYS, total)
        btns = []
        for k in range(a, b):
            d = today + timedelta(days=k)
            mark = "✓ " if d.isoformat() in st["ds"] else ""
            btns.append({"text": f"{mark}{wd[d.weekday()]} {d:%d.%m}", "callback_data": f"w|d|{d.isoformat()}"})
        rows = self._grid(btns, 4)
        nav = []
        if st["pg"] > 0:
            nav.append({"text": "‹ Раньше", "callback_data": f"w|p|{st['pg'] - 1}"})
        if b < total:
            nav.append({"text": "Позже ›", "callback_data": f"w|p|{st['pg'] + 1}"})
        if nav:
            rows.append(nav)
        rows.append([{"text": f"Готово ({len(st['ds'])})", "callback_data": "w|ok"}])
        rows.append([{"text": "‹ Назад", "callback_data": "w|b"}, {"text": "Отмена", "callback_data": "w|c"}])
        chosen = self._fmt_dates(st["ds"]) if st["ds"] else "пока ничего"
        text = ((note + "\n\n") if note else "") + (f"{cs[st['f']]} → {cs[st['t']]}\n"
                f"Отметьте даты (повторное нажатие снимает), не больше {MAX_PER_ROUTE} на направление, затем «Готово». "
                f"Даты — на {SUB_DAYS} дней вперёд.\n" f"Выбрано: {chosen}")
        return text, rows

    def _list_markup(self, chat):
        if not self._allowed(chat):
            return None
        today = datetime.now(TZ).date().isoformat()
        rows = []
        for s in self.subs:
            if s["chat"] != chat:
                continue
            for d in sorted(x for x in s["dates"] if x >= today):
                label = (f"✖ {self.names.get(s['dep'], s['dep'])} → {self.names.get(s['arv'], s['arv'])} "
                         f"{d[8:10]}.{d[5:7]}")
                rows.append([{"text": label, "callback_data": f"w|u|{s['dep']}|{s['arv']}|{d}"}])
        rows = rows[:12]
        rows.append([{"text": "➕ Добавить подписку", "callback_data": "w|n"}])
        return rows

    def _on_menu(self, cq):
        t0 = time.time()
        try:
            return self._on_menu_inner(cq)
        finally:
            chat_ = ((cq.get("message") or {}).get("chat") or {}).get("id")
            print(f"меню: {cq.get('data')} чат {chat_} за {int((time.time() - t0) * 1000)} мс", flush=True)

    def _on_menu_inner(self, cq):
        data = cq.get("data") or ""
        msg = cq.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        mid = msg.get("message_id")

        def ack(text=None):
            body = {"callback_query_id": cq.get("id")}
            if text:
                body["text"] = text
                print(f"меню: всплывающий ответ «{text}»", flush=True)
            def send_ack():                 # не держим Listener, если Telegram отвечает медленно
                t1 = time.time()
                try:
                    self.api("answerCallbackQuery", body)
                except Exception as e:
                    print(f"✗ меню: ответ на нажатие не ушёл ({type(e).__name__}) "
                          f"за {int((time.time() - t1) * 1000)} мс", flush=True)
            threading.Thread(target=send_ack, daemon=True).start()

        if chat is None or mid is None or not self._allowed(chat):
            return ack("Доступ по приглашению")
        p = data.split("|")
        cs, st = self._cities(), self._w().get(chat)
        today = datetime.now(TZ).date()
        who = {"from": cq.get("from") or {}}
        try:
            act = p[1]
            if act == "n":
                self._w()[chat] = st = {"f": None, "t": None, "ds": set(), "pg": 0}
                text, rows = self._from_screen()
            elif act == "l":
                text, rows = self._list_text(chat), self._list_markup(chat)
            elif act == "c":
                self._w().pop(chat, None)
                text, rows = "Отменено. /menu — открыть заново.", None
            elif act == "u" and len(p) == 5:
                dep, arv, d = p[2], p[3], p[4]
                date.fromisoformat(d)
                nm = lambda c: self.names.get(c, c)
                text = self._edit_subs(chat, who, [nm(dep), nm(arv), f"{d[8:10]}.{d[5:7]}"], add=False)
                rows = self._list_markup(chat)
            elif act in ("f", "t", "d", "p", "b", "ok"):
                if st is None:
                    return ack("Меню устарело — откройте заново: /watch")
                if act == "f":
                    i = int(p[2])
                    if not 0 <= i < len(cs):
                        raise ValueError
                    st["f"], st["t"] = i, None
                    text, rows = self._to_screen(st)
                elif act == "t":
                    i = int(p[2])
                    if st["f"] is None or i == st["f"] or not 0 <= i < len(cs):
                        raise ValueError
                    st["t"], st["pg"] = i, 0
                    text, rows = self._dates_screen(st)
                elif st["f"] is None or (act != "b" and st["t"] is None):
                    raise ValueError
                elif act == "d":
                    d = date.fromisoformat(p[2])
                    if not today <= d <= today + timedelta(days=SUB_DAYS):
                        raise ValueError
                    if chat != self.owner and d.isoformat() not in st["ds"]:
                        dep_, arv_ = self.codes[cs[st["f"]]], self.codes[cs[st["t"]]]
                        have = {x for s_ in self.subs if s_["chat"] == chat and s_["dep"] == dep_ and s_["arv"] == arv_
                                for x in s_["dates"] if x >= today.isoformat() and (chat, dep_, arv_, x) not in self.mutes}
                        if len(have | st["ds"] | {d.isoformat()}) > MAX_PER_ROUTE:
                            return ack(f"Не больше {MAX_PER_ROUTE} дат на направление"
                                       + (f" (уже подписано: {len(have)})" if have else ""))
                    st["ds"] ^= {d.isoformat()}
                    text, rows = self._dates_screen(st)
                elif act == "p":
                    n = int(p[2])
                    if not 0 <= n * self.PAGE_DAYS <= SUB_DAYS:
                        raise ValueError
                    st["pg"] = n
                    text, rows = self._dates_screen(st)
                elif act == "b":
                    if st["t"] is not None:
                        st["t"] = None
                        text, rows = self._to_screen(st)
                    else:
                        st["f"] = None
                        text, rows = self._from_screen()
                else:                                         # ok
                    if not st["ds"]:
                        return ack("Сначала отметьте хотя бы одну дату")
                    if self._paid(chat):                      # платно: счёт на каждую дату, подписка — после оплаты
                        text, rows = self._sub_invoices(chat, cs[st["f"]], cs[st["t"]], st["ds"]), None
                        self._w().pop(chat, None)
                        ack()
                        return self._screen(chat, mid, text, rows)
                    toks = [cs[st["f"]], cs[st["t"]]] + [f"{x[8:10]}.{x[5:7]}" for x in sorted(st["ds"])]
                    res = self._edit_subs(chat, who, toks, add=True)
                    if res.startswith("Добавлено"):
                        self._w().pop(chat, None)
                        text, rows = res, self._list_markup(chat)
                    else:                                     # потолок, сбой записи и т. п. — остаёмся на датах
                        text, rows = self._dates_screen(st, note=res)
            else:
                raise ValueError
        except (ValueError, IndexError, TypeError):
            return ack("Кнопка не распознана")
        except Exception as e:
            print(f"✗ меню: {type(e).__name__} {e}", flush=True)
            return ack("Не получилось, попробуйте ещё раз")
        ack()
        self._screen(chat, mid, text, rows)

    def _list_text(self, chat):
        mine = [s for s in self.subs if s["chat"] == chat]
        if not mine:
            return "Подписок нет."
        today = datetime.now(TZ).date().isoformat()
        lim = (datetime.now(TZ).date() + timedelta(days=SUB_DAYS)).isoformat()
        lines = []
        for s in mine:
            ds = sorted(d for d in s["dates"] if d >= today)
            off = [d for d in ds if (chat, s["dep"], s["arv"], d) in self.mutes]
            on = [d for d in ds if d not in off]
            fmt = lambda xs: ", ".join(f"{d[8:10]}.{d[5:7]}" for d in xs) or "—"
            far = [d for d in on if d > lim]
            on = [d for d in on if d <= lim]
            lines.append(f"{self.names.get(s['dep'], s['dep'])} → {self.names.get(s['arv'], s['arv'])}: "
                         f"{fmt(on)}" + (f" (снято: {fmt(off)})" if off else "")
                         + (f" (опрос начнётся за {SUB_DAYS} дней до даты: {fmt(far)})" if far else "")
                         + (" · новые даты" if s["new"] else ""))
        cur = self.classes.get(chat)
        return ("Ваши подписки:\n" + "\n".join(lines)
                + f"\nКласс мест: {self.CLASS_NAMES.get(cur, 'любой') if cur else 'любой'} (изменить: /class)")

    def _on_class(self, cq):
        msg = cq.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        pick = (cq.get("data") or "")[2:]
        ack = {"callback_query_id": cq.get("id")}
        if chat is None or not self._allowed(chat) or pick not in dict(self.CLASS_CHOICES):
            ack["text"] = "Кнопка не распознана"
            self.api("answerCallbackQuery", ack)
            return
        self.set_class(chat, pick)
        print(f"класс: чат {chat} → {pick}", flush=True)
        ack["text"] = "Готово: " + dict(self.CLASS_CHOICES)[pick].lower()
        self.api("answerCallbackQuery", ack)
        if msg.get("message_id"):
            t_, kb_ = self._class_text(chat)
            try:
                self.api("editMessageText", {"chat_id": chat, "message_id": msg["message_id"],
                                             "text": t_, "reply_markup": kb_})
            except Exception as e:
                print(f"✗ класс: сообщение не обновлено: {type(e).__name__}", flush=True)

    def _on_button(self, cq):
        data = cq.get("data") or ""
        msg = cq.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        try:
            kind, dep, arv, d = data.split("|")
            date.fromisoformat(d)
            if kind != "d" or chat is None:
                raise ValueError
        except ValueError:
            self.api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "Кнопка не распознана"})
            return
        self.set_mute(chat, dep, arv, d)
        label = f"{self.names.get(dep, dep)} → {self.names.get(arv, arv)}, {d[8:10]}.{d[5:7]}"
        print(f"кнопка: чат {chat} снял {label}", flush=True)
        self.api("answerCallbackQuery", {"callback_query_id": cq.get("id"),
                                         "text": f"Готово: {label} снято"})
        if msg.get("message_id") and msg.get("text"):     # убрать кнопку, оставить текст
            try:
                self.api("editMessageText", {"chat_id": chat, "message_id": msg["message_id"],
                                             "text": msg["text"] + f"\n\nПодписка на эту дату снята ({label}). "
                                                                   "Вернуть: /resume",
                                             "disable_web_page_preview": True})
            except Exception as e:
                print(f"✗ сообщение не обновлено: {type(e).__name__}", flush=True)


class Listener(threading.Thread):
    """Слушает сообщения и кнопки (getUpdates, long polling) и передаёт их охотнику."""

    def __init__(self, hunter, token):
        super().__init__(daemon=True)
        self.hunter, self.token, self.stopped, self.offset = hunter, token, False, None

    def run(self):
        errs = 0
        while not self.stopped:
            try:
                body = {"timeout": 25, "allowed_updates": ["message", "callback_query", "pre_checkout_query"]}
                if self.offset:
                    body["offset"] = self.offset
                t0 = time.time()
                res = tg(self.token, "getUpdates", body, timeout=40).get("result", [])
                errs = 0
                if not res and time.time() - t0 < 1:      # долгий опрос не держится — не крутиться вхолостую
                    time.sleep(2)
            except Exception as e:
                errs += 1
                if errs in (1, 10):
                    print(f"✗ getUpdates: {type(e).__name__} {getattr(e, 'code', '')}", flush=True)
                time.sleep(min(5 * errs, 60))
                continue
            for u in res:
                self.offset = u["update_id"] + 1
                try:
                    self.hunter.handle_update(u)
                except Exception as e:       # один плохой апдейт не должен убить слушателя
                    print(f"✗ обработка обновления: {type(e).__name__} {e}", flush=True)
