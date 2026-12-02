"""
Paper-trading bot with a phone dashboard.

- Strategy: moving-average crossover on 1-minute candles (fast SMA crosses slow SMA).
- Money: PAPER ONLY (fake balance). No exchange keys are used or needed.
- Prices: Binance public API (no key). Falls back to simulated prices if unreachable.
- Controls: pause / resume / stop from the dashboard (the PWA in ./static).
- Standard library only: no pip installs required.

Run:  python3 bot.py   (single file: dashboard is embedded)
"""
import datetime as dt
import hmac
import json
import os
import random
import secrets
import threading
import time
import urllib.error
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

# ---------- forex settings (MT5 demo account through MetaApi) ----------
_REGION = os.getenv("METAAPI_REGION", "london")
FXC = {
    "token": os.getenv("METAAPI_TOKEN", "").strip(),
    "account": os.getenv("METAAPI_ACCOUNT_ID", "").strip(),
    "client_url": os.getenv("METAAPI_CLIENT_URL", f"https://mt-client-api-v1.{_REGION}.agiliumtrade.ai").rstrip("/"),
    "market_url": os.getenv("METAAPI_MARKET_URL", f"https://mt-market-data-client-api-v1.{_REGION}.agiliumtrade.ai").rstrip("/"),
    "symbol": os.getenv("FX_SYMBOL", "EURUSD"),
    "timeframe": os.getenv("FX_TIMEFRAME", "5m"),  # 1m, 5m, 15m, 1h
    "volume": float(os.getenv("FX_VOLUME", "0.01")),  # lots (0.01 = smallest normal trade)
    "stop_pct": float(os.getenv("FX_STOP_PCT", "0.3")),  # stop-loss, % below entry
    "daily_loss_cap": float(os.getenv("FX_DAILY_LOSS_CAP", "0.05")),
    "poll_seconds": int(os.getenv("FX_POLL_SECONDS", "60")),
    "allow_real": os.getenv("FX_ALLOW_REAL", "0") == "1",  # keep 0: demo accounts only
}
FX_ON = bool(FXC["token"] and FXC["account"])
_TF_MIN = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}


def fx_default():
    return {
        "on": FX_ON,
        "status": "starting" if FX_ON else "not configured",
        "symbol": FXC["symbol"],
        "timeframe": FXC["timeframe"],
        "server": "",
        "equity": 0.0,
        "balance": 0.0,
        "day": "",
        "day_start_equity": 0.0,
        "price": 0.0,
        "fast": 0.0,
        "slow": 0.0,
        "pos": None,
        "trades": [],
        "updated": 0,
        "error": "",
    }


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
S["fx"] = {**fx_default(), **S.get("fx", {})}
S["fx"].update(on=FX_ON, symbol=FXC["symbol"], timeframe=FXC["timeframe"])
if not FX_ON:
    S["fx"]["status"] = "not configured"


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


# ---------- forex via MetaApi ----------
# Same crossover idea as the crypto bot, on a forex pair, long-only, with a stop-loss
# placed at the broker. It refuses to trade unless the account's server name says
# "demo" or "trial" (set FX_ALLOW_REAL=1 only if you ever want that on purpose).
def fx_call(method, base, path, body=None):
    url = f"{base}/users/current/accounts/{FXC['account']}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("auth-token", FXC["token"])
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:200].decode("utf-8", "replace")
        raise RuntimeError(f"MetaApi HTTP {e.code}: {detail}")
    return json.loads(raw) if raw else {}


def fx_set(**kw):
    with LOCK:
        S["fx"].update(kw)
        save_state()


def fx_trade_ok(res):
    return isinstance(res, dict) and res.get("stringCode") in (
        "TRADE_RETCODE_DONE", "TRADE_RETCODE_PLACED", "TRADE_RETCODE_DONE_PARTIAL"
    )


def fx_my_positions():
    pos = fx_call("GET", FXC["client_url"], "/positions")
    return [p for p in (pos if isinstance(pos, list) else []) if p.get("symbol") == FXC["symbol"]]


def fx_record(side, price, pnl):
    with LOCK:
        S["fx"]["trades"] = (S["fx"]["trades"] + [{"t": int(time.time()), "side": side, "price": price, "pnl": pnl}])[-30:]
        save_state()


def fx_close(pos, reason):
    res = fx_call("POST", FXC["client_url"], "/trade",
                  {"actionType": "POSITION_CLOSE_ID", "positionId": str(pos["id"])})
    profit = round(float(pos.get("profit", 0) or 0), 2)
    with LOCK:
        if fx_trade_ok(res):
            log(f"FX CLOSE {FXC['symbol']} ({reason}) profit {profit:+.2f}")
        else:
            log(f"FX close FAILED ({reason}): {res.get('message', res)}")
    if fx_trade_ok(res):
        fx_record("CLOSE", float(pos.get("currentPrice", 0) or 0), profit)
    return fx_trade_ok(res)


def fx_close_all(reason):
    if not FX_ON:
        return
    try:
        for p in fx_my_positions():
            fx_close(p, reason)
    except Exception as e:
        with LOCK:
            log(f"FX close-all error: {str(e)[:150]}")


def fx_open_long(price):
    stop = round(price * (1 - FXC["stop_pct"] / 100), 5)
    res = fx_call("POST", FXC["client_url"], "/trade", {
        "actionType": "ORDER_TYPE_BUY", "symbol": FXC["symbol"],
        "volume": FXC["volume"], "stopLoss": stop, "comment": "sma-bot",
    })
    with LOCK:
        if fx_trade_ok(res):
            log(f"FX BUY {FXC['volume']} {FXC['symbol']} @ ~{price:.5f} stop {stop}")
        else:
            log(f"FX buy FAILED: {res.get('message', res)}")
    if fx_trade_ok(res):
        fx_record("BUY", price, None)


def fx_tick():
    info = fx_call("GET", FXC["client_url"], "/account-information")
    server = str(info.get("server", ""))
    eq, bal = float(info.get("equity", 0) or 0), float(info.get("balance", 0) or 0)
    with LOCK:
        f = S["fx"]
        f.update(server=server, equity=eq, balance=bal, updated=int(time.time()), error="")
        if f["day"] != today() or not f["day_start_equity"]:
            f["day"], f["day_start_equity"] = today(), eq
        day_start, paused = f["day_start_equity"], S["paused"]

    if not FXC["allow_real"] and not any(w in server.lower() for w in ("demo", "trial")):
        fx_set(status="BLOCKED: not a demo account, no trades placed")
        return

    path = (f"/historical-market-data/symbols/{FXC['symbol']}"
            f"/timeframes/{FXC['timeframe']}/candles?limit=100")
    raw = fx_call("GET", FXC["market_url"], path)
    candles = sorted(raw, key=lambda c: c["time"]) if isinstance(raw, list) else []
    if len(candles) < CFG["slow"] + 3:
        fx_set(status="waiting for price data")
        return

    tfm = _TF_MIN.get(FXC["timeframe"], 5)
    last = dt.datetime.fromisoformat(candles[-1]["time"].replace("Z", "+00:00"))
    age_min = (dt.datetime.now(dt.timezone.utc) - last).total_seconds() / 60
    closes = [float(c["close"]) for c in candles]
    price, done = closes[-1], closes[:-1]
    f_now, s_now = sma(done, CFG["fast"]), sma(done, CFG["slow"])
    f_prev, s_prev = sma(done[:-1], CFG["fast"]), sma(done[:-1], CFG["slow"])

    mine = fx_my_positions()
    pos = None
    if mine:
        p = mine[0]
        pos = {"volume": p.get("volume"), "entry": p.get("openPrice"), "profit": p.get("profit")}
    with LOCK:
        S["fx"].update(price=price, fast=f_now, slow=s_now, pos=pos)

    if age_min > tfm * 3 + 5:
        fx_set(status="market closed (no fresh prices)")
        return

    if not paused and eq <= day_start * (1 - FXC["daily_loss_cap"]):
        fx_close_all("daily loss cap")
        with LOCK:
            S["paused"] = True
            log("FX DAILY LOSS CAP HIT: bot paused")
            save_state()
        fx_set(status="paused (daily loss cap)")
        return

    if paused:
        fx_set(status="paused")
        return

    if f_prev <= s_prev and f_now > s_now and not mine:
        fx_open_long(price)
    elif f_prev >= s_prev and f_now < s_now and mine:
        for p in mine:
            fx_close(p, "signal")
    fx_set(status="running")


def fx_loop():
    last_err = ""
    with LOCK:
        log(f"forex started: {FXC['symbol']} {FXC['timeframe']} via MetaApi, SMA {CFG['fast']}/{CFG['slow']}")
    while True:
        try:
            fx_tick()
            last_err = ""
        except Exception as e:
            msg = str(e)[:200]
            with LOCK:
                S["fx"].update(status="error", error=msg)
                if msg != last_err:
                    log(f"forex error: {msg}")
            last_err = msg
        time.sleep(FXC["poll_seconds"])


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
Y2FyZCIgaWQ9ImZ4Y2FyZCIgc3R5bGU9ImRpc3BsYXk6bm9uZSI+CiAgICA8ZGl2IGNsYXNzPSJtdXRlIiBzdHlsZT0iZm9u
dC1zaXplOjEzcHg7bWFyZ2luLWJvdHRvbTo2cHgiPkZvcmV4ICZtaWRkb3Q7IE1UNSBkZW1vIGFjY291bnQ8L2Rpdj4KICAg
IDxkaXYgY2xhc3M9InJvdyI+PHNwYW4gY2xhc3M9Im11dGUiPlN0YXR1czwvc3Bhbj48c3BhbiBpZD0iZnhzdGF0dXMiPuKA
kzwvc3Bhbj48L2Rpdj4KICAgIDxkaXYgY2xhc3M9InJvdyI+PHNwYW4gY2xhc3M9Im11dGUiPlBhaXI8L3NwYW4+PHNwYW4g
aWQ9ImZ4c3ltIj7igJM8L3NwYW4+PC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJyb3ciPjxzcGFuIGNsYXNzPSJtdXRlIj5BY2Nv
dW50IHZhbHVlPC9zcGFuPjxzcGFuIGlkPSJmeGVxIj7igJM8L3NwYW4+PC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJyb3ciPjxz
cGFuIGNsYXNzPSJtdXRlIj5Ub2RheTwvc3Bhbj48c3BhbiBpZD0iZnhkYXkiPuKAkzwvc3Bhbj48L2Rpdj4KICAgIDxkaXYg
Y2xhc3M9InJvdyI+PHNwYW4gY2xhc3M9Im11dGUiPlByaWNlPC9zcGFuPjxzcGFuIGlkPSJmeHByaWNlIj7igJM8L3NwYW4+
PC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJyb3ciPjxzcGFuIGNsYXNzPSJtdXRlIj5Qb3NpdGlvbjwvc3Bhbj48c3BhbiBpZD0i
Znhwb3MiPuKAkzwvc3Bhbj48L2Rpdj4KICAgIDxkaXYgY2xhc3M9InJvdyI+PHNwYW4gY2xhc3M9Im11dGUiPlNlcnZlcjwv
c3Bhbj48c3BhbiBpZD0iZnhzZXJ2ZXIiPuKAkzwvc3Bhbj48L2Rpdj4KICAgIDxwcmUgaWQ9ImZ4dHJhZGVzIiBzdHlsZT0i
bWFyZ2luLXRvcDo4cHgiPjwvcHJlPgogICAgPHByZSBpZD0iZnhlcnIiIGNsYXNzPSJkb3duIiBzdHlsZT0ibWFyZ2luLXRv
cDo2cHgiPjwvcHJlPgogIDwvZGl2PgoKICA8ZGl2IGNsYXNzPSJjYXJkIj4KICAgIDxkaXYgY2xhc3M9Im11dGUiIHN0eWxl
PSJmb250LXNpemU6MTNweDttYXJnaW4tYm90dG9tOjZweCI+UmVjZW50IHRyYWRlczwvZGl2PgogICAgPHRhYmxlPjx0aGVh
ZD48dHI+PHRoPlRpbWU8L3RoPjx0aD5TaWRlPC90aD48dGg+UHJpY2U8L3RoPjx0aD5QL0w8L3RoPjwvdHI+PC90aGVhZD48
dGJvZHkgaWQ9InRyYWRlcyI+PC90Ym9keT48L3RhYmxlPgogIDwvZGl2PgoKICA8ZGl2IGNsYXNzPSJjYXJkIj48ZGl2IGNs
YXNzPSJtdXRlIiBzdHlsZT0iZm9udC1zaXplOjEzcHg7bWFyZ2luLWJvdHRvbTo2cHgiPkxvZzwvZGl2PjxwcmUgaWQ9Imxv
ZyI+PC9wcmU+PC9kaXY+CiAgPGRpdiBzdHlsZT0idGV4dC1hbGlnbjpjZW50ZXIiPjxhIGhyZWY9IiMiIGNsYXNzPSJtdXRl
IiBzdHlsZT0iZm9udC1zaXplOjEzcHgiIG9uY2xpY2s9ImxvZ291dCgpO3JldHVybiBmYWxzZSI+TG9nIG91dDwvYT48L2Rp
dj4KPC9kaXY+Cgo8c2NyaXB0Pgpjb25zdCAkID0gaWQgPT4gZG9jdW1lbnQuZ2V0RWxlbWVudEJ5SWQoaWQpOwpjb25zdCBt
b25leSA9IG4gPT4gKG48MD8nLSc6JycpKyckJytNYXRoLmFicyhuKS50b0xvY2FsZVN0cmluZyh1bmRlZmluZWQse21pbmlt
dW1GcmFjdGlvbkRpZ2l0czoyLG1heGltdW1GcmFjdGlvbkRpZ2l0czoyfSk7CmNvbnN0IHNpZ24gPSBuID0+IChuPj0wPycr
JzonJykrbW9uZXkobikucmVwbGFjZSgnLScsJy0nKTsKbGV0IHRva2VuID0gbG9jYWxTdG9yYWdlLmdldEl0ZW0oJ3RiX3Rv
a2VuJykgfHwgJyc7CmxldCBwYXVzZWQgPSBmYWxzZSwgdGltZXIgPSBudWxsOwoKZnVuY3Rpb24gc2F2ZVRvaygpeyB0b2tl
biA9ICQoJ3RvaycpLnZhbHVlLnRyaW0oKTsgbG9jYWxTdG9yYWdlLnNldEl0ZW0oJ3RiX3Rva2VuJywgdG9rZW4pOyByZWZy
ZXNoKCk7IH0KZnVuY3Rpb24gbG9nb3V0KCl7IGxvY2FsU3RvcmFnZS5yZW1vdmVJdGVtKCd0Yl90b2tlbicpOyB0b2tlbj0n
JzsgY2xlYXJJbnRlcnZhbCh0aW1lcik7IHNob3coZmFsc2UpOyB9CmZ1bmN0aW9uIHNob3cob24peyAkKCdhcHAnKS5zdHls
ZS5kaXNwbGF5PW9uPydibG9jayc6J25vbmUnOyAkKCdsb2dpbicpLnN0eWxlLmRpc3BsYXk9b24/J25vbmUnOidibG9jayc7
IH0KCmFzeW5jIGZ1bmN0aW9uIGFwaShwYXRoLCBtZXRob2Q9J0dFVCcpewogIGNvbnN0IHIgPSBhd2FpdCBmZXRjaChwYXRo
LHttZXRob2QsaGVhZGVyczp7J1gtVG9rZW4nOnRva2VufX0pOwogIGlmKHIuc3RhdHVzPT09NDAxKSB0aHJvdyBuZXcgRXJy
b3IoJ2JhZCcpOwogIHJldHVybiByLmpzb24oKTsKfQoKYXN5bmMgZnVuY3Rpb24gcmVmcmVzaCgpewogIGlmKCF0b2tlbil7
IHNob3coZmFsc2UpOyByZXR1cm47IH0KICB0cnl7CiAgICBjb25zdCBkID0gYXdhaXQgYXBpKCcvYXBpL3N0YXR1cycpOwog
ICAgc2hvdyh0cnVlKTsgJCgnZXJyJykudGV4dENvbnRlbnQ9Jyc7CiAgICBwYXVzZWQgPSBkLnBhdXNlZDsKICAgICQoJ3N5
bScpLnRleHRDb250ZW50ID0gZC5zeW1ib2w7CiAgICAkKCdzdGF0ZScpLnRleHRDb250ZW50ID0gcGF1c2VkID8gJ1BBVVNF
RCcgOiAnUlVOTklORyc7CiAgICAkKCdzdGF0ZScpLmNsYXNzTmFtZSA9ICdwaWxsICcgKyAocGF1c2VkID8gJ3BhdXNlJyA6
ICdydW4nKTsKICAgICQoJ3RvZ2dsZScpLnRleHRDb250ZW50ID0gcGF1c2VkID8gJ1Jlc3VtZScgOiAnUGF1c2UnOwogICAg
JCgnZXF1aXR5JykudGV4dENvbnRlbnQgPSBtb25leShkLmVxdWl0eSk7CiAgICAkKCdwbmwnKS5pbm5lckhUTUwgPSBgPHNw
YW4gY2xhc3M9IiR7ZC5wbmw+PTA/J3VwJzonZG93bid9Ij4ke3NpZ24oZC5wbmwpfSAoJHtkLnBubF9wY3QudG9GaXhlZCgy
KX0lKTwvc3Bhbj4gPHNwYW4gY2xhc3M9Im11dGUiPnNpbmNlIHN0YXJ0PC9zcGFuPmA7CiAgICAkKCdwcmljZScpLnRleHRD
b250ZW50ID0gZC5wcmljZSA/IG1vbmV5KGQucHJpY2UpIDogJ+KAkyc7CiAgICAkKCdhdmdzJykudGV4dENvbnRlbnQgPSBk
LnByaWNlID8gYCR7ZC5mYXN0LnRvRml4ZWQoMil9IC8gJHtkLnNsb3cudG9GaXhlZCgyKX1gIDogJ+KAkyc7CiAgICAkKCdw
b3MnKS50ZXh0Q29udGVudCA9IGQucXR5PjAgPyBgJHtkLnF0eS50b0ZpeGVkKDYpfSBAICR7bW9uZXkoZC5lbnRyeSl9YCA6
ICdOb25lIChpbiBjYXNoKSc7CiAgICAkKCdkYXknKS5pbm5lckhUTUwgPSBgPHNwYW4gY2xhc3M9IiR7ZC5kYXlfcG5sPj0w
Pyd1cCc6J2Rvd24nfSI+JHtzaWduKGQuZGF5X3BubCl9PC9zcGFuPmA7CiAgICAkKCdjYXNoJykudGV4dENvbnRlbnQgPSBt
b25leShkLmJhbGFuY2UpOwogICAgJCgnc3JjJykudGV4dENvbnRlbnQgPSBkLnNvdXJjZTsKICAgICQoJ3RyYWRlcycpLmlu
bmVySFRNTCA9IGQudHJhZGVzLmxlbmd0aCA/IGQudHJhZGVzLm1hcCh0PT57CiAgICAgIGNvbnN0IHRpbWUgPSBuZXcgRGF0
ZSh0LnQqMTAwMCkudG9Mb2NhbGVUaW1lU3RyaW5nKFtdLCB7aG91cjonMi1kaWdpdCcsbWludXRlOicyLWRpZ2l0J30pOwog
ICAgICBjb25zdCBwbCA9IHQucG5sPT1udWxsID8gJycgOiBgPHNwYW4gY2xhc3M9IiR7dC5wbmw+PTA/J3VwJzonZG93bid9
Ij4ke3NpZ24odC5wbmwpfTwvc3Bhbj5gOwogICAgICByZXR1cm4gYDx0cj48dGQ+JHt0aW1lfTwvdGQ+PHRkPiR7dC5zaWRl
fTwvdGQ+PHRkPiR7dC5wcmljZS50b0ZpeGVkKDIpfTwvdGQ+PHRkPiR7cGx9PC90ZD48L3RyPmA7CiAgICB9KS5qb2luKCcn
KSA6ICc8dHI+PHRkIGNvbHNwYW49IjQiIGNsYXNzPSJtdXRlIj5ObyB0cmFkZXMgeWV0PC90ZD48L3RyPic7CiAgICAkKCds
b2cnKS50ZXh0Q29udGVudCA9IGQubG9nLmpvaW4oJ1xuJyk7CiAgICBjb25zdCBmeCA9IGQuZm9yZXg7CiAgICAkKCdmeGNh
cmQnKS5zdHlsZS5kaXNwbGF5ID0gKGZ4ICYmIGZ4Lm9uKSA/ICdibG9jaycgOiAnbm9uZSc7CiAgICBpZiAoZnggJiYgZngu
b24pewogICAgICAkKCdmeHN0YXR1cycpLnRleHRDb250ZW50ID0gZnguc3RhdHVzOwogICAgICAkKCdmeHN5bScpLnRleHRD
b250ZW50ID0gZnguc3ltYm9sICsgJyDCtyAnICsgZngudGltZWZyYW1lOwogICAgICAkKCdmeGVxJykudGV4dENvbnRlbnQg
PSBmeC5lcXVpdHkgPyBtb25leShmeC5lcXVpdHkpIDogJ+KAkyc7CiAgICAgIGNvbnN0IGRwID0gZnguZXF1aXR5ID8gZngu
ZXF1aXR5IC0gZnguZGF5X3N0YXJ0X2VxdWl0eSA6IDA7CiAgICAgICQoJ2Z4ZGF5JykuaW5uZXJIVE1MID0gYDxzcGFuIGNs
YXNzPSIke2RwPj0wPyd1cCc6J2Rvd24nfSI+JHtzaWduKGRwKX08L3NwYW4+YDsKICAgICAgJCgnZnhwcmljZScpLnRleHRD
b250ZW50ID0gZngucHJpY2UgPyBmeC5wcmljZS50b0ZpeGVkKDUpIDogJ+KAkyc7CiAgICAgICQoJ2Z4cG9zJykudGV4dENv
bnRlbnQgPSBmeC5wb3MgPyBgJHtmeC5wb3Mudm9sdW1lfSBsb3RzIEAgJHtmeC5wb3MuZW50cnl9ICgke3NpZ24oZngucG9z
LnByb2ZpdHx8MCl9KWAgOiAnTm9uZSc7CiAgICAgICQoJ2Z4c2VydmVyJykudGV4dENvbnRlbnQgPSBmeC5zZXJ2ZXIgfHwg
J+KAkyc7CiAgICAgICQoJ2Z4dHJhZGVzJykudGV4dENvbnRlbnQgPSBmeC50cmFkZXMubWFwKHQ9PnsKICAgICAgICBjb25z
dCB0aW1lID0gbmV3IERhdGUodC50KjEwMDApLnRvTG9jYWxlVGltZVN0cmluZyhbXSwge2hvdXI6JzItZGlnaXQnLG1pbnV0
ZTonMi1kaWdpdCd9KTsKICAgICAgICByZXR1cm4gYCR7dGltZX0gJHt0LnNpZGV9ICR7dC5wcmljZSA/IHQucHJpY2UudG9G
aXhlZCg1KSA6ICcnfSAke3QucG5sPT1udWxsPycnOnNpZ24odC5wbmwpfWA7CiAgICAgIH0pLmpvaW4oJ1xuJyk7CiAgICAg
ICQoJ2Z4ZXJyJykudGV4dENvbnRlbnQgPSBmeC5lcnJvciB8fCAnJzsKICAgIH0KICAgIGNsZWFySW50ZXJ2YWwodGltZXIp
OyB0aW1lciA9IHNldEludGVydmFsKHJlZnJlc2gsIDUwMDApOwogIH1jYXRjaChlKXsKICAgIGNsZWFySW50ZXJ2YWwodGlt
ZXIpOyBzaG93KGZhbHNlKTsKICAgICQoJ2VycicpLnRleHRDb250ZW50ID0gdG9rZW4gPyAnQ291bGQgbm90IGNvbm5lY3Qu
IENoZWNrIHRoZSBwYXNzd29yZCBhbmQgdGhhdCB0aGUgYm90IGlzIHJ1bm5pbmcuJyA6ICcnOwogIH0KfQoKYXN5bmMgZnVu
Y3Rpb24gdG9nZ2xlKCl7IGF3YWl0IGFwaShwYXVzZWQ/Jy9hcGkvcmVzdW1lJzonL2FwaS9wYXVzZScsJ1BPU1QnKTsgcmVm
cmVzaCgpOyB9CmFzeW5jIGZ1bmN0aW9uIGtpbGxTd2l0Y2goKXsKICBpZighY29uZmlybSgnQ2xvc2UgdGhlIHBvc2l0aW9u
IGFuZCBwYXVzZSB0aGUgYm90PycpKSByZXR1cm47CiAgYXdhaXQgYXBpKCcvYXBpL3N0b3AnLCdQT1NUJyk7IHJlZnJlc2go
KTsKfQoKaWYoJ3NlcnZpY2VXb3JrZXInIGluIG5hdmlnYXRvcikgbmF2aWdhdG9yLnNlcnZpY2VXb3JrZXIucmVnaXN0ZXIo
Jy9zdy5qcycpOwpyZWZyZXNoKCk7Cjwvc2NyaXB0Pgo8L2JvZHk+CjwvaHRtbD4K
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
            "forex": {**S["fx"], "trades": S["fx"]["trades"][-6:][::-1]},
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
        if self.path == "/api/stop":
            fx_close_all("kill switch")  # network calls, so done outside the lock
        self._send(200, {"ok": True})


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    if FX_ON:
        threading.Thread(target=fx_loop, daemon=True).start()
    print("=" * 56)
    print(f"Dashboard:  http://localhost:{CFG['port']}")
    print(f"Password:   {TOKEN}")
    print("=" * 56, flush=True)
    ThreadingHTTPServer(("0.0.0.0", CFG["port"]), Handler).serve_forever()
