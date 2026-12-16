"""Наблюдателят (docs/HL_TASK2_2026-12-02.md, раздели 3, 5 и 5а) — без ключ, извън нашите сървъри.

Работи в GitHub Actions на хранилището ema21-watch: всеки пуск (на 5 мин.) проверява сметката всяка минута, докато
трае. Ползва само публичния `info` API на Hyperliquid и само стандартната библиотека на Python.

При отклонение пише в Telegram. При пробив в сигурността или загуба −20% за ден слага флага „СТОП“ (файл STOP в
хранилището) — подписвачът го чете и спира новите покупки. По този канал търговията НЕ може да се пусне.

Настройки (променливи на средата, от тайните и променливите на хранилището):
  NETWORK (testnet | mainnet), ACCOUNT, OUR_AGENT, COINS (със запетаи), MAX_LEVERAGE, CLOID_PREFIX,
  TG_BOT_TOKEN, TG_CHAT_ID, GITHUB_TOKEN, GITHUB_REPOSITORY, PAPER_TOKEN, PAPER_REPO, STATE_FILE.
"""
from __future__ import annotations

import base64
import calendar
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request

URLS = {"testnet": "https://api.hyperliquid-testnet.xyz/info", "mainnet": "https://api.hyperliquid.xyz/info"}
DAY_MS = 86_400_000
ALIVE_MAX_SEC = 600          # ботът или подписвачът не са „живи“ над 10 мин. → аларма
START_MAX_SEC = 2700         # ботът „стартира“ (зарежда историята, обикновено ~28 мин.) над 45 мин. → аларма
NO_STOP_CHECKS = 2           # позиция без стоп в толкова поредни проверки → „СТОП“ (покупката и стопът са в една заявка)
REPEAT_SEC = 3600            # еднаква аларма — най-много веднъж на час
LOSS_ALERTS = (0.05, 0.10)   # само аларма
LOSS_STOP = 0.20             # „СТОП“
DD10_ALERT = 0.20            # −20% за 10 дни от върха — само аларма
MAX_OPEN_ORDERS = 60         # повече отворени поръчки → аларма (ботът няма чакащи лимити в борсата)
LABEL = "[НАБЛЮДАТЕЛ]"
# Мрежовите грешки: urllib НЕ обвива в URLError прекъсване при чакане или четене на отговора (RemoteDisconnected,
# ConnectionResetError, IncompleteRead). URLError и TimeoutError са OSError.
NET_ERRORS = (OSError, http.client.HTTPException)
# Кодовете за публичния дневник (HL_TASK2, раздел 5б, т. 4): „АЛАРМА <код>“ — без суми, адреси и текст.
CODES = {"ledger": "пари", "in": "вноска", "lev": "ливъридж", "orders": "поръчки", "dd10": "спад10",
         "alive-none": "жив", "down": "сървър", "start": "старт", "api": "връзка", "agents": "агенти"}
WARN = "⚠️ "                 # съобщенията, които искат внимание; информационните са без знак


def bg_time(ts: float) -> str:
    """Час по българско време (EET/EEST: +3 ч. от последната неделя на март до последната неделя на октомври,
    01:00 UTC; иначе +2 ч.) — без tzdata, само стандартната библиотека."""
    t = time.gmtime(ts)

    def last_sunday(month: int) -> float:
        d = 31
        while time.gmtime(calendar.timegm((t.tm_year, month, d, 1, 0, 0))).tm_wday != 6:
            d -= 1
        return calendar.timegm((t.tm_year, month, d, 1, 0, 0))

    off = 3 if last_sunday(3) <= ts < last_sunday(10) else 2
    return time.strftime("%d.%m, %H:%M", time.gmtime(ts + off * 3600))


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def http_json(url: str, body: dict | None = None, headers: dict | None = None, method: str | None = None,
              timeout: float = 15.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


class Hl:
    def __init__(self, network: str, post=None):
        self.url = URLS[network]
        self.post = post or (lambda body: http_json(self.url, body))

    def q(self, t: str, user: str | None = None, **kw):
        body = {"type": t, **kw}
        if user:
            body["user"] = user
        return self.post(body)


def spot_usdc(spot: dict) -> float:
    for b in (spot or {}).get("balances", []):
        if b.get("coin") == "USDC":
            return float(b.get("total") or 0)
    return 0.0


def unnamed_agent(web: dict, now_ms: int) -> str | None:
    """Агентът БЕЗ име (напр. този, който сайтът app.hyperliquid.xyz създава при „Enable trading“). Той не е в extraAgents,
    а само в webData2.agentAddress — затова на 16.12.2026 не беше видян. KeyError — борсата вече не дава полето."""
    a = str(web["agentAddress"] or "").lower()
    until = web.get("agentValidUntil")
    if not a or int(a, 16) == 0 or (until is not None and int(until) < now_ms):
        return None
    return a


def flow(e: dict, acc: str) -> float | None:
    """+ вноска, − теглене, 0 вътрешно, None — непознато (като signer/ledger.py)."""
    d = e.get("delta") or {}
    t = d.get("type")
    acc = acc.lower()

    def amt():
        for k in ("usdc", "usdcValue", "amount"):
            if d.get(k) not in (None, ""):
                return abs(float(d[k]))
        return 0.0
    if t == "accountClassTransfer":
        return 0.0
    if t == "deposit":
        return amt()
    if t == "withdraw":
        return -amt()
    if t in ("send", "spotTransfer", "internalTransfer", "subAccountTransfer"):
        dest, user = str(d.get("destination") or "").lower(), str(d.get("user") or "").lower()
        if dest == acc and user != acc:
            return amt()
        if user == acc and dest != acc:
            return -amt()
        return 0.0
    if t == "vaultDeposit":
        return -amt()
    if t == "vaultWithdraw":
        return amt()
    return None


class State:
    """Малка памет между пусковете (кешът на GitHub Actions; ако я няма — най-много повторна аларма)."""

    def __init__(self, path: str):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                self.d = json.load(f)
        except (OSError, ValueError):
            self.d = {}

    def save(self) -> None:
        if self.path:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.d, f)


class Watch:
    def __init__(self, hl: Hl, cfg: dict, state: State, send, write_stop, read_alive, clock=time.time):
        self.hl, self.cfg, self.st = hl, cfg, state
        self.send, self.write_stop, self.read_alive, self.clock = send, write_stop, read_alive, clock
        self.acc = cfg["account"]
        self.unified: bool | None = None   # режимът на сметката; чете се при всеки пуск (~25 мин.)
        self.codes: list[str] = []   # алармите от текущата проверка — само кодовете, за публичния дневник

    # ------------------------------------------------------------ помощни
    def alarm(self, key: str, text: str) -> None:
        now = self.clock()
        last = self.st.d.setdefault("told", {}).get(key, 0)
        if now - last >= REPEAT_SEC:
            self.st.d["told"][key] = now
            self.codes.append(CODES.get(key.split(":")[0], key.split(":")[0]))
            self.send(f"{WARN}{LABEL} {text}")

    def equity(self, perp: dict, spot: dict) -> float:
        """В unifiedAccount USDC в спота вече включва позициите; accountValue е част от него (не се събират)."""
        if self.unified is None:
            self.unified = self.hl.q("userAbstraction", self.acc) in ("unifiedAccount", "portfolioMargin")
        return spot_usdc(spot) + (0.0 if self.unified else
                                  float((perp.get("marginSummary") or {}).get("accountValue") or 0))

    def summary(self, perp: dict, spot: dict, orders: list) -> str:
        eq = self.equity(perp, spot)
        pos = [f"{p['position']['coin']} {p['position']['szi']} (вход {p['position'].get('entryPx')}, "
               f"{float(p['position'].get('returnOnEquity') or 0):+.1%})" for p in perp.get("assetPositions", [])
               if float(p["position"]["szi"]) != 0]
        fills = self.hl.q("userFillsByTime", self.acc, startTime=int(self.clock() * 1000) - DAY_MS) or []
        return (f"Капитал {eq:.2f} $. Позиции: {'; '.join(pos) or 'няма'}. Отворени поръчки: {len(orders)}. "
                f"Сделки за 24 ч: {len(fills)}.")

    def stop(self, reason: str, security: bool, perp: dict, spot: dict, orders: list) -> None:
        if self.st.d.get("stop_reason") == reason and self.clock() - self.st.d.get("stop_t", 0) < REPEAT_SEC:
            return
        fid = f"{int(self.clock())}"
        self.write_stop({"id": fid, "reason": reason, "t": int(self.clock()), "security": security})
        self.st.d.update(stop_reason=reason, stop_t=self.clock())
        self.codes.append("СТОП-сигурност" if security else "СТОП-загуба")
        first = "ПЪРВО: отвори Hyperliquid с Ledger (запазената отметка) и премахни агента — до 10 минути. " \
            if security else ""
        self.send(f"{WARN}{LABEL} СТОП: {reason}. {first}Подписвачът спира новите покупки; позициите остават със "
                  f"стоповете си. {self.summary(perp, spot, orders)} Пускането — само ръчно (/pusni и код), след "
                  f"анализ в чата с Claude.")

    # ------------------------------------------------------------ една проверка
    def check(self) -> list[str]:
        cfg, acc = self.cfg, self.acc
        now_ms = int(self.clock() * 1000)
        perp = self.hl.q("clearinghouseState", acc) or {}
        spot = self.hl.q("spotClearinghouseState", acc) or {}
        orders = self.hl.q("frontendOpenOrders", acc) or []
        agents = [a.get("address", "").lower() for a in (self.hl.q("extraAgents", acc) or [])]
        try:
            agents += [a for a in [unnamed_agent(self.hl.q("webData2", acc), now_ms)] if a]
            self.st.d["agent_fail"] = 0
        except (*NET_ERRORS, KeyError, TypeError, ValueError):  # другите проверки продължават
            self.st.d["agent_fail"] = self.st.d.get("agent_fail", 0) + 1
            if self.st.d["agent_fail"] >= 5:
                self.alarm("agents", "АЛАРМА: не мога да проверя за агент без име (Hyperliquid не дава данните)")
        sec: list[str] = []
        # 1. агентите
        ours = cfg.get("our_agent", "").lower()
        strange = [a for a in agents if a != ours]
        if strange:
            sec.append("непознат агент: " + ", ".join(strange))
        # 2. чужди поръчки и сделки (без нашия cloid)
        pre = cfg["cloid_prefix"].lower()
        for o in orders:
            if not str(o.get("cloid") or "").lower().startswith(pre):
                sec.append(f"чужда поръчка {o.get('coin')} #{o.get('oid')}")
        since = int(self.st.d.get("fills_ms", now_ms - 10 * 60_000))
        for f in self.hl.q("userFillsByTime", acc, startTime=since) or []:
            since = max(since, int(f.get("time", 0)) + 1)
            if not str(f.get("cloid") or "").lower().startswith(pre) and "Liquidat" not in str(f.get("dir", "")):
                sec.append(f"чужда сделка {f.get('coin')} {f.get('side')} {f.get('sz')}")
        self.st.d["fills_ms"] = since
        # 3. изходящи движения на пари
        lsince = int(self.st.d.get("ledger_ms", now_ms - 10 * 60_000))
        for e in self.hl.q("userNonFundingLedgerUpdates", acc, startTime=lsince) or []:
            lsince = max(lsince, int(e.get("time", 0)) + 1)
            f = flow(e, acc)
            d = e.get("delta") or {}
            if f is None:
                self.alarm(f"ledger:{e.get('hash')}", f"непознато движение на пари: {d.get('type')}")
            elif f < 0:
                sec.append(f"изходящо движение {d.get('type')} {abs(f):.2f} $ към {d.get('destination')}")
            elif f > 0:
                self.alarm(f"in:{e.get('hash')}", f"вноска +{f:.2f} $ от {d.get('user')}")
        self.st.d["ledger_ms"] = lsince
        # 4. позиции: монета, къса, стоп, сбор над капитала × max_leverage; ливъриджът — само аларма
        coins = set(cfg["coins"])
        eq = self.equity(perp, spot)
        lev_max = float(cfg["max_leverage"])
        cost = upnl = 0.0
        no_stop = self.st.d.setdefault("no_stop", {})
        seen_ns = set()
        for ap in perp.get("assetPositions", []):
            p = ap["position"]
            szi = float(p["szi"])
            if szi == 0:
                continue
            c = p["coin"]
            entry = abs(szi) * float(p.get("entryPx") or 0)
            cost += entry
            upnl += (abs(float(p.get("positionValue") or 0)) - entry) * (1 if szi > 0 else -1)
            if c not in coins:
                sec.append(f"позиция извън списъка: {c}")
            if szi < 0:
                sec.append(f"къса позиция: {c}")
            lev = float((p.get("leverage") or {}).get("value") or 1)
            if lev > lev_max:
                self.alarm(f"lev:{c}", f"ливъридж {lev:g}× в {c} над max_leverage {lev_max:g} (само аларма)")
            cover = sum(float(o["sz"]) for o in orders if o.get("coin") == c and o.get("isTrigger")
                        and o.get("reduceOnly") and o.get("side") == "A")
            if szi > 0 and cover + 1e-12 < szi:
                seen_ns.add(c)
                no_stop[c] = no_stop.get(c, 0) + 1
                if no_stop[c] >= NO_STOP_CHECKS:
                    sec.append(f"позиция без стоп: {c}")
        for c in list(no_stop):
            if c not in seen_ns:
                del no_stop[c]
        # по цената на входа и капитала без непродадения резултат: при ливъридж спадът сам вдига позиции/капитал
        base = eq - upnl
        if cost > base * lev_max * (1.005 if lev_max <= 1 else 1.05) and cost > 0:
            sec.append(f"позиции {cost:.2f} $ над капитала {base:.2f} $ × {lev_max:g}")
        if len(orders) > MAX_OPEN_ORDERS:
            self.alarm("orders", f"отворени поръчки: {len(orders)} (над {MAX_OPEN_ORDERS})")
        if sec:
            self.stop("; ".join(dict.fromkeys(sec))[:900], True, perp, spot, orders)
            return sec
        # 5. загуби (капиталът в 00:00 UTC; без вноските и тегленията; с отворените позиции)
        day = now_ms // DAY_MS
        if self.st.d.get("day") != day or "day_eq" not in self.st.d:
            self.st.d.update(day=day, day_eq=self.day_start(eq, day), day_told=[])
        flows = sum(f for e in self.hl.q("userNonFundingLedgerUpdates", acc, startTime=day * DAY_MS) or []
                    if (f := flow(e, acc)) is not None)
        d0 = float(self.st.d["day_eq"] or 0)
        loss = max(0.0, 1 - (eq - flows) / d0) if d0 > 0 else 0.0
        if loss >= LOSS_STOP:
            self.stop(f"загуба {loss:.1%} за деня", False, perp, spot, orders)
            return [f"загуба {loss:.1%}"]
        for a in LOSS_ALERTS:
            if loss >= a and a not in self.st.d["day_told"]:
                self.st.d["day_told"].append(a)
                self.codes.append("загуба")
                self.send(f"{WARN}{LABEL} АЛАРМА: загуба {loss:.1%} за деня (праг {a:.0%}) — само аларма. "
                          f"{self.summary(perp, spot, orders)}")
        peak = self.peak10(eq)
        if peak > 0 and 1 - eq / peak >= DD10_ALERT:
            self.alarm("dd10", f"АЛАРМА: −{1 - eq / peak:.1%} от върха за 10 дни ({peak:.2f} $ → {eq:.2f} $) — "
                               f"само аларма")
        # 6. „жив ли е“ ботът и подписвачът; буря
        self.alive(perp)
        return []

    def day_start(self, eq: float, day: int) -> float:
        """Капиталът в 00:00 UTC — от историята на сметката (portfolio), иначе сегашният."""
        try:
            for name, data in self.hl.q("portfolio", self.acc) or []:
                if name == "week":
                    pts = [(int(t), float(v)) for t, v in data.get("accountValueHistory", [])]
                    before = [v for t, v in pts if t <= day * DAY_MS]
                    if before:
                        return before[-1]
        except (TypeError, ValueError, KeyError):
            pass
        return eq

    def peak10(self, eq: float) -> float:
        try:
            for name, data in self.hl.q("portfolio", self.acc) or []:
                if name == "month":
                    t0 = int(self.clock() * 1000) - 10 * DAY_MS
                    vals = [float(v) for t, v in data.get("accountValueHistory", []) if int(t) >= t0]
                    return max(vals + [eq])
        except (TypeError, ValueError, KeyError):
            pass
        return eq

    def alive(self, perp: dict) -> None:
        a = self.read_alive()
        now = self.clock()
        if a is None:
            self.alarm("alive-none", "АЛАРМА: няма знак „жив съм“ от бота (alive.json не се чете)")
            return
        age = now - float(a.get("t") or 0)
        sig = a.get("signer_ok_age")
        down = []
        if age > ALIVE_MAX_SEC:  # ботът мълчи — за подписвача тогава няма данни (научаваме го от знака на бота)
            down.append(f"ботът мълчи {age / 60:.0f} мин; за подписвача няма данни (ботът мълчи)")
        elif a.get("starting"):  # планиран рестарт: ботът зарежда историята и казва „стартирам“ всяка минута
            took = now - float(a.get("start_t") or now)
            if took > START_MAX_SEC:
                self.st.d["alive_bad"] = True
                self.alarm("start", f"АЛАРМА: стартът на бота трае {took / 60:.0f} мин (обикновено ~28). "
                                    f"Стоповете на борсата пазят позициите.")
            return  # по време на старта бурята и подписвачът не се четат от знака
        elif sig is None or float(sig) + age > ALIVE_MAX_SEC:
            down.append("подписвачът не отговаря" + (f" {(float(sig) + age) / 60:.0f} мин" if sig is not None else ""))
        if age <= ALIVE_MAX_SEC:  # режим СТОП на подписвача (по знака на бота) — второ, независимо известие
            stopped = bool(a.get("signer_stopped"))
            if stopped and not self.st.d.get("sig_stopped"):
                self.codes.append("стоп-подписвач")
                self.send(f"{WARN}{LABEL} подписвачът е в режим СТОП — нови покупки няма (причината — в съобщението "
                          f"на подписвача). Пускане — само ръчно (/pusni и код).")
            elif not stopped and self.st.d.get("sig_stopped"):
                self.send(f"{LABEL} ✅ подписвачът е пуснат отново")
            self.st.d["sig_stopped"] = stopped
        if not down and self.st.d.get("alive_bad"):
            self.st.d["alive_bad"] = False
            self.send(f"{LABEL} ✅ ботът и подписвачът отново са живи")
        if down:
            self.st.d["alive_bad"] = True
            weak = [f"{p['position']['coin']} {float(p['position'].get('returnOnEquity') or 0):+.1%}"
                    for p in perp.get("assetPositions", []) if float(p["position"]["szi"]) > 0
                    and float(p["position"].get("returnOnEquity") or 0) <= -0.30]
            self.alarm("down", f"АЛАРМА „сървърът е паднал“: {', '.join(down)}. Стоповете на борсата пазят "
                               f"позициите. Под −30%: {', '.join(weak) or 'няма'}. Решението е твое (аварийна "
                               f"процедура 2).")
        st = a.get("storm_until")
        active = bool(st) and float(st) > now
        if active and not self.st.d.get("storm_active"):
            self.send(f"{LABEL} буря: нови покупки няма до {bg_time(float(st))} българско време "
                      f"(ако бурята продължи — и по-късно)")
        elif self.st.d.get("storm_active") and not active:
            self.send(f"{LABEL} ✅ бурята свърши: новите покупки тръгват отново")
        self.st.d["storm_active"] = active


# ---------------------------------------------------------------- връзките (GitHub, Telegram)
def gh_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def public_reason(d: dict) -> str:
    """Причината във флага STOP (публичен файл): само видът; подробностите — в Telegram."""
    kind = "пробив в сигурността" if d.get("security") else "загуба за деня ≥ 20%"
    return f"{kind} (подробностите — в съобщението на наблюдателя)"


def make_write_stop(repo: str, token: str):
    def write(d: dict) -> None:
        url = f"https://api.github.com/repos/{repo}/contents/STOP"
        sha = None
        try:
            sha = (http_json(url, headers=gh_headers(token)) or {}).get("sha")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        pub = {"id": d["id"], "t": d["t"], "reason": public_reason(d)}   # хранилището е публично
        body = {"message": "СТОП",
                "content": base64.b64encode(json.dumps(pub, ensure_ascii=False).encode()).decode()}
        if sha:
            body["sha"] = sha
        http_json(url, body, gh_headers(token), method="PUT")
    return write


def make_read_alive(repo: str, token: str):
    def read() -> dict | None:
        if not repo or not token:
            return None
        url = f"https://api.github.com/repos/{repo}/contents/alive.json?ref=alive"
        try:
            d = http_json(url, headers=gh_headers(token))
            return json.loads(base64.b64decode(d["content"]).decode())
        except (*NET_ERRORS, KeyError, ValueError, TypeError):
            return None
    return read


def make_send(token: str, chat: str):
    def send(text: str) -> None:   # текстът — само в Telegram; в дневника пише main() (само „ОК“ / „АЛАРМА <код>“)
        if token and chat:
            try:
                http_json(f"https://api.telegram.org/bot{token}/sendMessage", {"chat_id": chat, "text": text[:4000]})
            except (*NET_ERRORS, ValueError):
                print("telegram: не се изпрати", flush=True)
    return send


def main(argv: list[str]) -> int:
    loop_sec = int(argv[1]) if len(argv) > 1 else 0
    cfg = {"account": env("ACCOUNT"), "our_agent": env("OUR_AGENT"), "cloid_prefix": env("CLOID_PREFIX", "0xe21a"),
           "coins": [c.strip() for c in env("COINS").split(",") if c.strip()],
           "max_leverage": env("MAX_LEVERAGE", "1")}
    if not cfg["account"] or not cfg["coins"]:
        print("липсват ACCOUNT или COINS", flush=True)
        return 2
    state = State(env("STATE_FILE", "state/watch.json"))
    # Дневникът на пусканията е публичен: в него е само „ОК“ / „АЛАРМА“ — без суми, позиции и подробности.
    send = make_send(env("TG_BOT_TOKEN"), env("TG_CHAT_ID"))
    w = Watch(Hl(env("NETWORK", "testnet")), cfg, state, send,
              make_write_stop(env("GITHUB_REPOSITORY"), env("GITHUB_TOKEN")),
              make_read_alive(env("PAPER_REPO"), env("PAPER_TOKEN")))
    end = time.time() + loop_sec
    fails = 0
    while True:
        w.codes = []
        try:
            out = w.check()
            fails = 0
            if not out and not w.codes:
                print(time.strftime("%H:%M:%S"), "ОК", flush=True)
        except Exception as e:  # noqa: BLE001 — наблюдателят не бива да пада; в дневника — само видът на грешката
            fails += 1
            net = isinstance(e, NET_ERRORS)
            print(time.strftime("%H:%M:%S"), "няма връзка" if net else f"грешка {type(e).__name__}", flush=True)
            if fails >= 5:
                w.alarm("api", "АЛАРМА: Hyperliquid не отговаря на наблюдателя" if net else
                        f"АЛАРМА: наблюдателят не успява да провери сметката ({type(e).__name__})")
        if w.codes:
            print(time.strftime("%H:%M:%S"), "АЛАРМА", ",".join(dict.fromkeys(w.codes)), flush=True)
        state.save()
        if time.time() + 60 > end:
            break
        time.sleep(60)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
