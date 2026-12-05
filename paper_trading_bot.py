import os
import re
import time
import hmac
import hashlib
import json
import requests
import threading
from flask import Flask
from datetime import datetime

# --- FLASK SERVER FOR RENDER PORT BINDING ---
app = Flask(__name__)

@app.route('/')
def health_check():
    return "Aman's Master Precision Real Trading Bot Active!"

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

# --- CONFIGURATION & ENV VARS ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
EXCHANGE_API_KEY = os.environ.get("EXCHANGE_API_KEY", "")
EXCHANGE_SECRET_KEY = os.environ.get("EXCHANGE_SECRET_KEY", "")
SHEET_WEBAPP_URL = os.environ.get("SHEET_WEBAPP_URL", "")

# --- LIVE TRADING SWITCH ---
# False = current behaviour: internal simulation + Telegram alerts only (safe default).
# True  = every entry/exit in run_bot() ALSO calls the real Shark Exchange endpoints below.
# Keep this False until you've test-fired shark_place_order() manually and confirmed
# it fills correctly, and until the two "CONFIRM WITH ME" items below are resolved.
# Controlled from Render's Environment tab: set LIVE_TRADING_ENABLED=true to go live.
# If the variable is missing or anything else, the bot stays in PAPER mode (no real orders).
LIVE_TRADING_ENABLED = os.environ.get("LIVE_TRADING_ENABLED", "false").strip().lower() == "true"
MODE_TAG = "LIVE" if LIVE_TRADING_ENABLED else "PAPER"

# ==========================================================================
# SHARK EXCHANGE (sharkexchange.in) - REST CLIENT
# Base URL + HMAC-SHA256 signing pattern taken from their API docs screenshots.
# ==========================================================================
SHARK_BASE_URL = "https://api.sharkexchange.in"          # authenticated endpoints
SHARK_PUBLIC_BASE_URL = "https://api.sharkexchange.in"    # public /v1/market/* endpoints
SHARK_SYMBOL = "BTCUSDT"        # confirmed from their example response (contractType: PERPETUAL)
SHARK_MARGIN_ASSET = "INR"      # confirmed from their example response (INR-native platform)


def _shark_sign(payload_str):
    """HMAC-SHA256(secret, payload) -> hex digest, per Shark's docs."""
    return hmac.new(
        EXCHANGE_SECRET_KEY.encode("utf-8"),
        payload_str.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()


def shark_get(endpoint, params=None):
    """GET request. Market endpoints (/v1/market/*) are public - no key/signature.
    Everything else is signed: signature = HMAC-SHA256(secret, query_string)."""
    params = dict(params or {})
    is_market = endpoint.startswith("/v1/market")
    base = SHARK_PUBLIC_BASE_URL if is_market else SHARK_BASE_URL
    headers = {}

    if not is_market:
        params["timestamp"] = str(int(time.time() * 1000))

    query_string = "&".join(f"{k}={v}" for k, v in params.items())
    url = f"{base}{endpoint}"
    if query_string:
        url += f"?{query_string}"

    if not is_market:
        headers = {"api-key": EXCHANGE_API_KEY, "signature": _shark_sign(query_string)}

    r = requests.get(url, headers=headers, timeout=10)
    r.raise_for_status()
    return r.json()


def shark_post(endpoint, params=None):
    """POST request. Signature = HMAC-SHA256(secret, JSON body string).
    IMPORTANT: we sign the exact same string we send as the body, so the
    server recomputes the same signature (dict key order must not shift)."""
    params = dict(params or {})
    is_market = endpoint.startswith("/v1/market")
    base = SHARK_PUBLIC_BASE_URL if is_market else SHARK_BASE_URL
    headers = {"Content-Type": "application/json"}

    if not is_market:
        params["timestamp"] = str(int(time.time() * 1000))

    body_str = json.dumps(params, separators=(',', ':'))
    url = f"{base}{endpoint}"

    if not is_market:
        headers["api-key"] = EXCHANGE_API_KEY
        headers["signature"] = _shark_sign(body_str)

    r = requests.post(url, data=body_str, headers=headers, timeout=10)
    r.raise_for_status()
    return r.json()


def shark_delete(endpoint, params=None):
    """DELETE request with a signed JSON body (their JS example sends the
    body via axios's `data` option on a DELETE call)."""
    params = dict(params or {})
    params["timestamp"] = str(int(time.time() * 1000))
    body_str = json.dumps(params, separators=(',', ':'))
    headers = {
        "Content-Type": "application/json",
        "api-key": EXCHANGE_API_KEY,
        "signature": _shark_sign(body_str),
    }
    url = f"{SHARK_BASE_URL}{endpoint}"
    r = requests.delete(url, data=body_str, headers=headers, timeout=10)
    r.raise_for_status()
    return r.json()


def shark_place_order(order_type, side, quantity, price=None, reduce_only=False,
                       take_profit_price=None, stop_loss_price=None, stop_price=None):
    """POST /v1/order/place-order
    order_type: 'MARKET' | 'LIMIT' | 'STOP_MARKET' | 'STOP_LIMIT'
    side: 'BUY' | 'SELL'
    reduce_only: True when this order is meant to CLOSE an existing position.
    take_profit_price / stop_loss_price: exchange sets these SERVER-SIDE on the
        order itself (confirmed in their docs table) - preferred over the bot
        polling price and closing manually, since it works even if the bot
        process restarts or the network drops.
    stop_price: required by their docs for STOP_MARKET / STOP_LIMIT orders.

    CONFIRMED from their official Python code sample (not just the JS one):
    - the order-type field is called `type`, NOT `orderType` (their param
      table was wrong/outdated on this).
    - `deviceType` and `userCategory` are required fields not listed in the
      param table at all - included below as 'WEB' / 'EXTERNAL' per their sample.
    - the signature must be computed over a COMPACT json.dumps (no spaces):
      json.dumps(params, separators=(',', ':')) - handled inside shark_post()."""
    if order_type not in ("MARKET", "LIMIT", "STOP_MARKET", "STOP_LIMIT"):
        raise ValueError(f"Invalid order_type: {order_type}")
    if quantity <= 0:
        raise ValueError("Quantity must be greater than 0")

    params = {
        "placeType": "ORDER_FORM",
        "quantity": quantity,
        "side": side,
        "symbol": SHARK_SYMBOL,
        "type": order_type,
        "reduceOnly": reduce_only,
        "marginAsset": SHARK_MARGIN_ASSET,
        "deviceType": "WEB",
        "userCategory": "EXTERNAL",
    }
    if order_type in ("LIMIT", "STOP_LIMIT"):
        if price is None or price <= 0:
            raise ValueError(f"Price must be specified and > 0 for {order_type} orders")
        params["price"] = price
    if order_type in ("STOP_MARKET", "STOP_LIMIT"):
        if stop_price is None:
            raise ValueError(f"stop_price is required for {order_type} orders")
        params["stopPrice"] = stop_price
    if take_profit_price is not None:
        params["takeProfitPrice"] = take_profit_price
    if stop_loss_price is not None:
        params["stopLossPrice"] = stop_loss_price

    return shark_post("/v1/order/place-order", params)


def shark_cancel_all_orders():
    """DELETE /v1/order/cancel-all-orders - confirmed from docs."""
    return shark_delete("/v1/order/cancel-all-orders", {})


def shark_close_all_positions():
    """DELETE /v1/positions/close-all-positions - confirmed from docs.
    Closes every open position on the account (not just BTCUSDT), so only
    call this when you're sure no other manual positions are open."""
    return shark_delete("/v1/positions/close-all-positions", {})


def shark_get_futures_wallet_balance():
    """GET /v1/wallet/futures-wallet/details - real account balance from
    the exchange, instead of trusting our own tracked ACCOUNT_BALANCE."""
    return shark_get("/v1/wallet/futures-wallet/details", {"marginAsset": SHARK_MARGIN_ASSET})

# REAL TRADING CAPITAL PARAMETERS
# Risk is now a PERCENTAGE of account balance, not a fixed dollar amount.
# $40 balance x 1% risk = $0.40 risk -> $0.40 / 200 SL points = 0.002 BTC,
# which lands exactly on the exchange's minimum tradable quantity.
ACCOUNT_BALANCE = 40.0        # Real account balance in USD
RISK_PERCENT = 1.0            # Risk 1% of current balance per trade
MIN_QTY = 0.002               # Strictly 0.002 BTC Minimum Quantity (exchange floor)
SL_POINTS = 200.0             # Fixed 200 Points SL
TP_POINTS = 2000.0            # Fixed 1:10 RR Target (2000 Points)

# Trailing Config
TRAIL_TRIGGER_PTS = 1600.0
TRAIL_LOCK_PTS = 600.0

# Zone Escalation Config (Max 9 SL Rule = 3 zones x 3 SL each)
MAX_SL_PER_ZONE = 3
MAX_ZONE = 3

# Monthly Dicy Trap Invalidation
DICY_INVALIDATION_PTS = 3000.0

# Base Trade State Tracking
current_position = None
base_zone_sl_count = 0
base_current_zone = 1
base_total_trades = 0

# Pyramiding State Tracking
pyramid_position = None
pyramid_zone_sl_count = 0
pyramid_current_zone = 1
pyramid_total_trades = 0
pyramid_done_for_trade = False

active_setup_type = None
event_finished = False
INITIALIZED = False
m_invalid_alert_sent = False

zone1_ref_level = None

# FOLLOW-THROUGH SPECIFIC TRACKING
last_tp_hit_price = None
follow_through_direction = None
follow_through_consumed = False

event_high = None
event_low = None

# ZONE 2/3 LOCK TRACKING
# zone_high / zone_low = running extremes of price since the CURRENT zone started.
# When a zone uses up its 3 SL, the extreme in the trade direction is frozen as zone_lock_level
# and becomes the entry (breakout) level of the next zone. Direction never flips (zone_dir).
zone_high = None
zone_low = None
zone_dir = None
zone_lock_level = None

last_processed_event_id = None
last_trade_candle_time = None
last_trade_price = None


def send_telegram_safe(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
    try:
        r = requests.post(url, json=payload, timeout=8)
        if r.status_code != 200:
            print(f"[TELEGRAM SEND ERROR] HTTP {r.status_code}: {r.text[:150]} - retrying as plain text")
            payload.pop("parse_mode", None)       # Markdown parse errors must never swallow an alert
            r2 = requests.post(url, json=payload, timeout=8)
            if r2.status_code != 200:
                print(f"[TELEGRAM SEND ERROR] plain retry HTTP {r2.status_code}: {r2.text[:150]}")
    except Exception as e:
        print(f"Telegram Exception Caught: {e}")


def check_telegram_updates():
    """Polls Telegram (getUpdates) for /start and /status. Every failure is logged, and the first
    failure is also sent to the chat, so a dead command listener can never go unnoticed again."""
    if not TELEGRAM_BOT_TOKEN:
        print("[TELEGRAM] No TELEGRAM_BOT_TOKEN set - command listener disabled.")
        return

    base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

    # A webhook (e.g. set earlier from a Google Apps Script) blocks getUpdates with HTTP 409 -> remove it.
    try:
        wh = requests.get(f"{base}/getWebhookInfo", timeout=10).json().get("result", {})
        print(f"[TELEGRAM] webhook info: url={wh.get('url') or '(none)'} pending={wh.get('pending_update_count')}")
        if wh.get("url"):
            dr = requests.get(f"{base}/deleteWebhook", timeout=10)
            print(f"[TELEGRAM] webhook removed: {dr.text[:100]}")
            send_telegram_safe("ℹ️ An old Telegram webhook was blocking commands - removed it. /status should work now.")
    except Exception as e:
        print(f"[TELEGRAM] webhook check failed: {e}")

    offset = None
    last_err_report = 0.0
    first_err_at = None
    print("[TELEGRAM] Command listener started.")

    while True:
        try:
            params = {"timeout": 10}
            if offset:
                params["offset"] = offset

            res = requests.get(f"{base}/getUpdates", params=params, timeout=20)
            if res.status_code == 200:
                first_err_at = None
                for result in res.json().get("result", []):
                    offset = result["update_id"] + 1
                    message = result.get("message") or result.get("edited_message") or {}
                    text = (message.get("text") or "").strip()
                    cmd = text.split()[0].split("@")[0].lower() if text else ""
                    print(f"[TELEGRAM] got message: {text!r}")

                    if cmd == "/status":
                        send_telegram_safe(build_status_message())
                    elif cmd == "/candles":
                        send_telegram_safe(build_candles_message())
                    elif cmd == "/start":
                        pos_info = current_position['side'] if current_position else 'None'
                        send_telegram_safe(
                            "👋 *Aman's BTC Live Trading Bot Connected!*\n\n"
                            f"📊 *Status:* Active & Listening ({MODE_TAG} mode)\n"
                            f"📍 *Active Position:* {pos_info}\n"
                            f"🧭 *Zone:* {base_current_zone} | *Event Finished:* {event_finished}\n"
                            f"💰 *Testing Balance:* ${ACCOUNT_BALANCE:.2f}\n"
                            f"⚡ *Min Quantity:* {MIN_QTY} BTC"
                        )
            else:
                print(f"[TELEGRAM ERROR] getUpdates HTTP {res.status_code}: {res.text[:200]}")
                if first_err_at is None:
                    first_err_at = time.time()
                # During a redeploy the old instance overlaps for a minute or two (409) - only alert if it persists.
                if time.time() - first_err_at > 180 and time.time() - last_err_report > 1800:
                    last_err_report = time.time()
                    send_telegram_safe(f"🚨 Command listener error (lasting 3+ min): HTTP {res.status_code} - {res.text[:150]}. "
                                       "Is another copy of this bot running (laptop, old Render service)?")
                time.sleep(15)
        except Exception as e:
            print(f"[TELEGRAM ERROR] Listener exception: {e}")
        time.sleep(3)


def log_to_sheet(data):
    if not SHEET_WEBAPP_URL:
        return
    try:
        requests.post(SHEET_WEBAPP_URL, json=data, timeout=5)
    except Exception as e:
        print(f"Sheet Error: {e}")


HTF_CACHE_SECONDS = 60  # d/w/m candles only change slowly - no need to refetch every loop
_htf_cache = {"ts": 0.0, "d": None, "w": None, "m": None}

# Data sources, tried in order. Binance IP-bans shared cloud IPs (HTTP 418/429/451), so every source
# has a "blocked_until" timer: once a source refuses us we STOP calling it until the ban expires
# (retrying while banned makes Binance extend the ban).
DATA_SOURCES = [
    {"name": "OKX-SWAP", "kind": "okx", "url": "https://www.okx.com/api/v5/market/candles", "blocked_until": 0.0},
    {"name": "BINANCE-FUTURES", "kind": "binance", "url": "https://fapi.binance.com/fapi/v1/klines", "blocked_until": 0.0},
]
_OKX_BARS = {"5m": "5m", "1d": "1Dutc", "1w": "1Wutc", "1M": "1Mutc"}   # UTC-aligned, same as Binance
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
data_feed = {"source": None, "last_ok": 0.0, "last_err": "", "alerted_at": 0.0}


def _block_source(src, status, body):
    """Back off after a refusal. Honours Binance's 'banned until <ms>' timestamp when present."""
    m = re.search(r"banned until (\d+)", body or "")
    if m:
        wait_until = int(m.group(1)) / 1000.0
    elif status in (418, 429):
        wait_until = time.time() + 120
    else:
        wait_until = time.time() + 30
    src["blocked_until"] = max(src["blocked_until"], wait_until)
    mins = max(0, (src["blocked_until"] - time.time())) / 60
    data_feed["last_err"] = f"{src['name']} HTTP {status}, paused {mins:.0f} min: {(body or '')[:80]}"
    print(f"[DATA ERROR] {data_feed['last_err']}")


def _fetch_rows(src, interval, limit):
    """Returns ascending rows [ts, open, high, low, close, ...] or None."""
    try:
        if src["kind"] == "okx":
            r = requests.get(src["url"], params={"instId": "BTC-USDT-SWAP", "bar": _OKX_BARS[interval], "limit": limit},
                             headers=_HEADERS, timeout=6)
            if r.status_code != 200:
                _block_source(src, r.status_code, r.text); return None
            j = r.json()
            if j.get("code") != "0" or not j.get("data"):
                _block_source(src, f"api-code {j.get('code')}", j.get("msg", "")); return None
            return [[int(x[0]), x[1], x[2], x[3], x[4]] for x in reversed(j["data"])]   # OKX is newest-first
        r = requests.get(src["url"], params={"symbol": "BTCUSDT", "interval": interval, "limit": limit},
                         headers=_HEADERS, timeout=6)
        if r.status_code != 200:
            _block_source(src, r.status_code, r.text); return None
        return r.json()
    except Exception as e:
        src["blocked_until"] = time.time() + 30
        data_feed["last_err"] = f"{src['name']} exception: {e}"
        print(f"[DATA ERROR] {data_feed['last_err']}")
        return None


def _note_source(name):
    if data_feed["source"] != name:
        print(f"[DATA] Using source: {name}")
        if data_feed["source"] is not None:
            send_telegram_safe(f"ℹ️ Data source switched to *{name}*")
    data_feed["source"] = name


def fetch_price_only():
    """Cheap, frequent call - just the latest 5m candle close price."""
    for src in DATA_SOURCES:
        if time.time() < src["blocked_until"]:
            continue
        rows = _fetch_rows(src, "5m", 1)
        if rows:
            _note_source(src["name"])
            data_feed["last_ok"] = time.time()
            return float(rows[-1][4]), rows[-1][0]
    return None, None


def fetch_htf_klines():
    """Daily/Weekly/Monthly candles - cached, refreshed only every HTF_CACHE_SECONDS.
    All three come from ONE source so the candles stay consistent with each other."""
    now = time.time()
    if _htf_cache["d"] is not None and (now - _htf_cache["ts"]) < HTF_CACHE_SECONDS:
        return _htf_cache["d"], _htf_cache["w"], _htf_cache["m"]

    for src in DATA_SOURCES:
        if now < src["blocked_until"]:
            continue
        d = _fetch_rows(src, "1d", 5)
        w = _fetch_rows(src, "1w", 3) if d else None
        m = _fetch_rows(src, "1M", 3) if w else None
        if d and w and m:
            _htf_cache.update({"d": d, "w": w, "m": m, "ts": now})
            break
    return _htf_cache["d"], _htf_cache["w"], _htf_cache["m"]


def data_watchdog():
    """If no price data arrives for 5+ minutes, tell the user on Telegram (repeat at most hourly)."""
    now = time.time()
    if data_feed["last_ok"] == 0.0:
        data_feed["last_ok"] = now   # grace period from startup
    if now - data_feed["last_ok"] > 300 and now - data_feed["alerted_at"] > 3600:
        send_telegram_safe(f"🚨 *No market data for 5+ min!* Bot cannot trade.\nLast error: {data_feed['last_err'] or 'unknown'}")
        data_feed["alerted_at"] = now


def fetch_btc_data():
    """Combines the cheap frequent price call with the cached HTF candles."""
    current_price, candle_time = fetch_price_only()
    if current_price is None:
        return None, None, None, None, None

    d_klines, w_klines, m_klines = fetch_htf_klines()
    if not d_klines or not w_klines or not m_klines:
        return None, None, None, None, None

    return current_price, candle_time, d_klines, w_klines, m_klines


def calculate_position_qty():
    """Risk = RISK_PERCENT of the CURRENT account balance (compounds as balance changes).
    Quantity is floored at the exchange's MIN_QTY."""
    risk_usd = ACCOUNT_BALANCE * (RISK_PERCENT / 100.0)
    return max(MIN_QTY, risk_usd / SL_POINTS)


status_info = {"price": None, "setup": None, "ref": None, "buy_lvl": None, "sell_lvl": None}


def compute_trigger_levels(setup, ref):
    """Zone 1 breakout levels per setup type (same numbers the entry logic uses)."""
    if setup == "2_DOJI":
        return ref + 200, ref - 200
    if setup in ("WEEKLY_DOJI", "MONTHLY_DOJI"):
        return ref + 500, ref - 500
    if setup and "STRONG_BULL" in setup:
        return ref + 500, None
    if setup and "STRONG_BEAR" in setup:
        return None, ref - 500
    if setup in ("WEAK_HIGH_WEEKLY", "WEAK_HIGH_MONTHLY"):
        return ref + 500, None
    if setup in ("WEAK_LOW_WEEKLY", "WEAK_LOW_MONTHLY"):
        return None, ref - 500
    if setup == "DICY_GREEN_WEEKLY":
        return None, ref - 500
    if setup == "DICY_RED_WEEKLY":
        return ref + 500, None
    if setup == "DICY_GREEN_MONTHLY":
        return None, ref - 1000
    if setup == "DICY_RED_MONTHLY":
        return ref + 1000, None
    return None, None


def build_status_message():
    price = status_info["price"]
    lines = [f"📡 *Bot Status ({MODE_TAG})*", ""]
    lines.append(f"💵 *Price:* ${price:.2f}" if price else f"💵 *Price:* waiting for data ({data_feed['last_err'] or 'no error yet'})")
    lines.append(f"🌐 *Data source:* {data_feed['source'] or 'none yet'}")
    setup = status_info["setup"]
    lines.append(f"🔍 *Setup:* {setup.replace('_', ' ') if setup else 'None (no entry possible)'}")
    if status_info["ref"] is not None:
        lines.append(f"📌 *Locked Ref:* ${status_info['ref']:.2f}")
    b, sl_ = status_info["buy_lvl"], status_info["sell_lvl"]
    if price and b is not None:
        lines.append(f"🟢 *Buy above:* ${b:.2f} ({b - price:+.0f} pts away)")
    if price and sl_ is not None:
        lines.append(f"🔴 *Sell below:* ${sl_:.2f} ({sl_ - price:+.0f} pts away)")
    lines.append(f"🧭 *Zone:* {base_current_zone} | *SL in zone:* {base_zone_sl_count}/{MAX_SL_PER_ZONE} | *Finished:* {event_finished}")
    if zone_lock_level is not None and base_current_zone > 1:
        lines.append(f"🔒 *Zone {base_current_zone} lock:* {zone_dir} {'above' if zone_dir == 'BUY' else 'below'} ${zone_lock_level:.2f}")
    lines.append(f"💾 *State saved in:* {state_store['backend']}")
    if current_position:
        cp = current_position
        lines.append(f"📍 *Position:* {cp['side']} @ ${cp['entry_price']:.2f} | SL ${cp['sl_price']:.2f} | TP ${cp['tp_price']:.2f}")
    else:
        lines.append("📍 *Position:* None")
    return "\n".join(lines)



def analyze_candle_structure(open_p, high_p, low_p, close_p):
    """Every weekly/monthly candle is exactly one of: DOJI (decided by body points in detect_setup),
    STRONG (body >= 80% of range), WEAK_RETEST (a wick > 50% of range), otherwise DICY (green / red)."""
    total_range = high_p - low_p
    if total_range == 0:
        return "NORMAL", 0.0

    body = abs(close_p - open_p)
    body_pct = (body / total_range) * 100
    upper_wick_pct = ((high_p - max(open_p, close_p)) / total_range) * 100
    lower_wick_pct = ((min(open_p, close_p) - low_p) / total_range) * 100

    if body_pct >= 80.0:
        return ("STRONG_BULL" if close_p >= open_p else "STRONG_BEAR"), body_pct
    if upper_wick_pct > 50.0:
        return "WEAK_HIGH", upper_wick_pct      # rejected from the high -> price tends to retest that high
    if lower_wick_pct > 50.0:
        return "WEAK_LOW", lower_wick_pct       # rejected from the low  -> price tends to retest that low
    if close_p > open_p:
        return "DICY_GREEN", body_pct
    if close_p < open_p:
        return "DICY_RED", body_pct
    return "NORMAL", body_pct


MAX_ENTRY_SLIPPAGE_PTS = 100.0   # skip a breakout entry if price is already this far past the trigger level


def detect_setup(d, w, m):
    """Returns (setup, reference_close, event_id).
    reference_close = close of the candle that FORMED the setup (daily close for 2-Day Doji,
    weekly close for weekly setups, monthly close for monthly setups).
    event_id is tied to that same candle, so an event (and its zone / SL counters) lives until
    the setup candle changes - not just until the next day."""
    day1_diff = abs(float(d[-3][1]) - float(d[-3][4]))
    day2_diff = abs(float(d[-2][1]) - float(d[-2][4]))
    weekly_dist = abs(float(w[-2][1]) - float(w[-2][4]))
    monthly_dist = abs(float(m[-2][1]) - float(m[-2][4]))

    w_type, _ = analyze_candle_structure(float(w[-2][1]), float(w[-2][2]), float(w[-2][3]), float(w[-2][4]))
    m_type, _ = analyze_candle_structure(float(m[-2][1]), float(m[-2][2]), float(m[-2][3]), float(m[-2][4]))

    d_close, w_close, m_close = float(d[-2][4]), float(w[-2][4]), float(m[-2][4])

    if day1_diff < 300.0 and day2_diff < 300.0:
        return "2_DOJI", d_close, f"2D_{d[-3][0]}_{d[-2][0]}"
    if weekly_dist <= 1200.0:
        return "WEEKLY_DOJI", w_close, f"W_{w[-2][0]}"
    if monthly_dist <= 2000.0:
        return "MONTHLY_DOJI", m_close, f"M_{m[-2][0]}"
    if w_type == "STRONG_BULL":
        return "STRONG_BULL_WEEKLY", w_close, f"W_{w[-2][0]}"
    if w_type == "STRONG_BEAR":
        return "STRONG_BEAR_WEEKLY", w_close, f"W_{w[-2][0]}"
    if m_type == "STRONG_BULL":
        return "STRONG_BULL_MONTHLY", m_close, f"M_{m[-2][0]}"
    if m_type == "STRONG_BEAR":
        return "STRONG_BEAR_MONTHLY", m_close, f"M_{m[-2][0]}"
    if w_type == "WEAK_HIGH":
        return "WEAK_HIGH_WEEKLY", w_close, f"W_{w[-2][0]}"
    if w_type == "WEAK_LOW":
        return "WEAK_LOW_WEEKLY", w_close, f"W_{w[-2][0]}"
    if w_type == "DICY_GREEN":
        return "DICY_GREEN_WEEKLY", w_close, f"W_{w[-2][0]}"
    if w_type == "DICY_RED":
        return "DICY_RED_WEEKLY", w_close, f"W_{w[-2][0]}"
    if m_type == "WEAK_HIGH":
        return "WEAK_HIGH_MONTHLY", m_close, f"M_{m[-2][0]}"
    if m_type == "WEAK_LOW":
        return "WEAK_LOW_MONTHLY", m_close, f"M_{m[-2][0]}"
    if m_type == "DICY_GREEN":
        return "DICY_GREEN_MONTHLY", m_close, f"M_{m[-2][0]}"
    if m_type == "DICY_RED":
        return "DICY_RED_MONTHLY", m_close, f"M_{m[-2][0]}"
    return None, None, "NO_SETUP"


def _candle_line(label, k):
    o, h, l, c = float(k[1]), float(k[2]), float(k[3]), float(k[4])
    rng = h - l
    body = abs(c - o)
    body_pct = (body / rng * 100) if rng else 0.0
    up_pct = ((h - max(o, c)) / rng * 100) if rng else 0.0
    lo_pct = ((min(o, c) - l) / rng * 100) if rng else 0.0
    color = "green" if c > o else ("red" if c < o else "flat")
    ts = time.strftime("%d %b %Y", time.gmtime(int(k[0]) / 1000))
    return (f"{label} [{ts}] {color}\n"
            f"  O {o:.0f}  H {h:.0f}  L {l:.0f}  C {c:.0f}\n"
            f"  body {body:.0f} pts = {body_pct:.0f}% of range | up-wick {up_pct:.0f}% | low-wick {lo_pct:.0f}%")


def build_candles_message():
    d, w, m = _htf_cache["d"], _htf_cache["w"], _htf_cache["m"]
    if not d or not w or not m:
        return "Candle data not loaded yet - try again in a minute."

    d1 = abs(float(d[-3][1]) - float(d[-3][4]))
    d2 = abs(float(d[-2][1]) - float(d[-2][4]))
    wb = abs(float(w[-2][1]) - float(w[-2][4]))
    mb = abs(float(m[-2][1]) - float(m[-2][4]))
    w_type, _ = analyze_candle_structure(float(w[-2][1]), float(w[-2][2]), float(w[-2][3]), float(w[-2][4]))
    m_type, _ = analyze_candle_structure(float(m[-2][1]), float(m[-2][2]), float(m[-2][3]), float(m[-2][4]))
    setup, ref, _eid = detect_setup(d, w, m)

    def ok(cond):
        return "YES" if cond else "no"

    lines = [
        "DAILY (last 2 closed days)",
        _candle_line("Day-1", d[-3]),
        _candle_line("Day-2", d[-2]),
        f"  2-Day Doji (both bodies < 300): day1 {d1:.0f}, day2 {d2:.0f} -> {ok(d1 < 300 and d2 < 300)}",
        "",
        "WEEKLY (last closed week)",
        _candle_line("Week", w[-2]),
        f"  Weekly Doji (body <= 1200): {wb:.0f} -> {ok(wb <= 1200)}",
        f"  Candle type: {w_type}  (Strong: body>=80% | Weak High/Low: wick >50% | else Dicy)",
        "",
        "MONTHLY (last closed month)",
        _candle_line("Month", m[-2]),
        f"  Monthly Doji (body <= 2000): {mb:.0f} -> {ok(mb <= 2000)}",
        f"  Candle type: {m_type}",
        "",
        f"FINAL SETUP: {setup or 'None'}",
    ]
    if setup:
        lines.append(f"Reference close: {ref:.2f}")
        b, sl_ = compute_trigger_levels(setup, ref)
        if b is not None:
            lines.append(f"BUY above {b:.2f}")
        if sl_ is not None:
            lines.append(f"SELL below {sl_:.2f}")
    lines.append(f"Data source: {data_feed['source'] or 'none yet'}")
    return "```\n" + "\n".join(lines) + "\n```"


def reset_event_state():
    global base_current_zone, base_zone_sl_count, base_total_trades
    global pyramid_current_zone, pyramid_zone_sl_count, pyramid_total_trades
    global active_setup_type, event_high, event_low, last_tp_hit_price, follow_through_direction, zone1_ref_level, follow_through_consumed
    global event_finished, m_invalid_alert_sent, zone_high, zone_low, zone_dir, zone_lock_level

    zone_high = zone_low = zone_dir = zone_lock_level = None
    base_current_zone = 1
    base_zone_sl_count = 0
    base_total_trades = 0

    pyramid_current_zone = 1
    pyramid_zone_sl_count = 0
    pyramid_total_trades = 0

    active_setup_type = None
    event_high = None
    event_low = None
    last_tp_hit_price = None
    follow_through_direction = None
    follow_through_consumed = False
    zone1_ref_level = None

    event_finished = False
    m_invalid_alert_sent = False


def escalate_zone_after_sl(side):
    """Called right after a BASE trade SL is registered.
    3-Zone Execution Engine: 3 SL per zone, max 9 total. When a zone is used up, the highest price
    (BUY) / lowest price (SELL) seen since that zone started is frozen as the next zone's entry level."""
    global base_current_zone, base_zone_sl_count, event_finished
    global zone_high, zone_low, zone_dir, zone_lock_level

    if base_zone_sl_count >= MAX_SL_PER_ZONE:
        if base_current_zone < MAX_ZONE:
            zone_dir = side                                   # direction never changes between zones
            zone_lock_level = zone_high if side == "BUY" else zone_low
            base_current_zone += 1
            base_zone_sl_count = 0
            zone_high = zone_low = None                       # start tracking the new zone from scratch
            word = "above" if side == "BUY" else "below"
            lvl = f"{zone_lock_level:.2f}" if zone_lock_level is not None else "n/a"
            send_telegram_safe(
                f"🧭 *ZONE SHIFT!* Moving to Zone {base_current_zone}\n"
                f"Direction: *{side} only*\n"
                f"🔒 Locked entry level: {side} {word} ${lvl}"
            )
        else:
            # Zone 3 also used up its 3 SLs -> total 9 SL reached
            event_finished = True
            send_telegram_safe(
                "🛑 *STRATEGY LOCKDOWN!*\n"
                "Max 9 SL (3 zones x 3 SL) hit. Waiting for a fresh HTF event."
            )


invalidated_event_id = None


def check_dicy_invalidation(setup, event_id, m_klines, btc_price):
    """Monthly Dicy 3000-point invalidation: the setup is cleared and blocked until a fresh HTF event."""
    global m_invalid_alert_sent, invalidated_event_id

    if setup not in ("DICY_GREEN_MONTHLY", "DICY_RED_MONTHLY") or event_id == invalidated_event_id:
        return

    monthly_open = float(m_klines[-2][1])
    hit = None
    if setup == "DICY_GREEN_MONTHLY" and btc_price >= monthly_open + DICY_INVALIDATION_PTS:
        hit = ("Dicy Green", f"+{DICY_INVALIDATION_PTS:.0f} pts above")
    elif setup == "DICY_RED_MONTHLY" and btc_price <= monthly_open - DICY_INVALIDATION_PTS:
        hit = ("Dicy Red", f"-{DICY_INVALIDATION_PTS:.0f} pts below")

    if hit:
        send_telegram_safe(f"⚠️ *{hit[0]} Trap INVALIDATED!*\nPrice moved {hit[1]} monthly open (${monthly_open:.2f}). Setup cleared until a fresh event.")
        invalidated_event_id = event_id
        m_invalid_alert_sent = True
        reset_event_state()


# ---------------------------------------------------------------------------
# STATE PERSISTENCE - zone / SL counters, locked levels and open positions survive restarts.
# Render's free disk is wiped on every redeploy/spin-down, so the primary store is Upstash Redis
# (free tier, plain HTTPS). Without UPSTASH_* env vars it falls back to a local file, which only
# survives a process crash - NOT a Render redeploy.
# ---------------------------------------------------------------------------
UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
STATE_FILE = os.environ.get("STATE_FILE", "/tmp/bot_state.json")
STATE_KEY = "btc_bot_state"
PERSIST_FIELDS = [
    "current_position", "pyramid_position", "base_zone_sl_count", "base_current_zone", "base_total_trades",
    "pyramid_zone_sl_count", "pyramid_current_zone", "pyramid_total_trades", "pyramid_done_for_trade",
    "active_setup_type", "event_finished", "m_invalid_alert_sent", "zone1_ref_level",
    "last_tp_hit_price", "follow_through_direction", "follow_through_consumed",
    "zone_high", "zone_low", "zone_dir", "zone_lock_level",
    "last_processed_event_id", "last_trade_candle_time", "last_trade_price", "invalidated_event_id",
]
state_store = {"backend": "local file only (lost on redeploy)", "last_blob": None, "last_err": "", "err_at": 0.0}


def _upstash(cmd):
    r = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"}, json=cmd, timeout=6)
    if r.status_code != 200:
        raise RuntimeError(f"Upstash HTTP {r.status_code}: {r.text[:100]}")
    return r.json().get("result")


def save_state_if_changed():
    """Called every loop; only writes when something actually changed."""
    blob = json.dumps({k: globals().get(k) for k in PERSIST_FIELDS}, sort_keys=True)
    if blob == state_store["last_blob"]:
        return
    remote_ok = True
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            _upstash(["SET", STATE_KEY, blob])
            state_store["backend"] = "Upstash Redis (survives redeploys)"
        except Exception as e:
            remote_ok = False
            state_store["last_err"] = str(e)
            if time.time() - state_store["err_at"] > 600:
                state_store["err_at"] = time.time()
                print(f"[STATE ERROR] could not save to Upstash: {e}")
                send_telegram_safe(f"⚠️ State could not be saved to Upstash: {e}")
    try:
        with open(STATE_FILE, "w") as f:
            f.write(blob)
    except Exception:
        pass
    if remote_ok:
        state_store["last_blob"] = blob


def load_state():
    """Restore state at startup (Upstash first, then local file)."""
    blob = None
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            blob = _upstash(["GET", STATE_KEY])
            state_store["backend"] = "Upstash Redis (survives redeploys)"
        except Exception as e:
            print(f"[STATE ERROR] could not read Upstash: {e}")
            send_telegram_safe(f"⚠️ Could not read saved state from Upstash: {e}")
    if blob is None:
        try:
            with open(STATE_FILE) as f:
                blob = f.read()
        except Exception:
            blob = None
    if not blob:
        print("[STATE] No saved state found - starting fresh.")
        return False
    try:
        data = json.loads(blob)
        for k in PERSIST_FIELDS:
            if k in data:
                globals()[k] = data[k]
        state_store["last_blob"] = blob
        pos = current_position["side"] if current_position else "None"
        print(f"[STATE] Restored: zone {base_current_zone}, SL {base_zone_sl_count}/3, position {pos}")
        send_telegram_safe(f"♻️ State restored: Zone {base_current_zone} | SL in zone {base_zone_sl_count}/3 | Position: {pos}"
                           + (f" | Locked {zone_dir} level: {zone_lock_level:.2f}" if zone_lock_level else ""))
        return True
    except Exception as e:
        print(f"[STATE ERROR] saved state unreadable: {e}")
        return False



def run_bot():
    global current_position, pyramid_position, ACCOUNT_BALANCE
    global base_zone_sl_count, base_current_zone, base_total_trades
    global pyramid_zone_sl_count, pyramid_current_zone, pyramid_total_trades, pyramid_done_for_trade
    global event_high, event_low, event_finished, INITIALIZED, m_invalid_alert_sent
    global last_processed_event_id, last_trade_candle_time, last_trade_price, active_setup_type
    global last_tp_hit_price, follow_through_direction, zone1_ref_level, follow_through_consumed
    global zone_high, zone_low, zone_dir, zone_lock_level

    print("🚀 Aman's Real Trading Master Bot Active...")
    send_telegram_safe(f"🚀 *Master Trading Bot Active on Render!*\n🧪 *Mode:* {MODE_TAG}")

    while True:
        try:
            btc_price, candle_time, d_klines, w_klines, m_klines = fetch_btc_data()
            if btc_price is None or not d_klines or not w_klines or not m_klines:
                data_watchdog()
                time.sleep(10)
                continue

            current_detected_setup, setup_ref_price, current_event_id = detect_setup(d_klines, w_klines, m_klines)

            if not INITIALIZED:
                print("🔄 System Initializing. Syncing HTF Event ID...")
                if last_processed_event_id is None:
                    last_processed_event_id = current_event_id
                INITIALIZED = True
                time.sleep(10)
                continue

            # --- FRESH HTF EVENT DETECTION (only when flat, no open positions) ---
            if (current_event_id != last_processed_event_id
                    and current_position is None and pyramid_position is None):
                print("🆕 New HTF Event ID detected. Resetting strategy state.")
                reset_event_state()
                last_processed_event_id = current_event_id

            status_info["price"] = btc_price
            event_high = btc_price if event_high is None else max(event_high, btc_price)
            event_low = btc_price if event_low is None else min(event_low, btc_price)
            zone_high = btc_price if zone_high is None else max(zone_high, btc_price)
            zone_low = btc_price if zone_low is None else min(zone_low, btc_price)

            # --- 1. ACTIVE POSITION MANAGEMENT & PYRAMIDING ---
            if current_position is not None:
                side = current_position['side']
                entry_p = current_position['entry_price']
                sl_p = current_position['sl_price']
                tp_p = current_position['tp_price']
                qty = current_position['qty']

                # --- A. PYRAMIDING TRIGGER (+500 PTS) ---
                if not pyramid_done_for_trade and pyramid_position is None and pyramid_total_trades < 9:
                    pyramid_trigger = False
                    if side == 'BUY' and btc_price >= (entry_p + 500.0):
                        pyramid_trigger = True
                    elif side == 'SELL' and btc_price <= (entry_p - 500.0):
                        pyramid_trigger = True

                    if pyramid_trigger:
                        pyramid_done_for_trade = True
                        p_entry = btc_price
                        p_sl = p_entry - 200.0 if side == 'BUY' else p_entry + 200.0
                        p_qty = calculate_position_qty()

                        pyramid_position = {
                            "side": side,
                            "entry_price": p_entry,
                            "sl_price": p_sl,
                            "qty": p_qty
                        }

                        if LIVE_TRADING_ENABLED:
                            try:
                                live_resp = shark_place_order(
                                    "MARKET", side, p_qty,
                                    take_profit_price=tp_p,   # same unified TP as base trade
                                    stop_loss_price=p_sl,
                                )
                                print(f"[LIVE] Pyramid order placed: {live_resp}")
                            except Exception as e:
                                send_telegram_safe(f"⚠️ *LIVE PYRAMID ORDER FAILED!*\n{e}")
                                print(f"[LIVE ERROR] Pyramid order failed: {e}")

                        msg_pyr = (f"🔺 *[{MODE_TAG}] PYRAMIDING TRADE TRIGGERED ({side})*\n\n"
                                   f"📍 *Entry Price:* ${p_entry:.2f}\n"
                                   f"🛑 *Pyramid SL:* ${p_sl:.2f}\n"
                                   f"💰 *Position Size:* {p_qty:.4f} BTC")
                        send_telegram_safe(msg_pyr)
                        time.sleep(2)

                # --- B. PYRAMIDING SL CHECK ---
                if pyramid_position is not None:
                    p_side = pyramid_position['side']
                    p_entry = pyramid_position['entry_price']
                    p_sl = pyramid_position['sl_price']
                    p_qty = pyramid_position['qty']

                    p_sl_hit = (btc_price <= p_sl) if p_side == 'BUY' else (btc_price >= p_sl)

                    if p_sl_hit:
                        loss = p_qty * abs(p_entry - p_sl)
                        ACCOUNT_BALANCE -= loss
                        pyramid_zone_sl_count += 1
                        pyramid_total_trades += 1
                        pyramid_position = None

                        send_telegram_safe(f"❌ *PYRAMID STOP LOSS HIT!*\nLoss: -${loss:.2f}")
                        time.sleep(2)

                # --- C. MAIN POSITION SL / TP CHECK ---
                if side == 'BUY':
                    max_favorable = btc_price - entry_p
                    if max_favorable >= TRAIL_TRIGGER_PTS:
                        new_sl = entry_p + TRAIL_LOCK_PTS
                        if new_sl > sl_p:
                            current_position['sl_price'] = new_sl
                            send_telegram_safe(
                                f"🛡️ *Trailing SL Updated (BUY)*\nNew SL: ${new_sl:.2f}"
                                + ("\n⚠️ NOTE: this is tracked internally only — the exchange-side "
                                   "stop from entry has NOT moved (edit-order not yet wired in)."
                                   if LIVE_TRADING_ENABLED else "")
                            )

                    if btc_price >= tp_p:
                        pnl_main = qty * (tp_p - entry_p)
                        total_pnl = pnl_main

                        if pyramid_position is not None:
                            p_pnl = pyramid_position['qty'] * (tp_p - pyramid_position['entry_price'])
                            total_pnl += p_pnl
                            pyramid_position = None

                        ACCOUNT_BALANCE += total_pnl
                        last_tp_hit_price = tp_p
                        follow_through_direction = "BUY"
                        follow_through_consumed = False

                        current_position = None
                        pyramid_done_for_trade = False

                        # Target hit -> full counter reset (per Follow-Through rule)
                        base_current_zone = 1
                        zone_high = zone_low = zone_dir = zone_lock_level = None
                        base_zone_sl_count = 0
                        base_total_trades = 0

                        send_telegram_safe(f"🎯 *TARGET HIT (BUY)!*\nTotal Profit: +${total_pnl:.2f}\nNew Balance: ${ACCOUNT_BALANCE:.2f}")
                        time.sleep(2)

                    elif btc_price <= sl_p:
                        loss_main = qty * (entry_p - sl_p)
                        total_loss = loss_main
                        base_zone_sl_count += 1
                        base_total_trades += 1

                        if pyramid_position is not None:
                            p_loss = pyramid_position['qty'] * (pyramid_position['entry_price'] - btc_price)
                            total_loss += p_loss
                            pyramid_position = None

                        ACCOUNT_BALANCE -= total_loss
                        last_tp_hit_price = None
                        follow_through_direction = None
                        follow_through_consumed = False

                        current_position = None
                        pyramid_done_for_trade = False

                        send_telegram_safe(f"❌ *STOP LOSS HIT (BUY)!*\nTotal Loss: -${total_loss:.2f}")
                        escalate_zone_after_sl('BUY')
                        time.sleep(2)

                elif side == 'SELL':
                    max_favorable = entry_p - btc_price
                    if max_favorable >= TRAIL_TRIGGER_PTS:
                        new_sl = entry_p - TRAIL_LOCK_PTS
                        if new_sl < sl_p:
                            current_position['sl_price'] = new_sl
                            send_telegram_safe(
                                f"🛡️ *Trailing SL Updated (SELL)*\nNew SL: ${new_sl:.2f}"
                                + ("\n⚠️ NOTE: this is tracked internally only — the exchange-side "
                                   "stop from entry has NOT moved (edit-order not yet wired in)."
                                   if LIVE_TRADING_ENABLED else "")
                            )

                    if btc_price <= tp_p:
                        pnl_main = qty * (entry_p - tp_p)
                        total_pnl = pnl_main

                        if pyramid_position is not None:
                            p_pnl = pyramid_position['qty'] * (pyramid_position['entry_price'] - tp_p)
                            total_pnl += p_pnl
                            pyramid_position = None

                        ACCOUNT_BALANCE += total_pnl
                        last_tp_hit_price = tp_p
                        follow_through_direction = "SELL"
                        follow_through_consumed = False

                        current_position = None
                        pyramid_done_for_trade = False

                        # Target hit -> full counter reset (per Follow-Through rule)
                        base_current_zone = 1
                        zone_high = zone_low = zone_dir = zone_lock_level = None
                        base_zone_sl_count = 0
                        base_total_trades = 0

                        send_telegram_safe(f"🎯 *TARGET HIT (SELL)!*\nTotal Profit: +${total_pnl:.2f}\nNew Balance: ${ACCOUNT_BALANCE:.2f}")
                        time.sleep(2)

                    elif btc_price >= sl_p:
                        loss_main = qty * (sl_p - entry_p)
                        total_loss = loss_main
                        base_zone_sl_count += 1
                        base_total_trades += 1

                        if pyramid_position is not None:
                            p_loss = pyramid_position['qty'] * (btc_price - pyramid_position['entry_price'])
                            total_loss += p_loss
                            pyramid_position = None

                        ACCOUNT_BALANCE -= total_loss
                        last_tp_hit_price = None
                        follow_through_direction = None
                        follow_through_consumed = False

                        current_position = None
                        pyramid_done_for_trade = False

                        send_telegram_safe(f"❌ *STOP LOSS HIT (SELL)!*\nTotal Loss: -${total_loss:.2f}")
                        escalate_zone_after_sl('SELL')
                        time.sleep(2)

            # --- 2. EVALUATE HTF SIGNALS & ENTRY TRIGGERS ---
            else:
                if active_setup_type is not None and current_detected_setup != active_setup_type:
                    reset_event_state()
                    active_setup_type = current_detected_setup

                # Check Dicy invalidation before evaluating entries
                check_dicy_invalidation(current_detected_setup, current_event_id, m_klines, btc_price)

                _ref_status = zone1_ref_level if zone1_ref_level is not None else setup_ref_price
                if base_current_zone == 1:
                    _b, _s = compute_trigger_levels(current_detected_setup, _ref_status)
                else:
                    _b = zone_lock_level if zone_dir == "BUY" else None
                    _s = zone_lock_level if zone_dir == "SELL" else None
                status_info.update({"setup": current_detected_setup, "ref": _ref_status,
                                    "buy_lvl": _b, "sell_lvl": _s})

                if not event_finished and base_total_trades < 9 and current_event_id != invalidated_event_id:
                    buy_trigger = False
                    sell_trigger = False
                    entry_reason = ""
                    if base_current_zone == 1 and zone1_ref_level is None and setup_ref_price is not None:
                        zone1_ref_level = setup_ref_price          # lock the setup candle's close
                    ref_price = zone1_ref_level if zone1_ref_level is not None else setup_ref_price
                    trigger_level = None            # exact price level the breakout fires at = our entry price
                    used_follow_through = False

                    # --- SINGLE-USE FOLLOW THROUGH LOCK ---
                    if last_tp_hit_price is not None and follow_through_direction is not None and not follow_through_consumed:
                        if follow_through_direction == "BUY" and btc_price >= (last_tp_hit_price + 200.0):
                            buy_trigger = True
                            trigger_level = last_tp_hit_price + 200.0
                            used_follow_through = True
                            entry_reason = f"Follow-Through BUY Breakout (+200 pts above Prev TP ${last_tp_hit_price:.2f})"
                        elif follow_through_direction == "SELL" and btc_price <= (last_tp_hit_price - 200.0):
                            sell_trigger = True
                            trigger_level = last_tp_hit_price - 200.0
                            used_follow_through = True
                            entry_reason = f"Follow-Through SELL Breakout (-200 pts below Prev TP ${last_tp_hit_price:.2f})"

                    # STANDARD ENTRY  (entry price = ref close +/- buffer, locked for all 3 Zone-1 trades)
                    if not buy_trigger and not sell_trigger:
                        if base_current_zone == 1 and ref_price is not None:
                            buf = None
                            allow_buy = allow_sell = True
                            if current_detected_setup == "2_DOJI":
                                buf = 200.0
                            elif current_detected_setup in ("WEEKLY_DOJI", "MONTHLY_DOJI"):
                                buf = 500.0
                            elif current_detected_setup and "STRONG_BULL" in current_detected_setup:
                                buf = 500.0; allow_sell = False
                            elif current_detected_setup and "STRONG_BEAR" in current_detected_setup:
                                buf = 500.0; allow_buy = False
                            elif current_detected_setup in ("WEAK_HIGH_WEEKLY", "WEAK_HIGH_MONTHLY"):
                                buf = 500.0; allow_sell = False    # weak high -> BUY above candle close + 500
                            elif current_detected_setup in ("WEAK_LOW_WEEKLY", "WEAK_LOW_MONTHLY"):
                                buf = 500.0; allow_buy = False     # weak low  -> SELL below candle close - 500
                            elif current_detected_setup == "DICY_GREEN_WEEKLY":
                                buf = 500.0; allow_buy = False     # SELL below weekly close - 500
                            elif current_detected_setup == "DICY_RED_WEEKLY":
                                buf = 500.0; allow_sell = False    # BUY above weekly close + 500
                            elif current_detected_setup == "DICY_GREEN_MONTHLY":
                                buf = 1000.0; allow_buy = False    # SELL below monthly close - 1000
                            elif current_detected_setup == "DICY_RED_MONTHLY":
                                buf = 1000.0; allow_sell = False   # BUY above monthly close + 1000

                            if buf is not None:
                                label = current_detected_setup.replace('_', ' ').title()
                                if allow_buy and btc_price >= ref_price + buf:
                                    buy_trigger = True; trigger_level = ref_price + buf
                                    entry_reason = f"Zone 1: {label} Breakout (+{buf:.0f} above ref ${ref_price:.2f})"
                                elif allow_sell and btc_price <= ref_price - buf:
                                    sell_trigger = True; trigger_level = ref_price - buf
                                    entry_reason = f"Zone 1: {label} Breakout (-{buf:.0f} below ref ${ref_price:.2f})"

                        elif base_current_zone in [2, 3] and zone_dir is not None and zone_lock_level is not None:
                            # Locked-level breakout, SAME direction as the setup (BUY-only or SELL-only)
                            if zone_dir == "BUY" and btc_price >= zone_lock_level:
                                buy_trigger = True; trigger_level = zone_lock_level
                                entry_reason = f"Zone {base_current_zone}: BUY above locked high ${zone_lock_level:.2f}"
                            elif zone_dir == "SELL" and btc_price <= zone_lock_level:
                                sell_trigger = True; trigger_level = zone_lock_level
                                entry_reason = f"Zone {base_current_zone}: SELL below locked low ${zone_lock_level:.2f}"

                    # Late-entry guard: if price is already far past the trigger level (e.g. right after a
                    # redeploy/restart, or a gap), skip instead of entering a stale breakout.
                    if (buy_trigger or sell_trigger) and trigger_level is not None \
                            and abs(btc_price - trigger_level) > MAX_ENTRY_SLIPPAGE_PTS:
                        print(f"[SKIP] Price {btc_price:.2f} is >{MAX_ENTRY_SLIPPAGE_PTS:.0f} pts past trigger {trigger_level:.2f}; entry skipped.")
                        buy_trigger = False
                        sell_trigger = False
                        used_follow_through = False

                    is_same_candle = (candle_time == last_trade_candle_time)
                    is_same_level = (last_trade_price is not None and abs(btc_price - last_trade_price) < 50.0)

                    if (buy_trigger or sell_trigger) and not (is_same_candle and is_same_level):
                        if current_position is not None:
                            continue

                        side = "BUY" if buy_trigger else "SELL"
                        # Entry = the breakout trigger level itself (e.g. weekly close 78,000 + 500 = 78,500).
                        # SL = entry -/+ 200, TP = entry +/- 2000. A live MARKET order may fill a few points off.
                        entry_p = trigger_level if trigger_level is not None else btc_price
                        if used_follow_through:
                            follow_through_consumed = True
                        sl_p = entry_p + 200.0 if side == "SELL" else entry_p - 200.0
                        tp_p = entry_p - 2000.0 if side == "SELL" else entry_p + 2000.0

                        qty = calculate_position_qty()

                        current_position = {
                            "side": side,
                            "entry_price": entry_p,
                            "sl_price": sl_p,
                            "tp_price": tp_p,
                            "qty": qty,
                            "reason": entry_reason
                        }

                        last_tp_hit_price = None
                        follow_through_direction = None
                        pyramid_done_for_trade = False

                        active_setup_type = current_detected_setup
                        last_processed_event_id = current_event_id
                        last_trade_candle_time = candle_time
                        last_trade_price = btc_price

                        if LIVE_TRADING_ENABLED:
                            try:
                                live_resp = shark_place_order(
                                    "MARKET", side, qty,
                                    take_profit_price=tp_p,
                                    stop_loss_price=sl_p,
                                )
                                print(f"[LIVE] Base order placed: {live_resp}")
                            except Exception as e:
                                send_telegram_safe(f"⚠️ *LIVE MAIN ORDER FAILED!*\n{e}")
                                print(f"[LIVE ERROR] Base order failed: {e}")

                        msg = (f"🚨 *[{MODE_TAG}] NEW MAIN TRADE TRIGGERED ({side})*\n\n"
                               f"📌 *Reason:* {entry_reason}\n"
                               f"🧭 *Zone:* {base_current_zone}\n"
                               f"🎯 *Entry:* ${entry_p:.2f}\n"
                               f"🛑 *SL:* ${sl_p:.2f}\n"
                               f"🎯 *TP:* ${tp_p:.2f}\n"
                               f"💰 *Qty:* {qty:.4f} BTC")

                        send_telegram_safe(msg)
                        time.sleep(2)

            save_state_if_changed()
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Price: ${btc_price:.2f} | Pos: {current_position['side'] if current_position else 'None'} | Zone: {base_current_zone} | Finished: {event_finished}")
            time.sleep(10)

        except Exception as e:
            print(f"Loop Error: {e}")
            time.sleep(10)


if __name__ == "__main__":
    threading.Thread(target=run_flask, daemon=True).start()
    threading.Thread(target=check_telegram_updates, daemon=True).start()
    load_state()
    run_bot()
