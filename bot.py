import os
import json
from pathlib import Path
import pandas as pd
import yfinance as yf
import requests

# ENB TRADING AI - one scan per run; schedule GitHub Actions every 5 minutes.
# Yahoo GC=F is futures data, not the broker's exact XAUUSD feed.
# Signals are for manual verification and execution only.

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
SYMBOL = "GC=F"
STATE_FILE = Path("state.json")

# User's convention: 1 pip = 0.10 gold price units.
PIP_SIZE = 0.10
PRICE_BUFFER = 0.10
SWEEP_LOOKBACK = 10
ENGULF_SEARCH_BARS = 6
MAX_ENTRY_DISTANCE = 1.00
MAX_SENT_SIGNALS = 200

TIMEFRAMES = {
    "M5":  {"interval": "5m",  "minutes": 5,   "bias": "M15"},
    "M15": {"interval": "15m", "minutes": 15,  "bias": "M30"},
    "M30": {"interval": "30m", "minutes": 30,  "bias": "2H"},
    "2H":  {"interval": "2h",  "minutes": 120, "bias": "4H"},
    "4H":  {"interval": "4h",  "minutes": 240, "bias": "4H"},
}


def clean_ohlc(df):
    if df is None or df.empty:
        return pd.DataFrame()
    return df[~df.index.duplicated(keep="last")].sort_index().dropna(
        subset=["Open", "High", "Low", "Close"]
    )


def to_candles(df):
    return [
        {
            "time": timestamp.isoformat(),
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(row["Close"]),
        }
        for timestamp, row in df.iterrows()
    ]


def get_yahoo_data():
    ticker = yf.Ticker(SYMBOL)
    data = {}

    # M1 is used for post-setup rejection confirmation.
    one_min = clean_ohlc(ticker.history(
        period="5d", interval="1m", auto_adjust=False, actions=False
    ))
    if not one_min.empty:
        now = pd.Timestamp.now(tz=one_min.index.tz) if one_min.index.tz else pd.Timestamp.now()
        one_min = one_min.loc[
            (one_min.index + pd.Timedelta(minutes=1)) <= now
        ]
    data["M1"] = to_candles(one_min)

    # Native Yahoo data for M5, M15 and M30.
    for label, interval in (("M5", "5m"), ("M15", "15m"), ("M30", "30m")):
        df = clean_ohlc(ticker.history(
            period="60d", interval=interval,
            auto_adjust=False, actions=False
        ))
        if not df.empty:
            now = pd.Timestamp.now(tz=df.index.tz) if df.index.tz else pd.Timestamp.now()
            minutes = TIMEFRAMES[label]["minutes"]
            df = df.loc[
                (df.index + pd.Timedelta(minutes=minutes)) <= now
            ]
        data[label] = to_candles(df)

    # Construct 2H and 4H from hourly Yahoo candles.
    hourly = clean_ohlc(ticker.history(
        period="730d", interval="1h", auto_adjust=False, actions=False
    ))
    for label, hours in (("2H", 2), ("4H", 4)):
        if hourly.empty:
            data[label] = []
            continue
        resampled = hourly.resample(
            f"{hours}h", label="left", closed="left"
        ).agg({
            "Open": "first", "High": "max", "Low": "min",
            "Close": "last", "Volume": "sum",
        }).dropna(subset=["Open", "High", "Low", "Close"])
        now = pd.Timestamp.now(tz=resampled.index.tz) if resampled.index.tz else pd.Timestamp.now()
        resampled = resampled.loc[
            (resampled.index + pd.Timedelta(hours=hours)) <= now
        ]
        data[label] = to_candles(resampled)

    for label in ("M1", "M5", "M15", "M30", "2H", "4H"):
        candles = data.get(label, [])
        if candles:
            print(
                f"{label}: {len(candles)} completed candles; "
                f"latest close={candles[-1]['close']:.2f}"
            )
        else:
            print(f"{label}: no completed candles available")
    return data


def load_state():
    if not STATE_FILE.exists():
        return {}
    try:
        state = json.loads(STATE_FILE.read_text())
        return state if isinstance(state, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def already_sent(state, key):
    sent = state.get("sent_signals", [])
    return key in sent if isinstance(sent, list) else False


def remember_signal(state, key):
    sent = state.get("sent_signals", [])
    if not isinstance(sent, list):
        sent = []
    sent.append(key)
    state["sent_signals"] = sent[-MAX_SENT_SIGNALS:]
    save_state(state)


def engulfing(candle, previous):
    bullish = (
        candle["close"] > candle["open"]
        and previous["close"] < previous["open"]
        and candle["open"] <= previous["close"]
        and candle["close"] >= previous["open"]
    )
    bearish = (
        candle["close"] < candle["open"]
        and previous["close"] > previous["open"]
        and candle["open"] >= previous["close"]
        and candle["close"] <= previous["open"]
    )
    if bullish:
        return "BUY"
    if bearish:
        return "SELL"
    return None


def rejection_confirmation(candle, side):
    candle_range = candle["high"] - candle["low"]
    if candle_range <= 0:
        return False
    body = abs(candle["close"] - candle["open"])
    upper_wick = candle["high"] - max(candle["open"], candle["close"])
    lower_wick = min(candle["open"], candle["close"]) - candle["low"]
    if side == "BUY":
        return (
            candle["close"] > candle["open"]
            and lower_wick >= body * 0.5
            and candle["close"] >= candle["low"] + candle_range * 0.60
        )
    return (
        candle["close"] < candle["open"]
        and upper_wick >= body * 0.5
        and candle["close"] <= candle["high"] - candle_range * 0.60
    )


def swing_points(candles, radius=2):
    highs, lows = [], []
    for i in range(radius, len(candles) - radius):
        candle = candles[i]
        other_highs = [
            candles[j]["high"]
            for j in range(i - radius, i + radius + 1) if j != i
        ]
        other_lows = [
            candles[j]["low"]
            for j in range(i - radius, i + radius + 1) if j != i
        ]
        if all(candle["high"] > value for value in other_highs):
            highs.append((i, candle["high"]))
        if all(candle["low"] < value for value in other_lows):
            lows.append((i, candle["low"]))
    return highs, lows


def market_structure(candles):
    highs, lows = swing_points(candles)
    if len(highs) < 2 or len(lows) < 2:
        return "UNKNOWN"
    hh = highs[-1][1] > highs[-2][1]
    hl = lows[-1][1] > lows[-2][1]
    lh = highs[-1][1] < highs[-2][1]
    ll = lows[-1][1] < lows[-2][1]
    if hh and hl:
        return "BULLISH"
    if lh and ll:
        return "BEARISH"
    return "RANGING"


def find_sweep(candles, side, before_index):
    earliest = max(1, before_index - SWEEP_LOOKBACK)
    for i in range(before_index - 1, earliest - 1, -1):
        history = candles[max(0, i - SWEEP_LOOKBACK):i]
        if len(history) < 5:
            continue
        candle = candles[i]
        if side == "BUY":
            level = min(item["low"] for item in history)
            if candle["low"] < level and candle["close"] > level:
                return {"index": i, "level": level, "time": candle["time"]}
        else:
            level = max(item["high"] for item in history)
            if candle["high"] > level and candle["close"] < level:
                return {"index": i, "level": level, "time": candle["time"]}
    return None


def find_order_block(candles, sweep_index, signal_index, side):
    for i in range(signal_index - 1, sweep_index - 1, -1):
        candle = candles[i]
        if side == "BUY" and candle["close"] < candle["open"]:
            return {
                "low": candle["low"], "high": candle["open"],
                "time": candle["time"], "index": i,
            }
        if side == "SELL" and candle["close"] > candle["open"]:
            return {
                "low": candle["open"], "high": candle["high"],
                "time": candle["time"], "index": i,
            }
    return None


def send_telegram(message):
    response = requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": message},
        timeout=20,
    )
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError("Telegram rejected the message.")


def format_signal(timeframe, side, entry, sl, tp1, tp2, tp3):
    if side == "BUY":
        sl_pips = round((entry - sl) / PIP_SIZE)
        tp1_pips = round((tp1 - entry) / PIP_SIZE)
        tp2_pips = round((tp2 - entry) / PIP_SIZE)
        tp3_pips = round((tp3 - entry) / PIP_SIZE)
    else:
        sl_pips = round((sl - entry) / PIP_SIZE)
        tp1_pips = round((entry - tp1) / PIP_SIZE)
        tp2_pips = round((entry - tp2) / PIP_SIZE)
        tp3_pips = round((entry - tp3) / PIP_SIZE)

    return (
        f"ENB TRADING AI - {timeframe}\n\n"
        f"Status: SIGNAL ONLY - EXECUTE MANUALLY\n"
        f"Symbol: XAUUSD\n"
        f"Side: {side}\n\n"
        f"Entry: {entry:.2f}\n"
        f"SL: {sl:.2f} ({sl_pips} pips)\n"
        f"TP1: {tp1:.2f} ({tp1_pips} pips)\n"
        f"TP2: {tp2:.2f} ({tp2_pips} pips)\n"
        f"TP3: {tp3:.2f} ({tp3_pips} pips)\n\n"
        f"Data: Yahoo Finance GC=F"
    )


def find_latest_setup(candles, bias_candles, m1, timeframe):
    if len(candles) < 30 or len(bias_candles) < 30 or len(m1) < 10:
        print(f"{timeframe}: insufficient candles; skipping.")
        return None

    trend = market_structure(bias_candles)
    print(f"{timeframe} structure bias: {trend}")
    if trend not in ("BULLISH", "BEARISH"):
        return None
    expected_side = "BUY" if trend == "BULLISH" else "SELL"

    latest_index = len(candles) - 1
    first_index = max(1, latest_index - ENGULF_SEARCH_BARS + 1)
    tf_minutes = TIMEFRAMES[timeframe]["minutes"]

    for signal_index in range(latest_index, first_index - 1, -1):
        signal = candles[signal_index]
        side = engulfing(signal, candles[signal_index - 1])
        if side != expected_side:
            continue

        sweep = find_sweep(candles, side, signal_index)
        if sweep is None:
            continue
        signal_time = pd.Timestamp(signal["time"])
        sweep_time = pd.Timestamp(sweep["time"])
        if sweep_time >= signal_time:
            continue

        now = pd.Timestamp.now(tz=signal_time.tz) if signal_time.tz else pd.Timestamp.now()
        age_minutes = (now - signal_time).total_seconds() / 60
        if age_minutes < 0 or age_minutes > tf_minutes * 2:
            continue

        ob = find_order_block(candles, sweep["index"], signal_index, side)
        if ob is None:
            continue

        confirmation = None
        for candle in reversed(m1):
            candle_time = pd.Timestamp(candle["time"])
            if candle_time <= signal_time:
                break
            touched = candle["low"] <= ob["high"] and candle["high"] >= ob["low"]
            if touched and rejection_confirmation(candle, side):
                confirmation = candle
                break
        if confirmation is not None:
            return {
                "side": side, "signal": signal, "sweep": sweep,
                "ob": ob, "confirmation": confirmation, "trend": trend,
            }
    print(f"{timeframe}: no fresh fully confirmed setup.")
    return None


def scan_timeframe(timeframe, data, state):
    config = TIMEFRAMES[timeframe]
    candles = data.get(timeframe, [])
    bias_candles = data.get(config["bias"], [])
    m1 = data.get("M1", [])

    setup = find_latest_setup(candles, bias_candles, m1, timeframe)
    if setup is None:
        return

    side = setup["side"]
    signal = setup["signal"]
    ob = setup["ob"]
    entry = round((ob["low"] + ob["high"]) / 2, 2)
    reference_price = m1[-1]["close"]

    if abs(reference_price - entry) > MAX_ENTRY_DISTANCE:
        print(f"{timeframe}: entry too far from latest M1 close; skipped.")
        return

    if side == "BUY":
        sl = round(min(signal["low"], ob["low"]) - PRICE_BUFFER, 2)
        risk = entry - sl
        if risk <= 0:
            print(f"{timeframe}: invalid BUY risk; skipped.")
            return
        tp1 = round(entry + 2 * risk, 2)
        tp2 = round(entry + 4 * risk, 2)
        tp3 = round(entry + max(6 * risk, 150 * PIP_SIZE), 2)
    else:
        sl = round(max(signal["high"], ob["high"]) + PRICE_BUFFER, 2)
        risk = sl - entry
        if risk <= 0:
            print(f"{timeframe}: invalid SELL risk; skipped.")
            return
        tp1 = round(entry - 2 * risk, 2)
        tp2 = round(entry - 4 * risk, 2)
        tp3 = round(entry - max(6 * risk, 150 * PIP_SIZE), 2)

    key = (
        f"{timeframe}:{side}:{signal['time']}:"
        f"{setup['confirmation']['time']}"
    )
    if already_sent(state, key):
        print(f"{timeframe}: duplicate signal prevented.")
        return

    send_telegram(format_signal(timeframe, side, entry, sl, tp1, tp2, tp3))
    remember_signal(state, key)
    print(f"{timeframe}: {side} signal sent.")


def main():
    print("ENB TRADING AI started - one scan per run.")
    print("Timeframes: M5, M15, M30, 2H, 4H.")
    print("Schedule GitHub Actions to run every 5 minutes.")
    print(f"Data source: Yahoo Finance {SYMBOL}")

    data = get_yahoo_data()
    state = load_state()

    for timeframe in ("M5", "M15", "M30", "2H", "4H"):
        try:
            scan_timeframe(timeframe, data, state)
        except Exception as exc:
            print(f"{timeframe} scan error: {type(exc).__name__}: {exc}")

    print("ENB scan finished.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"BOT ERROR: {type(exc).__name__}: {exc}")
        raise
