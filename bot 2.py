"""
Forex demo bot via MetaApi (MT5).  Standard library only.

Strategy : fast/slow moving-average crossover on closed candles, long and short,
           stop-loss placed at the broker on every trade.
Safety   : refuses to trade unless the account server name contains "demo" or
           "trial" (override only with FX_ALLOW_REAL=1). Daily loss cap pauses
           the bot. Positions live at the broker, so restarts lose nothing.
Run      : python bot.py
"""
import datetime as dt
import hmac
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------- settings (all from environment variables) ----------------
TOKEN = os.getenv("METAAPI_TOKEN", "").strip()
ACCOUNT = os.getenv("METAAPI_ACCOUNT_ID", "").strip()
REGION = os.getenv("METAAPI_REGION", "london").strip()
CLIENT_URL = os.getenv(
    "METAAPI_CLIENT_URL", f"https://mt-client-api-v1.{REGION}.agiliumtrade.ai"
).rstrip("/")
MARKET_URL = os.getenv(
    "METAAPI_MARKET_URL", f"https://mt-market-data-client-api-v1.{REGION}.agiliumtrade.ai"
).rstrip("/")

SYMBOL = os.getenv("FX_SYMBOL", "EURUSD")
TIMEFRAME = os.getenv("FX_TIMEFRAME", "5m")          # 1m 5m 15m 30m 1h
VOLUME = float(os.getenv("FX_VOLUME", "0.01"))        # lots
FAST = int(os.getenv("FX_FAST", "9"))
SLOW = int(os.getenv("FX_SLOW", "21"))
STOP_PCT = float(os.getenv("FX_STOP_PCT", "0.3"))     # stop-loss distance, % of price
DAILY_CAP = float(os.getenv("FX_DAILY_LOSS_CAP", "0.05"))
POLL = int(os.getenv("FX_POLL_SECONDS", "30"))
PORT = int(os.getenv("PORT", "8080"))
ALLOW_REAL = os.getenv("FX_ALLOW_REAL", "0") == "1"

TF_MIN = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}
DIGITS = 3 if "JPY" in SYMBOL.upper() else 5

DASH = os.getenv("DASH_TOKEN", "").strip()
if not DASH:
    DASH = secrets.token_urlsafe(12)
    print("WARNING: DASH_TOKEN not set. Temporary password:", DASH, flush=True)

LOCK = threading.Lock()
ST = {
    "status": "starting",
    "error": "",
    "paused": False,
    "server": "",
    "equity": 0.0,
    "balance": 0.0,
    "day": "",
    "day_start": 0.0,
    "price": 0.0,
    "fast": 0.0,
    "slow": 0.0,
    "positions": [],
    "acted": "",          # candle time we last acted on (one action per candle)
    "log": [],
    "updated": 0,
}


def log(msg):
    line = f"{time.strftime('%H:%M:%S', time.gmtime())} {msg}"
    print(line, flush=True)
    with LOCK:
        ST["log"] = (ST["log"] + [line])[-40:]


# ---------------- MetaApi helpers ----------------
def api(method, base, path, body=None):
    url = f"{base}/users/current/accounts/{ACCOUNT}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("auth-token", TOKEN)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:200].decode("utf-8", "replace")
        raise RuntimeError(f"MetaApi HTTP {e.code}: {detail}")
    return json.loads(raw) if raw else {}


def trade_ok(res):
    return isinstance(res, dict) and res.get("stringCode") in (
        "TRADE_RETCODE_DONE", "TRADE_RETCODE_PLACED", "TRADE_RETCODE_DONE_PARTIAL",
    )


def my_positions():
    pos = api("GET", CLIENT_URL, "/positions")
    return [p for p in (pos if isinstance(pos, list) else []) if p.get("symbol") == SYMBOL]


def close_position(p, reason):
    res = api("POST", CLIENT_URL, "/trade",
              {"actionType": "POSITION_CLOSE_ID", "positionId": str(p["id"])})
    if trade_ok(res):
        log(f"CLOSE {SYMBOL} ({reason}) profit {float(p.get('profit', 0) or 0):+.2f}")
    else:
        log(f"close FAILED ({reason}): {res.get('message', res)}")


def close_all(reason):
    for p in my_positions():
        close_position(p, reason)


def open_trade(side, price):
    if side == "BUY":
        stop = round(price * (1 - STOP_PCT / 100), DIGITS)
    else:
        stop = round(price * (1 + STOP_PCT / 100), DIGITS)
    res = api("POST", CLIENT_URL, "/trade", {
        "actionType": f"ORDER_TYPE_{side}", "symbol": SYMBOL,
        "volume": VOLUME, "stopLoss": stop, "comment": "sma-bot",
    })
    if trade_ok(res):
        log(f"{side} {VOLUME} {SYMBOL} @ ~{price:.{DIGITS}f} stop {stop}")
    else:
        log(f"{side} FAILED: {res.get('message', res)}")


def sma(values, n):
    return sum(values[-n:]) / n


# ---------------- strategy ----------------
def tick():
    info = api("GET", CLIENT_URL, "/account-information")
    server = str(info.get("server", ""))
    eq = float(info.get("equity", 0) or 0)
    bal = float(info.get("balance", 0) or 0)
    today = time.strftime("%Y-%m-%d", time.gmtime())

    with LOCK:
        ST.update(server=server, equity=eq, balance=bal, updated=int(time.time()), error="")
        if ST["day"] != today or not ST["day_start"]:
            ST["day"], ST["day_start"] = today, eq
        day_start, paused = ST["day_start"], ST["paused"]

    if not ALLOW_REAL and not any(w in server.lower() for w in ("demo", "trial")):
        with LOCK:
            ST["status"] = "BLOCKED: not a demo account, no trades placed"
        return

    raw = api("GET", MARKET_URL,
              f"/historical-market-data/symbols/{SYMBOL}/timeframes/{TIMEFRAME}/candles?limit=100")
    candles = sorted(raw, key=lambda c: c["time"]) if isinstance(raw, list) else []
    if len(candles) < SLOW + 3:
        with LOCK:
            ST["status"] = "waiting for price data"
        return

    closes = [float(c["close"]) for c in candles]
    price, done = closes[-1], closes[:-1]          # last candle is still forming
    f_now, s_now = sma(done, FAST), sma(done, SLOW)
    f_prev, s_prev = sma(done[:-1], FAST), sma(done[:-1], SLOW)

    positions = my_positions()
    with LOCK:
        ST.update(price=price, fast=f_now, slow=s_now, positions=[
            {"type": p.get("type", "").replace("POSITION_TYPE_", ""),
             "volume": p.get("volume"), "entry": p.get("openPrice"), "profit": p.get("profit")}
            for p in positions])

    last = dt.datetime.fromisoformat(candles[-1]["time"].replace("Z", "+00:00"))
    age_min = (dt.datetime.now(dt.timezone.utc) - last).total_seconds() / 60
    if age_min > TF_MIN.get(TIMEFRAME, 5) * 3 + 5:
        with LOCK:
            ST["status"] = "market closed (no fresh prices)"
        return

    if not paused and eq <= day_start * (1 - DAILY_CAP):
        close_all("daily loss cap")
        with LOCK:
            ST["paused"] = True
            ST["status"] = "paused (daily loss cap)"
        log("DAILY LOSS CAP HIT: bot paused")
        return

    if paused:
        with LOCK:
            ST["status"] = "paused"
        return

    candle_time = candles[-1]["time"]
    longs = [p for p in positions if p.get("type") == "POSITION_TYPE_BUY"]
    shorts = [p for p in positions if p.get("type") == "POSITION_TYPE_SELL"]
    with LOCK:
        already = ST["acted"] == candle_time

    if not already:
        if f_prev <= s_prev and f_now > s_now:           # bullish cross
            for p in shorts:
                close_position(p, "signal")
            if not longs:
                open_trade("BUY", price)
            with LOCK:
                ST["acted"] = candle_time
        elif f_prev >= s_prev and f_now < s_now:         # bearish cross
            for p in longs:
                close_position(p, "signal")
            if not shorts:
                open_trade("SELL", price)
            with LOCK:
                ST["acted"] = candle_time

    with LOCK:
        ST["status"] = "running"


def loop():
    log(f"started: {SYMBOL} {TIMEFRAME}, SMA {FAST}/{SLOW}, {VOLUME} lots, region {REGION}")
    last_err = ""
    while True:
        try:
            tick()
            last_err = ""
        except Exception as e:
            msg = str(e)[:300]
            with LOCK:
                ST.update(status="error", error=msg)
            if msg != last_err:
                log(f"error: {msg}")
            last_err = msg
        time.sleep(POLL)


# ---------------- phone dashboard ----------------
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Forex Bot</title>
<style>
:root{--bg:#0f1115;--card:#181b22;--line:#262a33;--text:#e8eaed;--mute:#8b919c;--up:#2fbf71;--down:#ef5350;--acc:#4c8dff}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--text);font:16px/1.4 -apple-system,system-ui,sans-serif;max-width:520px;margin-inline:auto}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin-bottom:12px}
.row{display:flex;justify-content:space-between;padding:6px 0;border-top:1px solid var(--line);font-size:14px}
.row:first-child{border-top:0}.mute{color:var(--mute)}.up{color:var(--up)}.down{color:var(--down)}
.big{font-size:30px;font-weight:700}
input{width:100%;padding:14px;border-radius:12px;border:1px solid var(--line);background:var(--bg);color:var(--text);margin:10px 0;font:inherit}
button{font:inherit;font-weight:600;border:0;border-radius:12px;padding:14px;color:#fff;background:var(--acc);width:100%;margin-bottom:8px}
button.grey{background:#3a3f4b}button.red{background:var(--down)}
pre{margin:0;font:12px/1.5 ui-monospace,monospace;color:var(--mute);white-space:pre-wrap}
#app{display:none}
</style></head><body>
<div id="login" class="card"><b>Forex Bot</b>
<div class="mute" style="margin-top:6px">Enter your dashboard password (DASH_TOKEN).</div>
<input id="tok" type="password" placeholder="Password">
<button onclick="login()">Connect</button><div id="err" class="down"></div></div>
<div id="app">
<div class="card"><div class="mute" style="font-size:13px">Demo account equity</div>
<div class="big" id="eq">-</div><div id="day"></div></div>
<div class="card">
<div class="row"><span class="mute">Status</span><span id="status">-</span></div>
<div class="row"><span class="mute">Pair</span><span id="sym">-</span></div>
<div class="row"><span class="mute">Price</span><span id="price">-</span></div>
<div class="row"><span class="mute">Fast / slow avg</span><span id="avgs">-</span></div>
<div class="row"><span class="mute">Position</span><span id="pos">-</span></div>
<div class="row"><span class="mute">Server</span><span id="server">-</span></div>
<pre id="errline" class="down" style="margin-top:8px"></pre></div>
<div class="card"><button class="grey" id="toggle" onclick="toggle()">Pause</button>
<button class="red" onclick="closeAll()">Close all positions &amp; pause</button></div>
<div class="card"><div class="mute" style="font-size:13px;margin-bottom:6px">Log</div><pre id="log"></pre></div>
<div style="text-align:center"><a href="#" class="mute" onclick="logout();return false">Log out</a></div>
</div>
<script>
const $=id=>document.getElementById(id);
let token=sessionStorage.getItem('tok')||'',paused=false,timer=null;
const fmt=(n,d=2)=>Number(n).toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d});
function login(){token=$('tok').value.trim();sessionStorage.setItem('tok',token);refresh()}
function logout(){sessionStorage.removeItem('tok');token='';clearInterval(timer);$('app').style.display='none';$('login').style.display='block'}
async function call(path,method='GET'){
  const r=await fetch(path,{method,headers:{'X-Token':token}});
  if(r.status===401)throw new Error('bad password');
  return r.json()}
async function refresh(){
  if(!token){return}
  try{
    const d=await call('/api/status');
    $('login').style.display='none';$('app').style.display='block';$('err').textContent='';
    paused=d.paused;
    $('status').textContent=d.status;
    $('sym').textContent=d.symbol+' '+d.timeframe;
    $('eq').textContent=d.equity?fmt(d.equity):'-';
    const dp=d.equity?d.equity-d.day_start:0;
    $('day').innerHTML='<span class="'+(dp>=0?'up':'down')+'">'+(dp>=0?'+':'')+fmt(dp)+'</span> <span class="mute">today</span>';
    $('price').textContent=d.price?d.price.toFixed(5):'-';
    $('avgs').textContent=d.price?d.fast.toFixed(5)+' / '+d.slow.toFixed(5):'-';
    $('pos').textContent=d.positions.length?d.positions.map(p=>p.type+' '+p.volume+' @ '+p.entry+' ('+fmt(p.profit||0)+')').join('; '):'None';
    $('server').textContent=d.server||'-';
    $('errline').textContent=d.error||'';
    $('toggle').textContent=paused?'Resume':'Pause';
    $('log').textContent=d.log.join('\\n');
    clearInterval(timer);timer=setInterval(refresh,5000);
  }catch(e){
    clearInterval(timer);$('app').style.display='none';$('login').style.display='block';
    $('err').textContent=token?'Could not connect: '+e.message:'';
  }}
async function toggle(){await call(paused?'/api/resume':'/api/pause','POST');refresh()}
async function closeAll(){if(!confirm('Close all positions and pause the bot?'))return;await call('/api/stop','POST');refresh()}
refresh();
</script></body></html>"""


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
        return hmac.compare_digest(given.encode(), DASH.encode())

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(200, "ok", "text/plain")
        if path == "/":
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/status":
            if not self._authed():
                return self._send(401, {"error": "bad token"})
            with LOCK:
                snap = dict(ST)
            snap.update(symbol=SYMBOL, timeframe=TIMEFRAME, log=snap["log"][-15:][::-1])
            return self._send(200, snap)
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return self._send(401, {"error": "bad token"})
        if self.path == "/api/pause":
            with LOCK:
                ST["paused"] = True
            log("paused from dashboard")
        elif self.path == "/api/resume":
            with LOCK:
                ST["paused"] = False
            log("resumed from dashboard")
        elif self.path == "/api/stop":
            with LOCK:
                ST["paused"] = True
            log("KILL SWITCH: closing positions, bot paused")
            try:
                close_all("kill switch")
            except Exception as e:
                log(f"kill switch error: {str(e)[:150]}")
        else:
            return self._send(404, {"error": "unknown action"})
        self._send(200, {"ok": True})


if __name__ == "__main__":
    if TOKEN and ACCOUNT:
        threading.Thread(target=loop, daemon=True).start()
    else:
        missing = [n for n, v in (("METAAPI_TOKEN", TOKEN), ("METAAPI_ACCOUNT_ID", ACCOUNT)) if not v]
        ST["status"] = "NOT CONFIGURED: missing " + ", ".join(missing)
        log(ST["status"])
    print(f"Dashboard on port {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
