"""
Paper-trading bot with a phone dashboard.

- Strategy: moving-average crossover on 1-minute candles (fast SMA crosses slow SMA).
- Money: PAPER ONLY (fake balance). No exchange keys are used or needed.
- Prices: Binance public API (no key). Falls back to simulated prices if unreachable.
- Controls: pause / resume / stop from the dashboard (the PWA in ./static).
- Standard library only: no pip installs required.

Run:  python3 bot.py   (single file: dashboard is embedded)
"""
import hmac
import json
import os
import random
import secrets
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).parent
STATIC = BASE / "static"
STATE_FILE = BASE / "state.json"
TOKEN_FILE = BASE / "dashboard_token.txt"

CFG = {
    "symbol": os.getenv("SYMBOL", "BTCUSDT"),
    "interval": "1m",
    "fast": int(os.getenv("FAST", "9")),
    "slow": int(os.getenv("SLOW", "21")),
    "start_balance": float(os.getenv("START_BALANCE", "1000")),
    "risk_fraction": float(os.getenv("RISK_FRACTION", "0.25")),  # share of equity per trade
    "daily_loss_cap": float(os.getenv("DAILY_LOSS_CAP", "0.05")),  # 5% loss in a day -> auto stop
    "fee": 0.001,  # 0.1% per trade, similar to typical exchange fees
    "poll_seconds": int(os.getenv("POLL_SECONDS", "15")),
    "port": int(os.getenv("PORT", "8080")),
    "simulate": os.getenv("SIMULATE", "0") == "1",
}

LOCK = threading.Lock()


# ---------- dashboard password ----------
def load_token():
    env = os.getenv("DASH_TOKEN", "").strip()
    if env:
        return env
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    tok = secrets.token_urlsafe(12)
    TOKEN_FILE.write_text(tok)
    return tok


TOKEN = load_token()


# ---------- state ----------
def today():
    return time.strftime("%Y-%m-%d", time.gmtime())


def fresh_state():
    return {
        "balance": CFG["start_balance"],  # USDT cash
        "qty": 0.0,  # coin held
        "entry": 0.0,
        "paused": False,
        "price": 0.0,
        "fast": 0.0,
        "slow": 0.0,
        "day": today(),
        "day_start_equity": CFG["start_balance"],
        "start_balance": CFG["start_balance"],
        "trades": [],
        "log": [],
        "source": "starting",
        "updated": 0,
    }


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return fresh_state()


S = load_state()


def save_state():
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(S))
    tmp.replace(STATE_FILE)


def log(msg):
    line = f"{time.strftime('%H:%M:%S', time.gmtime())} {msg}"
    print(line, flush=True)
    S["log"] = (S["log"] + [line])[-60:]


# ---------- prices ----------
_sim = [30000.0 + random.random() * 100 for _ in range(60)]


def sim_closes():
    # random walk with gentle waves so crossovers actually happen in tests
    for _ in range(3):
        last = _sim[-1]
        wave = 8 * (1 if int(time.time() / 90) % 2 == 0 else -1)
        _sim.append(max(1.0, last + wave + random.gauss(0, 12)))
    del _sim[:-120]
    return list(_sim)


def real_closes():
    last_err = None
    for host in ("data-api.binance.vision", "api.binance.com"):
        url = (
            f"https://{host}/api/v3/klines?symbol="
            f"{CFG['symbol']}&interval={CFG['interval']}&limit=100"
        )
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                data = json.loads(r.read())
            return [float(k[4]) for k in data]  # index 4 = close price
        except Exception as e:
            last_err = e
    raise last_err


def get_closes():
    if CFG["simulate"]:
        return sim_closes(), "simulated"
    try:
        return real_closes(), "binance"
    except Exception as e:
        log(f"price feed error ({e.__class__.__name__}); using simulated prices")
        return sim_closes(), "simulated (feed down)"


def sma(values, n):
    return sum(values[-n:]) / n


# ---------- paper broker ----------
def equity(price):
    return S["balance"] + S["qty"] * price


def buy(price):
    spend = equity(price) * CFG["risk_fraction"]
    spend = min(spend, S["balance"])
    if spend < 10:
        return
    qty = spend * (1 - CFG["fee"]) / price
    S["balance"] -= spend
    S["qty"] += qty
    S["entry"] = price
    S["trades"] = (S["trades"] + [{"t": int(time.time()), "side": "BUY", "price": price, "qty": qty, "pnl": None}])[-50:]
    log(f"BUY  {qty:.6f} @ {price:.2f}")


def sell(price, reason="signal"):
    if S["qty"] <= 0:
        return
    proceeds = S["qty"] * price * (1 - CFG["fee"])
    pnl = proceeds - S["qty"] * S["entry"]
    S["trades"] = (S["trades"] + [{"t": int(time.time()), "side": "SELL", "price": price, "qty": S["qty"], "pnl": round(pnl, 2)}])[-50:]
    log(f"SELL {S['qty']:.6f} @ {price:.2f} ({reason}) pnl {pnl:+.2f}")
    S["balance"] += proceeds
    S["qty"] = 0.0
    S["entry"] = 0.0


# ---------- strategy loop ----------
def tick():
    closes, source = get_closes()
    price = closes[-1]
    done = closes[:-1]  # signals use finished candles only (last one is still forming)
    if len(done) < CFG["slow"] + 2:
        return
    f_now, s_now = sma(done, CFG["fast"]), sma(done, CFG["slow"])
    f_prev, s_prev = sma(done[:-1], CFG["fast"]), sma(done[:-1], CFG["slow"])

    with LOCK:
        S.update(price=price, fast=f_now, slow=s_now, source=source, updated=int(time.time()))

        if S["day"] != today():
            S["day"] = today()
            S["day_start_equity"] = equity(price)
            log("new day: daily loss counter reset")

        # risk limit: daily loss cap
        if not S["paused"] and equity(price) <= S["day_start_equity"] * (1 - CFG["daily_loss_cap"]):
            sell(price, "daily loss cap")
            S["paused"] = True
            log("DAILY LOSS CAP HIT: bot paused")

        if not S["paused"]:
            if f_prev <= s_prev and f_now > s_now and S["qty"] == 0:
                buy(price)
            elif f_prev >= s_prev and f_now < s_now and S["qty"] > 0:
                sell(price)
        save_state()


def loop():
    log(f"bot started: {CFG['symbol']} PAPER mode, SMA {CFG['fast']}/{CFG['slow']}")
    while True:
        try:
            tick()
        except Exception as e:
            with LOCK:
                log(f"error: {e!r}")
        time.sleep(CFG["poll_seconds"])


# ---------- embedded dashboard files (so this is one single file) ----------
import base64
_RAW = {
    '/': ('text/html; charset=utf-8', """
PCFkb2N0eXBlIGh0bWw+CjxodG1sIGxhbmc9ImVuIj4KPGhlYWQ+CjxtZXRhIGNoYXJzZXQ9InV0Zi04Ij4KPG1ldGEgbmFt
ZT0idmlld3BvcnQiIGNvbnRlbnQ9IndpZHRoPWRldmljZS13aWR0aCwgaW5pdGlhbC1zY2FsZT0xLCB2aWV3cG9ydC1maXQ9
Y292ZXIiPgo8bWV0YSBuYW1lPSJhcHBsZS1tb2JpbGUtd2ViLWFwcC1jYXBhYmxlIiBjb250ZW50PSJ5ZXMiPgo8bWV0YSBu
YW1lPSJtb2JpbGUtd2ViLWFwcC1jYXBhYmxlIiBjb250ZW50PSJ5ZXMiPgo8bWV0YSBuYW1lPSJhcHBsZS1tb2JpbGUtd2Vi
LWFwcC10aXRsZSIgY29udGVudD0iVHJhZGluZyBCb3QiPgo8bWV0YSBuYW1lPSJhcHBsZS1tb2JpbGUtd2ViLWFwcC1zdGF0
dXMtYmFyLXN0eWxlIiBjb250ZW50PSJibGFjay10cmFuc2x1Y2VudCI+CjxtZXRhIG5hbWU9InRoZW1lLWNvbG9yIiBjb250
ZW50PSIjMGYxMTE1Ij4KPGxpbmsgcmVsPSJtYW5pZmVzdCIgaHJlZj0iL21hbmlmZXN0LndlYm1hbmlmZXN0Ij4KPGxpbmsg
cmVsPSJhcHBsZS10b3VjaC1pY29uIiBocmVmPSIvaWNvbi0xODAucG5nIj4KPHRpdGxlPlRyYWRpbmcgQm90PC90aXRsZT4K
PHN0eWxlPgogIDpyb290ey0tYmc6IzBmMTExNTstLWNhcmQ6IzE4MWIyMjstLWxpbmU6IzI2MmEzMzstLXRleHQ6I2U4ZWFl
ZDstLW11dGU6IzhiOTE5YzstLXVwOiMyZmJmNzE7LS1kb3duOiNlZjUzNTA7LS13YXJuOiNmNWE2MjM7LS1hY2NlbnQ6IzRj
OGRmZn0KICAqe2JveC1zaXppbmc6Ym9yZGVyLWJveH0KICBib2R5e21hcmdpbjowO2JhY2tncm91bmQ6dmFyKC0tYmcpO2Nv
bG9yOnZhcigtLXRleHQpO2ZvbnQ6MTZweC8xLjQgLWFwcGxlLXN5c3RlbSxzeXN0ZW0tdWksc2Fucy1zZXJpZjsKICAgIHBh
ZGRpbmc6bWF4KDE2cHgsZW52KHNhZmUtYXJlYS1pbnNldC10b3ApKSAxNnB4IG1heCgyNHB4LGVudihzYWZlLWFyZWEtaW5z
ZXQtYm90dG9tKSk7bWF4LXdpZHRoOjUyMHB4O21hcmdpbi1pbmxpbmU6YXV0b30KICBoMXtmb250LXNpemU6MThweDttYXJn
aW46MCAwIDEycHg7ZGlzcGxheTpmbGV4O2p1c3RpZnktY29udGVudDpzcGFjZS1iZXR3ZWVuO2FsaWduLWl0ZW1zOmNlbnRl
cn0KICAucGlsbHtmb250LXNpemU6MTJweDtwYWRkaW5nOjNweCAxMHB4O2JvcmRlci1yYWRpdXM6OTlweDtib3JkZXI6MXB4
IHNvbGlkIHZhcigtLWxpbmUpO2NvbG9yOnZhcigtLW11dGUpfQogIC5waWxsLnJ1bntjb2xvcjp2YXIoLS11cCk7Ym9yZGVy
LWNvbG9yOnZhcigtLXVwKX0gLnBpbGwucGF1c2V7Y29sb3I6dmFyKC0td2Fybik7Ym9yZGVyLWNvbG9yOnZhcigtLXdhcm4p
fQogIC5jYXJke2JhY2tncm91bmQ6dmFyKC0tY2FyZCk7Ym9yZGVyOjFweCBzb2xpZCB2YXIoLS1saW5lKTtib3JkZXItcmFk
aXVzOjE0cHg7cGFkZGluZzoxNHB4O21hcmdpbi1ib3R0b206MTJweH0KICAuYmlne2ZvbnQtc2l6ZTozMnB4O2ZvbnQtd2Vp
Z2h0OjcwMDtsZXR0ZXItc3BhY2luZzotLjVweH0KICAucm93e2Rpc3BsYXk6ZmxleDtqdXN0aWZ5LWNvbnRlbnQ6c3BhY2Ut
YmV0d2VlbjtwYWRkaW5nOjZweCAwO2JvcmRlci10b3A6MXB4IHNvbGlkIHZhcigtLWxpbmUpO2ZvbnQtc2l6ZToxNHB4fQog
IC5yb3c6Zmlyc3Qtb2YtdHlwZXtib3JkZXItdG9wOjB9CiAgLm11dGV7Y29sb3I6dmFyKC0tbXV0ZSl9IC51cHtjb2xvcjp2
YXIoLS11cCl9IC5kb3due2NvbG9yOnZhcigtLWRvd24pfQogIC5idG5ze2Rpc3BsYXk6Z3JpZDtncmlkLXRlbXBsYXRlLWNv
bHVtbnM6MWZyIDFmcjtnYXA6MTBweH0KICBidXR0b257Zm9udDppbmhlcml0O2ZvbnQtd2VpZ2h0OjYwMDtib3JkZXI6MDti
b3JkZXItcmFkaXVzOjEycHg7cGFkZGluZzoxNHB4O2NvbG9yOiNmZmY7YmFja2dyb3VuZDp2YXIoLS1hY2NlbnQpfQogIGJ1
dHRvbi5wYXVzZXtiYWNrZ3JvdW5kOiMzYTNmNGJ9IGJ1dHRvbi5zdG9we2JhY2tncm91bmQ6dmFyKC0tZG93bik7Z3JpZC1j
b2x1bW46MS8tMX0KICBidXR0b246YWN0aXZle29wYWNpdHk6Ljd9CiAgdGFibGV7d2lkdGg6MTAwJTtib3JkZXItY29sbGFw
c2U6Y29sbGFwc2U7Zm9udC1zaXplOjEzcHh9IHRkLHRoe3BhZGRpbmc6NnB4IDRweDt0ZXh0LWFsaWduOmxlZnR9IHRoe2Nv
bG9yOnZhcigtLW11dGUpO2ZvbnQtd2VpZ2h0OjUwMH0KICB0ZDpsYXN0LWNoaWxkLHRoOmxhc3QtY2hpbGR7dGV4dC1hbGln
bjpyaWdodH0KICBwcmV7bWFyZ2luOjA7Zm9udDoxMnB4LzEuNSB1aS1tb25vc3BhY2UsbW9ub3NwYWNlO2NvbG9yOnZhcigt
LW11dGUpO3doaXRlLXNwYWNlOnByZS13cmFwfQogIGlucHV0e3dpZHRoOjEwMCU7Zm9udDppbmhlcml0O3BhZGRpbmc6MTRw
eDtib3JkZXItcmFkaXVzOjEycHg7Ym9yZGVyOjFweCBzb2xpZCB2YXIoLS1saW5lKTtiYWNrZ3JvdW5kOnZhcigtLWJnKTtj
b2xvcjp2YXIoLS10ZXh0KTttYXJnaW46MTBweCAwfQogIC5iYW5uZXJ7Zm9udC1zaXplOjEycHg7Y29sb3I6dmFyKC0td2Fy
bik7dGV4dC1hbGlnbjpjZW50ZXI7bWFyZ2luLWJvdHRvbToxMnB4fQogICNsb2dpbntkaXNwbGF5Om5vbmV9ICNhcHB7ZGlz
cGxheTpub25lfQo8L3N0eWxlPgo8L2hlYWQ+Cjxib2R5PgoKPGRpdiBpZD0ibG9naW4iIGNsYXNzPSJjYXJkIj4KICA8aDE+
VHJhZGluZyBCb3Q8L2gxPgogIDxkaXYgY2xhc3M9Im11dGUiPkVudGVyIHRoZSBkYXNoYm9hcmQgcGFzc3dvcmQgc2hvd24g
d2hlbiB0aGUgYm90IHN0YXJ0ZWQuPC9kaXY+CiAgPGlucHV0IGlkPSJ0b2siIHR5cGU9InBhc3N3b3JkIiBwbGFjZWhvbGRl
cj0iUGFzc3dvcmQiIGF1dG9jb21wbGV0ZT0iY3VycmVudC1wYXNzd29yZCI+CiAgPGJ1dHRvbiBzdHlsZT0id2lkdGg6MTAw
JSIgb25jbGljaz0ic2F2ZVRvaygpIj5Db25uZWN0PC9idXR0b24+CiAgPGRpdiBpZD0iZXJyIiBjbGFzcz0iZG93biIgc3R5
bGU9Im1hcmdpbi10b3A6OHB4O2ZvbnQtc2l6ZToxNHB4Ij48L2Rpdj4KPC9kaXY+Cgo8ZGl2IGlkPSJhcHAiPgogIDxoMT48
c3BhbiBpZD0ic3ltIj5UcmFkaW5nIEJvdDwvc3Bhbj48c3BhbiBpZD0ic3RhdGUiIGNsYXNzPSJwaWxsIj7igKY8L3NwYW4+
PC9oMT4KICA8ZGl2IGNsYXNzPSJiYW5uZXIiPlBBUEVSIFRSQURJTkcgJm1pZGRvdDsgZmFrZSBtb25leSBvbmx5PC9kaXY+
CgogIDxkaXYgY2xhc3M9ImNhcmQiPgogICAgPGRpdiBjbGFzcz0ibXV0ZSIgc3R5bGU9ImZvbnQtc2l6ZToxM3B4Ij5BY2Nv
dW50IHZhbHVlPC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJiaWciIGlkPSJlcXVpdHkiPuKAkzwvZGl2PgogICAgPGRpdiBpZD0i
cG5sIiBzdHlsZT0iZm9udC1zaXplOjE1cHgiPuKAkzwvZGl2PgogIDwvZGl2PgoKICA8ZGl2IGNsYXNzPSJjYXJkIj4KICAg
IDxkaXYgY2xhc3M9InJvdyI+PHNwYW4gY2xhc3M9Im11dGUiPlByaWNlPC9zcGFuPjxzcGFuIGlkPSJwcmljZSI+4oCTPC9z
cGFuPjwvZGl2PgogICAgPGRpdiBjbGFzcz0icm93Ij48c3BhbiBjbGFzcz0ibXV0ZSI+RmFzdCAvIHNsb3cgYXZlcmFnZTwv
c3Bhbj48c3BhbiBpZD0iYXZncyI+4oCTPC9zcGFuPjwvZGl2PgogICAgPGRpdiBjbGFzcz0icm93Ij48c3BhbiBjbGFzcz0i
bXV0ZSI+UG9zaXRpb248L3NwYW4+PHNwYW4gaWQ9InBvcyI+4oCTPC9zcGFuPjwvZGl2PgogICAgPGRpdiBjbGFzcz0icm93
Ij48c3BhbiBjbGFzcz0ibXV0ZSI+VG9kYXk8L3NwYW4+PHNwYW4gaWQ9ImRheSI+4oCTPC9zcGFuPjwvZGl2PgogICAgPGRp
diBjbGFzcz0icm93Ij48c3BhbiBjbGFzcz0ibXV0ZSI+Q2FzaDwvc3Bhbj48c3BhbiBpZD0iY2FzaCI+4oCTPC9zcGFuPjwv
ZGl2PgogICAgPGRpdiBjbGFzcz0icm93Ij48c3BhbiBjbGFzcz0ibXV0ZSI+UHJpY2Ugc291cmNlPC9zcGFuPjxzcGFuIGlk
PSJzcmMiPuKAkzwvc3Bhbj48L2Rpdj4KICA8L2Rpdj4KCiAgPGRpdiBjbGFzcz0iY2FyZCBidG5zIj4KICAgIDxidXR0b24g
Y2xhc3M9InBhdXNlIiBpZD0idG9nZ2xlIiBvbmNsaWNrPSJ0b2dnbGUoKSI+UGF1c2U8L2J1dHRvbj4KICAgIDxidXR0b24g
b25jbGljaz0icmVmcmVzaCgpIj5SZWZyZXNoPC9idXR0b24+CiAgICA8YnV0dG9uIGNsYXNzPSJzdG9wIiBvbmNsaWNrPSJr
aWxsU3dpdGNoKCkiPlN0b3AgJmFtcDsgY2xvc2UgcG9zaXRpb248L2J1dHRvbj4KICA8L2Rpdj4KCiAgPGRpdiBjbGFzcz0i
Y2FyZCI+CiAgICA8ZGl2IGNsYXNzPSJtdXRlIiBzdHlsZT0iZm9udC1zaXplOjEzcHg7bWFyZ2luLWJvdHRvbTo2cHgiPlJl
Y2VudCB0cmFkZXM8L2Rpdj4KICAgIDx0YWJsZT48dGhlYWQ+PHRyPjx0aD5UaW1lPC90aD48dGg+U2lkZTwvdGg+PHRoPlBy
aWNlPC90aD48dGg+UC9MPC90aD48L3RyPjwvdGhlYWQ+PHRib2R5IGlkPSJ0cmFkZXMiPjwvdGJvZHk+PC90YWJsZT4KICA8
L2Rpdj4KCiAgPGRpdiBjbGFzcz0iY2FyZCI+PGRpdiBjbGFzcz0ibXV0ZSIgc3R5bGU9ImZvbnQtc2l6ZToxM3B4O21hcmdp
bi1ib3R0b206NnB4Ij5Mb2c8L2Rpdj48cHJlIGlkPSJsb2ciPjwvcHJlPjwvZGl2PgogIDxkaXYgc3R5bGU9InRleHQtYWxp
Z246Y2VudGVyIj48YSBocmVmPSIjIiBjbGFzcz0ibXV0ZSIgc3R5bGU9ImZvbnQtc2l6ZToxM3B4IiBvbmNsaWNrPSJsb2dv
dXQoKTtyZXR1cm4gZmFsc2UiPkxvZyBvdXQ8L2E+PC9kaXY+CjwvZGl2PgoKPHNjcmlwdD4KY29uc3QgJCA9IGlkID0+IGRv
Y3VtZW50LmdldEVsZW1lbnRCeUlkKGlkKTsKY29uc3QgbW9uZXkgPSBuID0+IChuPDA/Jy0nOicnKSsnJCcrTWF0aC5hYnMo
bikudG9Mb2NhbGVTdHJpbmcodW5kZWZpbmVkLHttaW5pbXVtRnJhY3Rpb25EaWdpdHM6MixtYXhpbXVtRnJhY3Rpb25EaWdp
dHM6Mn0pOwpjb25zdCBzaWduID0gbiA9PiAobj49MD8nKyc6JycpK21vbmV5KG4pLnJlcGxhY2UoJy0nLCctJyk7CmxldCB0
b2tlbiA9IGxvY2FsU3RvcmFnZS5nZXRJdGVtKCd0Yl90b2tlbicpIHx8ICcnOwpsZXQgcGF1c2VkID0gZmFsc2UsIHRpbWVy
ID0gbnVsbDsKCmZ1bmN0aW9uIHNhdmVUb2soKXsgdG9rZW4gPSAkKCd0b2snKS52YWx1ZS50cmltKCk7IGxvY2FsU3RvcmFn
ZS5zZXRJdGVtKCd0Yl90b2tlbicsIHRva2VuKTsgcmVmcmVzaCgpOyB9CmZ1bmN0aW9uIGxvZ291dCgpeyBsb2NhbFN0b3Jh
Z2UucmVtb3ZlSXRlbSgndGJfdG9rZW4nKTsgdG9rZW49Jyc7IGNsZWFySW50ZXJ2YWwodGltZXIpOyBzaG93KGZhbHNlKTsg
fQpmdW5jdGlvbiBzaG93KG9uKXsgJCgnYXBwJykuc3R5bGUuZGlzcGxheT1vbj8nYmxvY2snOidub25lJzsgJCgnbG9naW4n
KS5zdHlsZS5kaXNwbGF5PW9uPydub25lJzonYmxvY2snOyB9Cgphc3luYyBmdW5jdGlvbiBhcGkocGF0aCwgbWV0aG9kPSdH
RVQnKXsKICBjb25zdCByID0gYXdhaXQgZmV0Y2gocGF0aCx7bWV0aG9kLGhlYWRlcnM6eydYLVRva2VuJzp0b2tlbn19KTsK
ICBpZihyLnN0YXR1cz09PTQwMSkgdGhyb3cgbmV3IEVycm9yKCdiYWQnKTsKICByZXR1cm4gci5qc29uKCk7Cn0KCmFzeW5j
IGZ1bmN0aW9uIHJlZnJlc2goKXsKICBpZighdG9rZW4peyBzaG93KGZhbHNlKTsgcmV0dXJuOyB9CiAgdHJ5ewogICAgY29u
c3QgZCA9IGF3YWl0IGFwaSgnL2FwaS9zdGF0dXMnKTsKICAgIHNob3codHJ1ZSk7ICQoJ2VycicpLnRleHRDb250ZW50PScn
OwogICAgcGF1c2VkID0gZC5wYXVzZWQ7CiAgICAkKCdzeW0nKS50ZXh0Q29udGVudCA9IGQuc3ltYm9sOwogICAgJCgnc3Rh
dGUnKS50ZXh0Q29udGVudCA9IHBhdXNlZCA/ICdQQVVTRUQnIDogJ1JVTk5JTkcnOwogICAgJCgnc3RhdGUnKS5jbGFzc05h
bWUgPSAncGlsbCAnICsgKHBhdXNlZCA/ICdwYXVzZScgOiAncnVuJyk7CiAgICAkKCd0b2dnbGUnKS50ZXh0Q29udGVudCA9
IHBhdXNlZCA/ICdSZXN1bWUnIDogJ1BhdXNlJzsKICAgICQoJ2VxdWl0eScpLnRleHRDb250ZW50ID0gbW9uZXkoZC5lcXVp
dHkpOwogICAgJCgncG5sJykuaW5uZXJIVE1MID0gYDxzcGFuIGNsYXNzPSIke2QucG5sPj0wPyd1cCc6J2Rvd24nfSI+JHtz
aWduKGQucG5sKX0gKCR7ZC5wbmxfcGN0LnRvRml4ZWQoMil9JSk8L3NwYW4+IDxzcGFuIGNsYXNzPSJtdXRlIj5zaW5jZSBz
dGFydDwvc3Bhbj5gOwogICAgJCgncHJpY2UnKS50ZXh0Q29udGVudCA9IGQucHJpY2UgPyBtb25leShkLnByaWNlKSA6ICfi
gJMnOwogICAgJCgnYXZncycpLnRleHRDb250ZW50ID0gZC5wcmljZSA/IGAke2QuZmFzdC50b0ZpeGVkKDIpfSAvICR7ZC5z
bG93LnRvRml4ZWQoMil9YCA6ICfigJMnOwogICAgJCgncG9zJykudGV4dENvbnRlbnQgPSBkLnF0eT4wID8gYCR7ZC5xdHku
dG9GaXhlZCg2KX0gQCAke21vbmV5KGQuZW50cnkpfWAgOiAnTm9uZSAoaW4gY2FzaCknOwogICAgJCgnZGF5JykuaW5uZXJI
VE1MID0gYDxzcGFuIGNsYXNzPSIke2QuZGF5X3BubD49MD8ndXAnOidkb3duJ30iPiR7c2lnbihkLmRheV9wbmwpfTwvc3Bh
bj5gOwogICAgJCgnY2FzaCcpLnRleHRDb250ZW50ID0gbW9uZXkoZC5iYWxhbmNlKTsKICAgICQoJ3NyYycpLnRleHRDb250
ZW50ID0gZC5zb3VyY2U7CiAgICAkKCd0cmFkZXMnKS5pbm5lckhUTUwgPSBkLnRyYWRlcy5sZW5ndGggPyBkLnRyYWRlcy5t
YXAodD0+ewogICAgICBjb25zdCB0aW1lID0gbmV3IERhdGUodC50KjEwMDApLnRvTG9jYWxlVGltZVN0cmluZyhbXSwge2hv
dXI6JzItZGlnaXQnLG1pbnV0ZTonMi1kaWdpdCd9KTsKICAgICAgY29uc3QgcGwgPSB0LnBubD09bnVsbCA/ICcnIDogYDxz
cGFuIGNsYXNzPSIke3QucG5sPj0wPyd1cCc6J2Rvd24nfSI+JHtzaWduKHQucG5sKX08L3NwYW4+YDsKICAgICAgcmV0dXJu
IGA8dHI+PHRkPiR7dGltZX08L3RkPjx0ZD4ke3Quc2lkZX08L3RkPjx0ZD4ke3QucHJpY2UudG9GaXhlZCgyKX08L3RkPjx0
ZD4ke3BsfTwvdGQ+PC90cj5gOwogICAgfSkuam9pbignJykgOiAnPHRyPjx0ZCBjb2xzcGFuPSI0IiBjbGFzcz0ibXV0ZSI+
Tm8gdHJhZGVzIHlldDwvdGQ+PC90cj4nOwogICAgJCgnbG9nJykudGV4dENvbnRlbnQgPSBkLmxvZy5qb2luKCdcbicpOwog
ICAgY2xlYXJJbnRlcnZhbCh0aW1lcik7IHRpbWVyID0gc2V0SW50ZXJ2YWwocmVmcmVzaCwgNTAwMCk7CiAgfWNhdGNoKGUp
ewogICAgY2xlYXJJbnRlcnZhbCh0aW1lcik7IHNob3coZmFsc2UpOwogICAgJCgnZXJyJykudGV4dENvbnRlbnQgPSB0b2tl
biA/ICdDb3VsZCBub3QgY29ubmVjdC4gQ2hlY2sgdGhlIHBhc3N3b3JkIGFuZCB0aGF0IHRoZSBib3QgaXMgcnVubmluZy4n
IDogJyc7CiAgfQp9Cgphc3luYyBmdW5jdGlvbiB0b2dnbGUoKXsgYXdhaXQgYXBpKHBhdXNlZD8nL2FwaS9yZXN1bWUnOicv
YXBpL3BhdXNlJywnUE9TVCcpOyByZWZyZXNoKCk7IH0KYXN5bmMgZnVuY3Rpb24ga2lsbFN3aXRjaCgpewogIGlmKCFjb25m
aXJtKCdDbG9zZSB0aGUgcG9zaXRpb24gYW5kIHBhdXNlIHRoZSBib3Q/JykpIHJldHVybjsKICBhd2FpdCBhcGkoJy9hcGkv
c3RvcCcsJ1BPU1QnKTsgcmVmcmVzaCgpOwp9CgppZignc2VydmljZVdvcmtlcicgaW4gbmF2aWdhdG9yKSBuYXZpZ2F0b3Iu
c2VydmljZVdvcmtlci5yZWdpc3RlcignL3N3LmpzJyk7CnJlZnJlc2goKTsKPC9zY3JpcHQ+CjwvYm9keT4KPC9odG1sPgo=
"""),
    '/manifest.webmanifest': ('application/manifest+json', """
ewogICJuYW1lIjogIlRyYWRpbmcgQm90IiwKICAic2hvcnRfbmFtZSI6ICJUcmFkaW5nIEJvdCIsCiAgInN0YXJ0X3VybCI6
ICIvIiwKICAiZGlzcGxheSI6ICJzdGFuZGFsb25lIiwKICAiYmFja2dyb3VuZF9jb2xvciI6ICIjMGYxMTE1IiwKICAidGhl
bWVfY29sb3IiOiAiIzBmMTExNSIsCiAgImljb25zIjogWwogICAgeyAic3JjIjogIi9pY29uLTE5Mi5wbmciLCAic2l6ZXMi
OiAiMTkyeDE5MiIsICJ0eXBlIjogImltYWdlL3BuZyIgfSwKICAgIHsgInNyYyI6ICIvaWNvbi01MTIucG5nIiwgInNpemVz
IjogIjUxMng1MTIiLCAidHlwZSI6ICJpbWFnZS9wbmciIH0KICBdCn0K
"""),
    '/sw.js': ('application/javascript', """
Ly8gTWluaW1hbCBzZXJ2aWNlIHdvcmtlcjogbGV0cyB0aGUgYXBwIGluc3RhbGwgYW5kIG9wZW4gaXRzIHNoZWxsIHF1aWNr
bHkuCi8vIEl0IG5ldmVyIGNhY2hlcyAvYXBpLyBjYWxscywgc28gYmFsYW5jZXMgYW5kIHRyYWRlcyBhcmUgYWx3YXlzIGxp
dmUuCmNvbnN0IENBQ0hFID0gJ3RiLXNoZWxsLXYxJzsKY29uc3QgU0hFTEwgPSBbJy8nLCAnL21hbmlmZXN0LndlYm1hbmlm
ZXN0JywgJy9pY29uLTE5Mi5wbmcnXTsKCnNlbGYuYWRkRXZlbnRMaXN0ZW5lcignaW5zdGFsbCcsIGUgPT4gewogIGUud2Fp
dFVudGlsKGNhY2hlcy5vcGVuKENBQ0hFKS50aGVuKGMgPT4gYy5hZGRBbGwoU0hFTEwpKSk7CiAgc2VsZi5za2lwV2FpdGlu
ZygpOwp9KTsKCnNlbGYuYWRkRXZlbnRMaXN0ZW5lcignYWN0aXZhdGUnLCBlID0+IHsKICBlLndhaXRVbnRpbChjYWNoZXMu
a2V5cygpLnRoZW4oa2V5cyA9PiBQcm9taXNlLmFsbChrZXlzLmZpbHRlcihrID0+IGsgIT09IENBQ0hFKS5tYXAoayA9PiBj
YWNoZXMuZGVsZXRlKGspKSkpKTsKICBzZWxmLmNsaWVudHMuY2xhaW0oKTsKfSk7CgpzZWxmLmFkZEV2ZW50TGlzdGVuZXIo
J2ZldGNoJywgZSA9PiB7CiAgY29uc3QgdXJsID0gbmV3IFVSTChlLnJlcXVlc3QudXJsKTsKICBpZiAodXJsLnBhdGhuYW1l
LnN0YXJ0c1dpdGgoJy9hcGkvJykgfHwgZS5yZXF1ZXN0Lm1ldGhvZCAhPT0gJ0dFVCcpIHJldHVybjsKICBlLnJlc3BvbmRX
aXRoKGZldGNoKGUucmVxdWVzdCkuY2F0Y2goKCkgPT4gY2FjaGVzLm1hdGNoKGUucmVxdWVzdCkpKTsKfSk7Cg==
"""),
    '/icon-180.png': ('image/png', """
iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAIAAACyr5FlAAAB20lEQVR42u3cSwkAIBRFQRuIC3OYzYRWs4ALQRA/AyfBu7N+
IaYsDQtOIDgEh+AQHIJDcAgOwSE4BIcEh+C4t9LqSnDAAQcccAgOwSE4BIfgEBxwwAEHHHDAAQcccAgOwSE4BIfgEBxwwAEH
HHDAAQcccMABh+AQHIJDcAgOOPYuNzMeHHDAAQcccMAhOAQHHHDAAQcccMABBxxwwAEHHHDAAQcccMAhOEwOBxxwwAEHHHDA
AQcccMABBxxwwAEHHIJDcMABBxxwwAEHHIf8L4ADDjjggAMOOOCAAw444IADDjjggAMOOOCAAw444IADDjjggAMOOOCAAw44
4IADDjjggAMOOOCAAw444IADDjjggAMOON7G8cBl4YADDjjggAMOOOCAAw444IADDjjggAMOOOCAAw444IADDjjggAMOOOCA
Aw444IADDjjggAMOOOCAAw444IADDjjggAMOOOCAAw444IADDjjggAMOOOCAAw444IADDjjggAMOOOCAAw444IADDjjggAMO
OOCAAw444IADDjjggAMOOOCAAw444IADDjjggAMOOOCAAw444IADDjjg0NXBITgEh+AQHIJDcAgOwSE4BIcEh+AQHIJDcAgO
wSE4BIf+qwP80CxNbyAkWQAAAABJRU5ErkJggg==
"""),
    '/icon-192.png': ('image/png', """
iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAIAAADdvvtQAAACC0lEQVR42u3SWwkAIBREQRuIH+YwmwmtZocr+GLgJNidlEuV
wiUTCCABJIAEkASQABJAAkgCSAAJIAEkAfR2bfT1AAIIIAEkgAACCCCAABJAAkgAAQQQQAJIAAkggAACSAAJIAEEEEAAAQSQ
ABJAAAEEEEAACSABJIAAAgggASSABBBAAAHkV4AAAkgAAQQQQAABBBBAAggggAACCCCAABJA7gcIIIAAAggggAASQAABBBBA
AAEEkAACCCCAAAIIIIAEEEAAAQQQQAABJIAAAggggAACCCCAAPLr/b8CBBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAAB
BBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBAjwDaMwRAAAEEEEAAAQQQQAABBBBAAAEE
EEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBA
AAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAABBBBAAAEEEEAAAQQQQAAB
BBBAAAEEEEAAAQTQcUD6JoAEkAASQAJIAkgACSABJAEkgASQAJIAEkACSABJAAkgASSABJAUaQJT7TgSLsSqRAAAAABJRU5E
rkJggg==
"""),
    '/icon-512.png': ('image/png', """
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
RU5ErkJggg==
"""),
}
ASSETS = {p: (m, base64.b64decode(b)) for p, (m, b) in _RAW.items()}

# ---------- web server ----------
MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript",
    ".json": "application/json",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
}


def status_payload():
    with LOCK:
        p = S["price"]
        eq = equity(p) if p else S["balance"]
        return {
            "symbol": CFG["symbol"],
            "mode": "PAPER",
            "paused": S["paused"],
            "price": p,
            "fast": S["fast"],
            "slow": S["slow"],
            "equity": eq,
            "pnl": eq - S["start_balance"],
            "pnl_pct": (eq / S["start_balance"] - 1) * 100,
            "balance": S["balance"],
            "qty": S["qty"],
            "entry": S["entry"],
            "day_pnl": eq - S["day_start_equity"],
            "source": S["source"],
            "updated": S["updated"],
            "trades": S["trades"][-15:][::-1],
            "log": S["log"][-15:][::-1],
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        given = self.headers.get("X-Token", "")
        return hmac.compare_digest(given.encode(), TOKEN.encode())

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/status":
            if not self._authed():
                return self._send(401, {"error": "bad token"})
            return self._send(200, status_payload())
        if path in ASSETS:
            mime, body = ASSETS[path]
            return self._send(200, body, mime)
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return self._send(401, {"error": "bad token"})
        with LOCK:
            if self.path == "/api/pause":
                S["paused"] = True
                log("paused from dashboard")
            elif self.path == "/api/resume":
                S["paused"] = False
                log("resumed from dashboard")
            elif self.path == "/api/stop":  # kill switch: close position and pause
                sell(S["price"], "kill switch")
                S["paused"] = True
                log("KILL SWITCH: position closed, bot paused")
            else:
                return self._send(404, {"error": "unknown action"})
            save_state()
        self._send(200, {"ok": True})


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    print("=" * 56)
    print(f"Dashboard:  http://localhost:{CFG['port']}")
    print(f"Password:   {TOKEN}")
    print("=" * 56, flush=True)
    ThreadingHTTPServer(("0.0.0.0", CFG["port"]), Handler).serve_forever()
