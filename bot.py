import json
import os
import requests
import time
from datetime import datetime, date, timezone
import pytz

# ============================================
# CONFIGURATION
# ============================================
TELEGRAM_TOKEN     = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID")
TWELVEDATA_API_KEY = os.environ.get("TWELVEDATA_API_KEY")

SYMBOL       = "XAU/USD"
CAPITAL      = float(os.environ.get("CAPITAL", "200"))            # account balance in $
RISK_PERCENT = float(os.environ.get("RISK_PERCENT", "2.5")) / 100   # 2.5 means 2.5% per trade
RISK_AMOUNT  = CAPITAL * RISK_PERCENT

MAX_TRADES_PER_DAY = int(os.environ.get("MAX_SIGNALS_PER_DAY", "20"))
MIN_CONFIDENCE     = 65
PIP                = 0.10                    # 1 pip on gold = $0.10
SL_PIPS            = 50                      # fixed stop loss
TP_PIPS            = [30, 60, 90, 120, 150]  # fixed targets, an equal part closes at each
PULLBACK_RANGES    = 1.0       # limit order this many average 5M candle ranges away from price
ORDER_MINUTES      = 60        # cancel the limit order if it has not filled by then
TRADING_HOURS_UTC  = (12, 16)  # new signals only from 12:00 to 16:00 UTC (London/New York)
MIN_FVG_SIZE       = 1.50   # minimum FVG gap in dollars to count
EQUAL_LEVEL_TOL    = 0.30   # dollars — how close two highs/lows must be to count as "equal"
IST                = pytz.timezone('Asia/Kolkata')

PAPER_MODE = True

# Gold contract: 1.00 lot = 100oz → $1 move = $100/lot → $1 move = $1 per 0.01 lot
USD_PER_DOLLAR_MOVE_PER_001_LOT = 1.0

# ============================================
# STATE
# ============================================
trades_today          = 0
last_trade_date       = None
last_signal_direction = None
last_signal_time      = 0
open_trades           = []   # signals still waiting to hit TP or SL
wins                  = 0
losses                = 0
partials              = 0    # reached at least TP1, then the rest closed at entry
net_r                 = 0.0  # total result in R (1R = the amount risked on a trade)
old_record            = {"wins": 0, "partials": 0, "losses": 0, "net_r": 0.0}  # versions before pullback entries
state_version         = 0

# Saved to disk so a restart does not forget open trades. On Railway the disk is
# wiped on every deploy unless a Volume is attached; its path is picked up here.
STATE_FILE = os.path.join(os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "."), "bot_state.json")
STATE_KEYS = ["trades_today", "last_trade_date", "last_signal_direction",
              "last_signal_time", "open_trades", "wins", "losses", "partials", "net_r", "old_record", "state_version"]
STATE_VERSION = 3   # raise this to start a new record; the current one moves to old_record

def save_state():
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({k: globals()[k] for k in STATE_KEYS}, f)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        print(f"State save error: {e}")

def load_state():
    global wins, losses, partials, net_r, old_record, state_version
    state_version = STATE_VERSION
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        # No saved record (disk wiped by a deploy): keep the last known result of the
        # earlier versions, 22 Dec 2026
        old_record = {"wins": 1, "partials": 0, "losses": 4, "net_r": -2.0}
        return
    except (OSError, ValueError) as e:
        print(f"State load error: {e}")
        return
    for k in STATE_KEYS:
        if k in data:
            globals()[k] = data[k]
    if data.get("state_version", 0) < STATE_VERSION:
        prev = data.get("old_record", {"wins": 0, "partials": 0, "losses": 0, "net_r": 0.0})
        old_record = {"wins": prev["wins"] + wins, "partials": prev["partials"] + partials,
                      "losses": prev["losses"] + losses, "net_r": round(prev["net_r"] + net_r, 2)}
        wins, partials, losses, net_r = 0, 0, 0, 0.0
        for t in open_trades:       # market entries sent by the earlier versions
            sent = t["sent_at"]
            t["filled_at"] = sent - sent % 60 + (60 if sent % 60 > 15 else 0)
            t["old"]       = True
        state_version = STATE_VERSION
    print(f"State restored: {len(open_trades)} open trade(s), {record_text()}")

def format_record(w, p, l, r):
    return f"{w} full win / {p} partial / {l} lost | Net {r:+.2f}R"

def record_text():
    return format_record(wins, partials, losses, net_r)

def old_record_text():
    return format_record(*(old_record[k] for k in ("wins", "partials", "losses", "net_r")))

# ============================================
# TELEGRAM
# ============================================
def send_telegram(message, reply_to=None):
    """Returns the Telegram message id, or None if it was not delivered."""
    url     = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"}
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    try:
        r = requests.post(url, json=payload, timeout=10)
        print(f"Telegram: {r.status_code}")
        if r.status_code == 200:
            return r.json()["result"]["message_id"]
    except Exception as e:
        print(f"Telegram error: {e}")
    return None

def send_photo(png, caption, reply_to=None):
    """Like send_telegram, with a picture above the text (max 1024 characters)."""
    url  = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    data = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption, "parse_mode": "HTML"}
    if reply_to:
        data["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    try:
        r = requests.post(url, data=data, files={"photo": ("trade.png", png, "image/png")}, timeout=30)
        print(f"Telegram photo: {r.status_code}")
        if r.status_code == 200:
            return r.json()["result"]["message_id"]
    except Exception as e:
        print(f"Telegram photo error: {type(e).__name__}")
    return None

def trade_chart(trade, candles):
    """PNG of the trade, or None: a chart problem must never stop a trade message."""
    try:
        from chart import draw_trade
        return draw_trade(dict(trade, paper=PAPER_MODE), candles, PIP)
    except Exception as e:
        print(f"Chart error: {type(e).__name__}: {e}")
        return None

# ============================================
# FETCH CANDLES
# ============================================
def get_candles(interval="5min", outputsize=100):
    url    = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": SYMBOL, "interval": interval,
        "outputsize": outputsize, "apikey": TWELVEDATA_API_KEY, "format": "JSON",
        "timezone": "UTC"
    }
    try:
        r    = requests.get(url, params=params, timeout=15)
        data = r.json()
        if "values" not in data:
            print(f"API Error: {data}")
            return None
        candles = []
        for c in reversed(data["values"]):
            candles.append({
                "time": c["datetime"], "open": float(c["open"]),
                "high": float(c["high"]), "low": float(c["low"]),
                "close": float(c["close"])
            })
        return candles
    except Exception as e:
        print(f"Candle fetch error: {e}")
        return None

def candle_ts(candle):
    return datetime.strptime(candle["time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()

def finished(candles, seconds):
    """Drops the candle that is still forming."""
    return [c for c in candles if candle_ts(c) + seconds <= time.time()]

cached_15m = []

def get_finished_15m():
    """Finished 15M candles, requested again only once a new one has closed."""
    global cached_15m
    newest_due = time.time() // 900 * 900 - 900
    if not cached_15m or candle_ts(cached_15m[-1]) < newest_due:
        time.sleep(3)
        candles = get_candles("15min", 100)
        if not candles:
            return None
        cached_15m = finished(candles, 900)
    return cached_15m

# ============================================
# SWING HIGH / LOW DETECTION
# ============================================
def find_swing_highs(candles, lookback=3):
    swings = []
    for i in range(lookback, len(candles) - lookback):
        if all(candles[i]["high"] >= candles[i-j]["high"] and
               candles[i]["high"] >= candles[i+j]["high"]
               for j in range(1, lookback+1)):
            swings.append((i, candles[i]["high"]))
    return swings

def find_swing_lows(candles, lookback=3):
    swings = []
    for i in range(lookback, len(candles) - lookback):
        if all(candles[i]["low"] <= candles[i-j]["low"] and
               candles[i]["low"] <= candles[i+j]["low"]
               for j in range(1, lookback+1)):
            swings.append((i, candles[i]["low"]))
    return swings

# ============================================
# MARKET STRUCTURE — BOS & CHoCH
# ============================================
def analyze_structure_bos(candles):
    """
    Returns (bias, bos_type, choch)
    bias    = "BULLISH" | "BEARISH" | "NEUTRAL"
    bos_type = "BOS" | "CHoCH" | None
    """
    if len(candles) < 20:
        return "NEUTRAL", None, False

    swing_highs = find_swing_highs(candles[-60:], lookback=3)
    swing_lows  = find_swing_lows(candles[-60:],  lookback=3)

    if len(swing_highs) < 2 or len(swing_lows) < 2:
        return "NEUTRAL", None, False

    curr_price = candles[-1]["close"]
    last_sh    = swing_highs[-1][1]
    last_sl    = swing_lows[-1][1]
    prev_sh    = swing_highs[-2][1]
    prev_sl    = swing_lows[-2][1]

    # EMA trend bias
    closes   = [c["close"] for c in candles]
    ema_fast = sum(closes[-10:]) / 10
    ema_slow = sum(closes[-30:]) / 30
    ema_bias = "BULLISH" if ema_fast > ema_slow else "BEARISH"

    # BOS: price breaks above last swing high = bullish BOS
    #      price breaks below last swing low  = bearish BOS
    bullish_bos = curr_price > last_sh
    bearish_bos = curr_price < last_sl

    # CHoCH: structural reversal
    # Bullish CHoCH: was bearish trend (lower highs), now breaks above last swing high
    was_bearish  = last_sh < prev_sh and last_sl < prev_sl
    was_bullish  = last_sh > prev_sh and last_sl > prev_sl
    bullish_choch = was_bearish and bullish_bos
    bearish_choch = was_bullish and bearish_bos

    if bullish_choch:
        return "BULLISH", "CHoCH", True
    elif bearish_choch:
        return "BEARISH", "CHoCH", True
    elif bullish_bos and ema_bias == "BULLISH" and last_sh > prev_sh:
        return "BULLISH", "BOS", False
    elif bearish_bos and ema_bias == "BEARISH" and last_sl < prev_sl:
        return "BEARISH", "BOS", False
    elif ema_bias == "BULLISH" and last_sh > prev_sh and last_sl > prev_sl:
        return "BULLISH", None, False
    elif ema_bias == "BEARISH" and last_sh < prev_sh and last_sl < prev_sl:
        return "BEARISH", None, False
    else:
        return "NEUTRAL", None, False

# ============================================
# ORDER BLOCK DETECTION
# ============================================
def detect_order_block(candles, bias):
    """
    Bullish OB: last bearish (red) candle before a strong bullish impulse
    Bearish OB: last bullish (green) candle before a strong bearish impulse
    Returns (ob_high, ob_low, price_in_ob) or (None, None, False)
    """
    if len(candles) < 10:
        return None, None, False

    curr_price = candles[-1]["close"]

    if bias == "BULLISH":
        # Find last bearish candle followed by bullish impulse
        for i in range(len(candles)-3, max(len(candles)-20, 3), -1):
            c = candles[i]
            # Bearish candle
            if c["close"] < c["open"]:
                # Check if next 2 candles moved up strongly (impulse)
                next_closes = [candles[i+j]["close"] for j in range(1, 3) if i+j < len(candles)]
                if next_closes and max(next_closes) > c["high"]:
                    ob_high = c["high"]
                    ob_low  = c["low"]
                    price_in_ob = ob_low <= curr_price <= ob_high
                    return ob_high, ob_low, price_in_ob

    elif bias == "BEARISH":
        # Find last bullish candle followed by bearish impulse
        for i in range(len(candles)-3, max(len(candles)-20, 3), -1):
            c = candles[i]
            # Bullish candle
            if c["close"] > c["open"]:
                # Check if next 2 candles moved down strongly (impulse)
                next_closes = [candles[i+j]["close"] for j in range(1, 3) if i+j < len(candles)]
                if next_closes and min(next_closes) < c["low"]:
                    ob_high = c["high"]
                    ob_low  = c["low"]
                    price_in_ob = ob_low <= curr_price <= ob_high
                    return ob_high, ob_low, price_in_ob

    return None, None, False

# ============================================
# EQUAL HIGHS / EQUAL LOWS (LIQUIDITY ZONES)
# ============================================
def detect_liquidity_zones(candles):
    """
    Equal highs = buy-side liquidity (stops sitting above)
    Equal lows  = sell-side liquidity (stops sitting below)
    Returns (equal_highs, equal_lows, swept_high, swept_low)
    """
    if len(candles) < 10:
        return False, False, False, False

    recent      = candles[-30:]
    curr_price  = candles[-1]["close"]
    highs       = [c["high"] for c in recent[:-2]]
    lows        = [c["low"]  for c in recent[:-2]]
    last_high   = candles[-1]["high"]
    last_low    = candles[-1]["low"]

    # Find equal highs (within tolerance)
    equal_highs = False
    swept_high  = False
    for i in range(len(highs)):
        for j in range(i+1, len(highs)):
            if abs(highs[i] - highs[j]) <= EQUAL_LEVEL_TOL:
                equal_highs = True
                # Swept = current candle wick went above those equal highs
                if last_high > max(highs[i], highs[j]):
                    swept_high = True

    # Find equal lows (within tolerance)
    equal_lows = False
    swept_low  = False
    for i in range(len(lows)):
        for j in range(i+1, len(lows)):
            if abs(lows[i] - lows[j]) <= EQUAL_LEVEL_TOL:
                equal_lows = True
                if last_low < min(lows[i], lows[j]):
                    swept_low = True

    return equal_highs, equal_lows, swept_high, swept_low

# ============================================
# IMPROVED FVG WITH SIZE FILTER
# ============================================
def detect_fvg(candles):
    """
    Checks last 10 candle triplets for any unfilled FVG
    with minimum size filter to remove noise.
    """
    if len(candles) < 3:
        return None, 0

    # Check multiple recent candle triplets, not just the last 3
    for i in range(len(candles)-3, max(len(candles)-10, 0), -1):
        c1 = candles[i]
        c2 = candles[i+1]
        c3 = candles[i+2]

        # Bullish FVG: gap between c1 high and c3 low
        if c1["high"] < c3["low"]:
            gap_size = c3["low"] - c1["high"]
            if gap_size >= MIN_FVG_SIZE:
                # Check if still unfilled (current price hasn't gone back into gap)
                curr = candles[-1]["close"]
                if curr > c1["high"]:  # price still above the gap
                    return "BULLISH_FVG", 1

        # Bearish FVG: gap between c1 low and c3 high
        if c1["low"] > c3["high"]:
            gap_size = c1["low"] - c3["high"]
            if gap_size >= MIN_FVG_SIZE:
                curr = candles[-1]["close"]
                if curr < c1["low"]:  # price still below the gap
                    return "BEARISH_FVG", 1

    return None, 0

# ============================================
# IMPROVED LIQUIDITY GRAB
# ============================================
def detect_liquidity_grab(candles):
    """
    Spike above recent high then close back below = bearish grab
    Spike below recent low then close back above  = bullish grab
    Uses dollar-based wick size instead of body ratio
    to handle doji candles correctly.
    """
    if len(candles) < 10:
        return None, 0

    recent       = candles[-10:]
    prev         = candles[-2]
    curr         = candles[-1]
    recent_highs = [c["high"] for c in recent[:-2]]
    recent_lows  = [c["low"]  for c in recent[:-2]]

    if not recent_highs or not recent_lows:
        return None, 0

    max_high = max(recent_highs)
    min_low  = min(recent_lows)
    grab     = None
    score    = 0

    # Bearish grab: wick above recent high, closed back below
    if prev["high"] > max_high:
        wick_size = prev["high"] - max(prev["open"], prev["close"])
        if wick_size >= 1.0:  # minimum $1 wick to count
            if curr["close"] < curr["open"]:
                grab  = "BEARISH_GRAB"
                score = 2

    # Bullish grab: wick below recent low, closed back above
    if prev["low"] < min_low:
        wick_size = min(prev["open"], prev["close"]) - prev["low"]
        if wick_size >= 1.0:  # minimum $1 wick to count
            if curr["close"] > curr["open"]:
                grab  = "BULLISH_GRAB"
                score = 2

    return grab, score

# ============================================
# CANDLESTICK PATTERN
# ============================================
def check_candle_pattern(candles):
    if len(candles) < 2:
        return None, 0

    c2 = candles[-2]
    c3 = candles[-1]

    if (c2["open"] < c2["close"] and c3["open"] > c3["close"] and
            c3["open"] >= c2["close"] and c3["close"] <= c2["open"]):
        return "BEARISH_ENGULF", 2
    elif (c2["open"] > c2["close"] and c3["open"] < c3["close"] and
            c3["open"] <= c2["close"] and c3["close"] >= c2["open"]):
        return "BULLISH_ENGULF", 2
    elif (c3["high"] - max(c3["open"], c3["close"]) >
            2 * abs(c3["open"] - c3["close"]) and
            abs(c3["open"] - c3["close"]) > 0):
        return "SHOOTING_STAR", 1
    elif (min(c3["open"], c3["close"]) - c3["low"] >
            2 * abs(c3["open"] - c3["close"]) and
            abs(c3["open"] - c3["close"]) > 0):
        return "HAMMER", 1

    return None, 0

# ============================================
# RSI
# ============================================
def calculate_rsi(candles, period=14):
    if len(candles) < period + 1:
        return 50
    closes   = [c["close"] for c in candles[-(period+1):]]
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i-1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    if avg_l == 0:
        return 100
    return round(100 - (100 / (1 + avg_g / avg_l)), 2)

def average_range(candles, period=14):
    """Average true range of the last candles, in dollars."""
    pairs = list(zip(candles[-period-1:-1], candles[-period:]))
    return sum(max(c["high"] - c["low"], abs(c["high"] - p["close"]), abs(c["low"] - p["close"]))
               for p, c in pairs) / len(pairs)

def in_trading_hours():
    return TRADING_HOURS_UTC[0] <= time.gmtime(time.time()).tm_hour < TRADING_HOURS_UTC[1]

# ============================================
# CALCULATE LOTS
# ============================================
def calculate_lots(sl_dollars):
    """Rounds down so the risk never exceeds RISK_AMOUNT. Not safe = even 0.01 lot is too much."""
    if sl_dollars <= 0:
        return 0.01, 0, False
    units = int(RISK_AMOUNT / (sl_dollars * USD_PER_DOLLAR_MOVE_PER_001_LOT) + 1e-9)
    units = min(units, 50)   # max 0.50 lot
    if units < 1:
        return 0.01, round(sl_dollars * USD_PER_DOLLAR_MOVE_PER_001_LOT, 2), False
    risk = sl_dollars * units * USD_PER_DOLLAR_MOVE_PER_001_LOT
    return units / 100, round(risk, 2), True

# ============================================
# MAIN SIGNAL ENGINE — FULL SMC STRATEGY
# ============================================
def generate_signal(candles_5m, candles_15m):
    if not candles_5m or not candles_15m:
        return None

    curr_price = candles_5m[-1]["close"]

    # --- 15M HIGHER TIMEFRAME BIAS (non-negotiable gate) ---
    tf_bias, bos_type, choch = analyze_structure_bos(candles_15m)

    # GATE: if 15M is NEUTRAL, no trade — no higher-TF confirmation
    if tf_bias == "NEUTRAL":
        print(f"Price: {curr_price:.2f} | 15M = NEUTRAL — no trade")
        return None

    # --- 5M ANALYSIS ---
    m5_bias, m5_bos, m5_choch = analyze_structure_bos(candles_5m)
    ob_high, ob_low, price_in_ob = detect_order_block(candles_5m, tf_bias)
    eq_highs, eq_lows, swept_high, swept_low = detect_liquidity_zones(candles_5m)
    liquidity, liq_score = detect_liquidity_grab(candles_5m)
    fvg, fvg_score       = detect_fvg(candles_5m)
    pattern, pat_score   = check_candle_pattern(candles_5m)
    rsi                  = calculate_rsi(candles_5m)

    print(f"\n--- ANALYSIS ---")
    print(f"Price:       {curr_price:.2f}")
    print(f"15M Bias:    {tf_bias} | BOS: {bos_type} | CHoCH: {choch}")
    print(f"M5 Bias:     {m5_bias} | BOS: {m5_bos}")
    print(f"Order Block: high={ob_high} low={ob_low} in_ob={price_in_ob}")
    print(f"Eq Highs:    {eq_highs} swept={swept_high}")
    print(f"Eq Lows:     {eq_lows}  swept={swept_low}")
    print(f"Liquidity:   {liquidity}")
    print(f"FVG:         {fvg}")
    print(f"Pattern:     {pattern}")
    print(f"RSI:         {rsi}")

    # --- SCORING ---
    long_score,  long_reasons  = 0, []
    short_score, short_reasons = 0, []

    # 15M structure (highest weight — non-negotiable direction)
    if tf_bias == "BULLISH":
        long_score += 30
        long_reasons.append(f"15M Bullish ({bos_type or 'trend'}{'+ CHoCH' if choch else ''})")
    elif tf_bias == "BEARISH":
        short_score += 30
        short_reasons.append(f"15M Bearish ({bos_type or 'trend'}{'+ CHoCH' if choch else ''})")

    # CHoCH bonus (reversal signal = higher conviction)
    if choch and tf_bias == "BULLISH":
        long_score += 10
        long_reasons.append("15M CHoCH Reversal")
    elif choch and tf_bias == "BEARISH":
        short_score += 10
        short_reasons.append("15M CHoCH Reversal")

    # 5M structure alignment
    if m5_bias == "BULLISH":
        long_score += 15
        long_reasons.append(f"M5 Bullish{' BOS' if m5_bos else ''}")
    elif m5_bias == "BEARISH":
        short_score += 15
        short_reasons.append(f"M5 Bearish{' BOS' if m5_bos else ''}")

    # Order block
    if price_in_ob and tf_bias == "BULLISH":
        long_score += 20
        long_reasons.append("Price in Bullish Order Block")
    elif price_in_ob and tf_bias == "BEARISH":
        short_score += 20
        short_reasons.append("Price in Bearish Order Block")

    # Liquidity sweep (stop hunt then reversal)
    if swept_low and tf_bias == "BULLISH":
        long_score += 15
        long_reasons.append("Equal Lows Swept (Buy-side liquidity taken)")
    if swept_high and tf_bias == "BEARISH":
        short_score += 15
        short_reasons.append("Equal Highs Swept (Sell-side liquidity taken)")

    # Liquidity grab (wick-based)
    if liquidity == "BULLISH_GRAB":
        long_score += 10
        long_reasons.append("Bullish Liquidity Grab")
    elif liquidity == "BEARISH_GRAB":
        short_score += 10
        short_reasons.append("Bearish Liquidity Grab")

    # FVG
    if fvg == "BULLISH_FVG":
        long_score += 10
        long_reasons.append(f"Bullish FVG (≥${MIN_FVG_SIZE})")
    elif fvg == "BEARISH_FVG":
        short_score += 10
        short_reasons.append(f"Bearish FVG (≥${MIN_FVG_SIZE})")

    # Candlestick pattern
    if pattern in ["BULLISH_ENGULF", "HAMMER"]:
        long_score += pat_score * 5
        long_reasons.append(f"Pattern: {pattern}")
    elif pattern in ["BEARISH_ENGULF", "SHOOTING_STAR"]:
        short_score += pat_score * 5
        short_reasons.append(f"Pattern: {pattern}")

    # RSI
    if rsi < 35:
        long_score += 8
        long_reasons.append(f"RSI Oversold ({rsi})")
    elif rsi > 65:
        short_score += 8
        short_reasons.append(f"RSI Overbought ({rsi})")

    print(f"Long: {long_score} | Short: {short_score} | Need: {MIN_CONFIDENCE}+")

    # --- DETERMINE SIGNAL ---
    signal, score, reasons = None, 0, []

    if long_score > short_score and long_score >= MIN_CONFIDENCE and tf_bias == "BULLISH":
        signal  = "LONG"
        score   = min(long_score, 99)
        reasons = long_reasons
    elif short_score > long_score and short_score >= MIN_CONFIDENCE and tf_bias == "BEARISH":
        signal  = "SHORT"
        score   = min(short_score, 99)
        reasons = short_reasons

    if not signal:
        print("No signal.")
        return None

    sl_dollars = SL_PIPS * PIP

    lots, actual_risk, is_safe = calculate_lots(sl_dollars)

    if not is_safe:
        print(f"{signal} signal skipped: stop is ${sl_dollars:.2f}, so 0.01 lot risks "
              f"${actual_risk:.2f} (limit ${RISK_AMOUNT:.2f}).")
        return None

    return {
        "signal":        signal,
        "price":         curr_price,
        "pullback":      round(average_range(candles_5m) * PULLBACK_RANGES, 2),
        "sl_dollars":    round(sl_dollars, 2),
        "lots":          lots,
        "potential_loss": actual_risk,
        "confidence":    score,
        "reasons":       reasons,
        "rsi":           rsi,
        "tf_bias":       tf_bias,
        "bos_type":      bos_type or "None",
        "choch":         choch,
        "ob_high":       ob_high,
        "ob_low":        ob_low,
        "price_in_ob":   price_in_ob,
        "eq_highs":      eq_highs,
        "eq_lows":       eq_lows,
        "swept_high":    swept_high,
        "swept_low":     swept_low,
        "liquidity":     liquidity or "None",
        "fvg":           fvg or "None",
        "pattern":       pattern or "None"
    }

# ============================================
# FORMAT & SEND SIGNAL
# ============================================
def send_signal(sig, candles=None):
    direction = "🟢 LONG (BUY)" if sig["signal"] == "LONG" else "🔴 SHORT (SELL)"
    emoji     = "📈" if sig["signal"] == "LONG" else "📉"

    sign     = 1 if sig["signal"] == "LONG" else -1
    entry    = round(sig["price"] - sign * sig["pullback"], 2)
    expires  = time.time() // 300 * 300 + ORDER_MINUTES * 60
    order    = "BUY LIMIT" if sign > 0 else "SELL LIMIT"
    sl_price = entry - sign * SL_PIPS * PIP
    tps      = [round(entry + sign * pips * PIP, 2) for pips in TP_PIPS]
    tp_lines = "\n".join(f"🎯 <b>TP{i}:</b> {tp:.2f} ({pips} pips)"
                         for i, (tp, pips) in enumerate(zip(tps, TP_PIPS), 1))
    n = len(TP_PIPS)
    if round(sig["lots"] * 100) >= n:
        plan = f"Close 1/{n} at each TP. Move the stop to entry after TP1."
    else:
        plan = (f"{sig['lots']:.2f} lot can't be split {n} ways: choose your TP(s). Move the stop to entry "
                f"after TP1. The bot's record assumes 1/{n} closed at each TP.")

    reasons_text = "\n".join([f"  ✅ {r}" for r in sig["reasons"]])
    now_ist      = datetime.now(IST).strftime('%d %b %Y %H:%M IST')
    mode_banner  = (
        "🧪 <b>PAPER SIGNAL — NOT EXECUTED</b>\n<i>Review only.</i>\n\n"
        if PAPER_MODE else "⚡ <b>LIVE SIGNAL</b>\n\n"
    )

    ob_text = (
        f"📦 <b>Order Block:</b> {sig['ob_low']:.2f} - {sig['ob_high']:.2f} "
        f"{'✅ Price inside OB' if sig['price_in_ob'] else ''}\n"
        if sig["ob_high"] else ""
    )
    liq_text = ""
    if sig["swept_high"]:
        liq_text = "💧 <b>Liquidity:</b> Equal Highs swept (stop hunt confirmed)\n"
    elif sig["swept_low"]:
        liq_text = "💧 <b>Liquidity:</b> Equal Lows swept (stop hunt confirmed)\n"

    msg = f"""{mode_banner}⚔️ <b>XAUUSD PENDING ORDER</b> {emoji}
━━━━━━━━━━━━━━━━━━━━
📊 <b>Direction:</b> {direction}
⏳ <b>Place {order} at:</b> {entry:.2f}
📍 <b>Price now:</b> {sig["price"]:.2f} — do not enter at market
⌛ <b>Cancel if not filled by:</b> {datetime.fromtimestamp(expires, timezone.utc):%H:%M} UTC ({ORDER_MINUTES} min)
🛑 <b>Stop Loss:</b> {sl_price:.2f} ({SL_PIPS} pips)
{tp_lines}
📦 <b>Lots:</b> {sig["lots"]}
⚖️ <b>R:R:</b> 1:{TP_PIPS[-1] / SL_PIPS:g} at TP{n}
📝 <b>Plan:</b> {plan}
🎯 <b>Confidence:</b> {sig["confidence"]}%
💵 <b>Max Risk:</b> ~${sig["potential_loss"]:.2f}
━━━━━━━━━━━━━━━━━━━━
📋 <b>WHY THIS TRADE:</b>
{reasons_text}

📈 <b>15M Bias:</b> {sig["tf_bias"]} | {sig["bos_type"]}{'+ CHoCH🔄' if sig["choch"] else ''}
{ob_text}{liq_text}📊 <b>FVG:</b> {sig["fvg"]}
🕯 <b>Pattern:</b> {sig["pattern"]}
📉 <b>RSI:</b> {sig["rsi"]}
━━━━━━━━━━━━━━━━━━━━
🕐 {now_ist}
⚠️ <i>Max {MAX_TRADES_PER_DAY} signals/day. Verify spread before acting.</i>"""

    message_id = send_telegram(msg)
    if message_id is None:
        print("Signal not delivered — not counted or tracked.")
        return None
    print(f"✅ Signal: {order} @ {entry} (price {sig['price']}) | "
          f"Conf: {sig['confidence']}% | Risk: ${sig['potential_loss']:.2f}")
    trade = {
        "signal": sig["signal"], "entry": entry, "filled_at": None, "expires": expires,
        "sl": round(sl_price, 2), "tps": tps, "hits": 0, "last_tp": None,
        "message_id": message_id, "sent_at": time.time(), "checked": time.time()
    }
    # The text goes first, so a chart problem can never hold back a signal
    png = trade_chart(trade, candles) if candles else None
    if png:
        send_photo(png, f"📍 <b>{order} {entry:.2f}</b> — waiting for price to reach entry", message_id)
    return trade

# ============================================
# TRACK OPEN TRADES (TPs / SL)
# ============================================
# Plan: an equal part closes at each TP. After TP1 the stop moves to entry.
def replay(trade, candles):
    """
    Walks finished 1M candles in order. Returns (hits, last_tp_candle, result, result_candle);
    result is "FULL", "BE", "SL" or None (still open).
    If one minute touches both the stop and a target, the stop is assumed first.
    """
    sign  = 1 if trade["signal"] == "LONG" else -1
    entry = trade["entry"]
    # Measured as profit in $, so LONG and SHORT work the same
    sl    = (trade["sl"] - entry) * sign
    tps   = [(tp - entry) * sign for tp in trade["tps"]]
    hits, tp_candle = trade["hits"], None
    for c in candles:
        best  = (c["high"] - entry if sign > 0 else entry - c["low"]) + 1e-6
        worst = (c["low"] - entry if sign > 0 else entry - c["high"]) - 1e-6
        if hits == 0 and worst <= sl:
            return hits, tp_candle, "SL", c
        if hits > 0 and worst <= 0:
            return hits, tp_candle, "BE", c
        first = hits == 0
        while hits < len(tps) and best >= tps[hits]:
            hits, tp_candle = hits + 1, c
        if hits == len(tps):
            return hits, tp_candle, "FULL", c
        if first and hits and (c["close"] - entry) * sign <= 0:   # fell back within the minute
            return hits, tp_candle, "BE", c
    return hits, tp_candle, None, None

def result_r(trade, hits, result):
    """Result in R with an equal part closed at each TP that was hit."""
    if result == "SL":
        return -1.0
    risk = abs(trade["entry"] - trade["sl"])
    return round(sum(abs(tp - trade["entry"]) for tp in trade["tps"][:hits]) / risk / len(trade["tps"]), 2)

def level_touched(trade, candles):
    """Cheap 5M check, so 1M prices are only requested when something may have happened."""
    is_long = trade["signal"] == "LONG"
    if trade["filled_at"] is None:
        return any(candle_ts(c) + 300 > trade["sent_at"] and candle_ts(c) < trade["expires"]
                   and (c["low"] <= trade["entry"] if is_long else c["high"] >= trade["entry"])
                   for c in candles)
    stop    = trade["entry"] if trade["hits"] else trade["sl"]
    target  = trade["tps"][trade["hits"]]
    for c in candles:
        end = candle_ts(c) + 300
        # Skip candles already checked (10 min overlap, as prices can arrive late)
        if end <= trade["sent_at"] or end + 600 <= trade["checked"]:
            continue
        if (c["low"] <= stop or c["high"] >= target) if is_long else (c["high"] >= stop or c["low"] <= target):
            return True
    return False

def replay_start(trade):
    if trade["last_tp"] is not None:
        return trade["last_tp"] + 60
    if trade["filled_at"] is not None:
        return trade["filled_at"]
    # The minute the order was sent, or the next one if it was well under way
    sent = trade["sent_at"]
    return sent - sent % 60 + (60 if sent % 60 > 15 else 0)

def order_name(trade):
    return "BUY LIMIT" if trade["signal"] == "LONG" else "SELL LIMIT"

def check_fill(trade, minute_candles, candles):
    """Announces that the pending order filled. Returns False if it is still pending."""
    is_long = trade["signal"] == "LONG"
    start   = replay_start(trade)
    for c in minute_candles:
        if start <= candle_ts(c) < trade["expires"] and (
                c["low"] <= trade["entry"] if is_long else c["high"] >= trade["entry"]):
            text = (
                f"🟦 <b>ORDER FILLED — {order_name(trade)} {trade['entry']:.2f}</b>\n"
                f"{'🧪 <i>Paper trade — not a real order</i>' if PAPER_MODE else ''}\n\n"
                f"🛑 <b>Stop Loss:</b> {trade['sl']:.2f}\n🎯 <b>TP1:</b> {trade['tps'][0]:.2f}\n{hit_text(c)}"
            )
            png  = trade_chart(dict(trade, filled_at=candle_ts(c)), candles)
            sent = send_photo(png, text, trade["message_id"]) if png else None
            if sent is None and send_telegram(text, reply_to=trade["message_id"]) is None:
                return False
            trade["filled_at"] = candle_ts(c)
            print(f"Order filled: {order_name(trade)} @ {trade['entry']}")
            return True
    return False

def order_expired(trade, candles):
    """True once the order's time is up and prices for its last 5 minutes have arrived."""
    now = time.time()
    if trade["filled_at"] is not None or now < trade["expires"]:
        return False
    if candle_ts(candles[-1]) < trade["expires"] - 300 and now < trade["expires"] + 900:
        return False
    return send_telegram(
        f"⌛ <b>ORDER EXPIRED — CANCEL {order_name(trade)} {trade['entry']:.2f}</b>\n"
        f"Price did not pull back within {ORDER_MINUTES} minutes. No trade, not counted in the record.",
        reply_to=trade["message_id"]
    ) is not None

def hit_text(c):
    return f"🕐 <b>Hit at:</b> {c['time'][11:16]} UTC (1M high {c['high']:.2f} / low {c['low']:.2f})"

def tp_names(first, last):
    return f"TP{first}" if first == last else f"TP{first}-TP{last}"

def process_trade(trade, minute_candles, candles):
    """Announces new TPs / the final result. Returns True once the trade is closed."""
    global wins, losses, partials, net_r, old_record
    if trade["filled_at"] is None and not check_fill(trade, minute_candles, candles):
        return False
    start = replay_start(trade)
    walk  = [c for c in minute_candles if candle_ts(c) >= start]
    if walk and candle_ts(walk[0]) == trade["filled_at"] and not trade.get("old"):
        # In the minute the order filled, a target may have been touched before the fill,
        # so only the stop counts
        side_hit = "high" if trade["signal"] == "LONG" else "low"
        walk[0]  = dict(walk[0], **{side_hit: trade["entry"]})
    hits, tp_candle, result, hit = replay(trade, walk)
    n     = len(trade["tps"])
    side  = "LONG (BUY)" if trade["signal"] == "LONG" else "SHORT (SELL)"
    paper = "🧪 <i>Paper result — not a real trade</i>\n" if PAPER_MODE else ""
    head  = f"📊 <b>XAUUSD {side}</b>\n💰 <b>Entry:</b> {trade['entry']:.2f}\n"

    if result is None:
        if hits > trade["hits"]:
            reminder = (f"⚠️ <b>REMINDER: MOVE YOUR STOP LOSS TO BREAKEVEN ({trade['entry']:.2f}) NOW</b>\n"
                        f"If price is already back at entry, close the rest.\n" if trade["hits"] == 0
                        else f"🛡 Stop stays at breakeven ({trade['entry']:.2f}).\n")
            if send_telegram(
                f"🎯 <b>{tp_names(trade['hits'] + 1, hits)} HIT</b>\n{paper}\n{head}"
                f"🏁 <b>TP{hits}:</b> {trade['tps'][hits - 1]:.2f}\n{hit_text(tp_candle)}\n"
                f"💵 <b>Locked in:</b> {result_r(trade, hits, None):+.2f}R\n\n"
                f"{reminder}Next: TP{hits + 1} at {trade['tps'][hits]:.2f}",
                reply_to=trade["message_id"]
            ) is None:
                return False
            trade["hits"], trade["last_tp"] = hits, candle_ts(tp_candle)
            print(f"TP{hits} hit: {trade['signal']} @ {trade['entry']}")
        trade["checked"] = time.time()
        return False

    if result == "SL":
        title, exit_px = "❌ <b>STOP LOSS HIT — TRADE LOST</b>", trade["sl"]
    elif result == "BE":
        title   = f"⚖️ <b>PARTIAL WIN — {tp_names(1, hits)} HIT, REST CLOSED AT ENTRY</b>"
        exit_px = trade["entry"]
    else:
        title   = f"✅ <b>ALL {n} TPs HIT — FULL WIN</b>" if n > 1 else "✅ <b>TAKE PROFIT HIT — TRADE WON</b>"
        exit_px = trade["tps"][-1]
    r     = result_r(trade, hits, result)
    old   = trade.get("old", False)   # sent before the fixed levels: goes in the old record
    w, p, l, total = [old_record[k] for k in ("wins", "partials", "losses", "net_r")] if old else (
        wins, partials, losses, net_r)
    w, p, l, total = w + (result == "FULL"), p + (result == "BE"), l + (result == "SL"), round(total + r, 2)
    record = format_record(w, p, l, total)
    if send_telegram(
        f"{title}\n{paper}\n{head}"
        f"🏁 <b>Final exit:</b> {exit_px:.2f}\n{hit_text(hit)}\n"
        f"💵 <b>Result:</b> {r:+.2f}R\n\n"
        f"📒 <b>{'Record (earlier versions)' if old else 'Record'}:</b> {record}",
        reply_to=trade["message_id"]
    ) is None:
        return False   # not delivered — try again next check
    if old:
        old_record = {"wins": w, "partials": p, "losses": l, "net_r": total}
    else:
        wins, partials, losses, net_r = w, p, l, total
    print(f"Trade closed: {result} {trade['signal']} @ {trade['entry']} | {record}")
    return True

def update_open_trades(candles):
    global open_trades
    touched = [t for t in open_trades if level_touched(t, candles)]
    for t in open_trades:
        if t not in touched:
            t["checked"] = time.time()
    if touched:
        # One request covers every trade, to stay inside the free TwelveData limit
        minutes = int((time.time() - min(map(replay_start, touched))) / 60) + 10
        minute_candles = get_candles("1min", min(max(minutes, 30), 5000))
        if minute_candles is None:
            print("Result check postponed: 1M prices unavailable")
        else:
            minute_candles = finished(minute_candles, 60)
            open_trades = [t for t in open_trades
                           if t not in touched or not process_trade(t, minute_candles, candles)]
            touched = []
    # Orders that were touched but could not be checked yet are kept for the next check
    open_trades = [t for t in open_trades if t in touched or not order_expired(t, candles)]
    save_state()

def candles_needed():
    """100 normally; more if open trades went unchecked for a while (e.g. downtime)."""
    if not open_trades:
        return 100
    missed = int((time.time() - min(t["checked"] for t in open_trades)) / 300) + 10
    return min(max(100, missed), 5000)

# ============================================
# SESSION LABEL
# ============================================
def get_session():
    h = datetime.now(IST).hour
    if 5  <= h < 9:  return "Asian Session 🌏"
    if 13 <= h < 18: return "London Session 🇬🇧"
    if 18 <= h < 23: return "New York Session 🗽"
    return "Off Hours 🌙"

# ============================================
# MAIN LOOP
# ============================================
def main():
    global trades_today, last_trade_date, last_signal_direction, last_signal_time

    load_state()
    print("🚀 XAUUSD SMC Bot Starting...")
    print(f"Capital: ${CAPITAL:g} | Risk/trade: ${RISK_AMOUNT:.2f} | "
          f"Min Confidence: {MIN_CONFIDENCE}%")
    print(f"Paper mode: {PAPER_MODE}")

    send_telegram(
        f"🚀 <b>XAUUSD SMC Bot LIVE</b>\n\n"
        f"{'🧪 PAPER MODE' if PAPER_MODE else '⚡ LIVE MODE'}\n\n"
        f"Strategy: BOS + CHoCH + Order Blocks\n"
        f"+ Liquidity Zones + FVG + Patterns + RSI\n\n"
        f"Capital: ${CAPITAL:g} | Risk/trade: ${RISK_AMOUNT:.2f}\n"
        f"Min Confidence: {MIN_CONFIDENCE}%\n"
        f"Max Signals/Day: {MAX_TRADES_PER_DAY}\n"
        f"Timeframes: 5M + 15M\n"
        f"Entry: pullback limit order, valid {ORDER_MINUTES} min\n"
        f"New signals: {TRADING_HOURS_UTC[0]}:00-{TRADING_HOURS_UTC[1]}:00 UTC, Mon-Fri\n"
        f"SL {SL_PIPS} pips | TP {' / '.join(map(str, TP_PIPS))} pips\n\n"
        f"📒 Record: {record_text()}\n"
        f"📁 Earlier versions: {old_record_text()}\n\n"
        f"Scanning every 5 minutes ⚔️"
    )

    while True:
        try:
            now   = datetime.now(IST)
            today = date.today().isoformat()

            if last_trade_date != today:
                trades_today = 0
                last_trade_date = today
                last_signal_direction = None
                save_state()
                print(f"\n📅 New day: {today}")
                send_telegram(f"📅 <b>New Day: {today}</b>\nSignals remaining: {MAX_TRADES_PER_DAY}")

            session = get_session()
            print(f"\n[{now.strftime('%H:%M')}] {session} | "
                  f"Signals: {trades_today}/{MAX_TRADES_PER_DAY} | Open trades: {len(open_trades)}")

            # Open trades are followed even on weekends / after the daily limit
            if not open_trades and trades_today >= MAX_TRADES_PER_DAY:
                print("Daily limit reached. Sleeping 1hr...")
                time.sleep(3600)
                continue

            if not open_trades and now.weekday() >= 5:
                print("Weekend. Sleeping 1hr...")
                time.sleep(3600)
                continue

            if not open_trades and not in_trading_hours():
                print("Outside trading hours, nothing open.")
                time.sleep(300 - (time.time() % 300) + 3)
                continue

            print("Fetching candles...")
            candles_5m = get_candles("5min", candles_needed())
            if not candles_5m:
                print("Fetch failed. Retry in 2min...")
                time.sleep(120)
                continue

            if open_trades:
                update_open_trades(candles_5m)
            candles_5m = finished(candles_5m, 300)[-100:]

            sig = None
            if trades_today < MAX_TRADES_PER_DAY and now.weekday() < 5 and in_trading_hours():
                if not candles_5m or time.time() - candle_ts(candles_5m[-1]) > 1200:
                    print("Latest price is old (market closed?) — no new signals.")
                else:
                    candles_15m = get_finished_15m()
                    if not candles_15m:
                        print("Fetch failed. Retry in 2min...")
                        time.sleep(120)
                        continue
                    sig = generate_signal(candles_5m, candles_15m)

            if sig:
                now_ts = time.time()
                if (last_signal_direction == sig["signal"] and
                        now_ts - last_signal_time < 2700):
                    print("Same direction within 45min — skipping.")
                else:
                    trade = send_signal(sig, candles_5m)
                    if trade:
                        open_trades.append(trade)
                        trades_today         += 1
                        last_signal_time      = now_ts
                        last_signal_direction = sig["signal"]
                        save_state()
                        if trades_today >= MAX_TRADES_PER_DAY:
                            send_telegram(
                                f"🔴 <b>Daily Limit Reached</b>\n"
                                f"{MAX_TRADES_PER_DAY}/{MAX_TRADES_PER_DAY} signals sent.\n"
                                f"New signals resume tomorrow. Open trades are still tracked."
                            )
            else:
                print("No signal. Waiting...")

            # Clock-sync: wake exactly at next 5M candle close
            ts        = time.time()
            sleep_time = (300 - (ts % 300)) + 3
            print(f"Sleeping {int(sleep_time)}s until next candle close...")
            time.sleep(sleep_time)

        except KeyboardInterrupt:
            send_telegram("🔴 <b>Bot stopped.</b>")
            break
        except Exception as e:
            print(f"Error: {e}")
            time.sleep(120)

if __name__ == "__main__":
    main()
