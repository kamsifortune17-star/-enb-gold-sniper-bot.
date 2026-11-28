import os
import json
import time
from pathlib import Path

import pandas as pd
import yfinance as yf
import requests

# ============================================================
# ENB GOLD SNIPER
# M5 + M15 + M30 + 2H + 4H
#
# Signal-only. Trades are executed manually by the user.
# Yahoo Finance GC=F is gold futures, NOT the broker's exact
# XAUUSD feed. Always verify prices on the broker's chart.
# ============================================================

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

SYMBOL = "GC=F"
STATE_FILE = Path("state.json")

# The user's working convention: 1 pip = 0.10 price units.
# Verify this against your broker before trading.
PIP_SIZE = 0.10
PRICE_BUFFER = 0.10

SWEEP_LOOKBACK = 10
ENGULF_SEARCH_BARS = 6
MAX_SETUP_AGE_BARS = 2
MAX_ENTRY_DISTANCE = 1.00

# Each setup timeframe is scanned independently.
# M5 retains the original M15 structure filter.
TIMEFRAMES = {
    "M5": {"minutes": 5, "data_interval": "5m", "period": "60d"},
    "M15": {"minutes": 15, "data_interval": "15m", "period": "60d"},
    "M30": {"minutes": 30, "data_interval": "30m", "period": "60d"},
    "2H": {"minutes": 120, "data_interval": "60m", "period": "60d"},
    "4H": {"minutes": 240, "data_interval": "60m", "period": "60d"},
}


# ============================================================
# MARKET DATA
# ============================================================

def _rows_to_candles(df, timestamp_is_bar_end=False, minutes=1):
    if df is None or df.empty:
        raise RuntimeError("Yahoo Finance returned no market data.")

    df = df[~df.index.duplicated(keep="last")].sort_index()

    now = (
        pd.Timestamp.now(tz=df.index.tz)
        if df.index.tz is not None
        else pd.Timestamp.now()
    )

    if timestamp_is_bar_end:
        df = df.loc[df.index <= now]
    else:
        candle_end = df.index + pd.Timedelta(minutes=minutes)
        df = df.loc[candle_end <= now]

    if len(df) < 30:
        raise RuntimeError(
            f"Insufficient completed candles: {len(df)}."
        )

    candles = []
    for timestamp, row in df.iterrows():
        candles.append({
            "time": timestamp.isoformat(),
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(row["Close"]),
        })

    latest = candles[-1]
    print(
        f"{len(candles)} completed candles | {latest['time']} | "
        f"O={latest['open']:.2f} H={latest['high']:.2f} "
        f"L={latest['low']:.2f} C={latest['close']:.2f}"
    )
    return candles


def get_candles(timeframe):
    config = TIMEFRAMES[timeframe]
    ticker = yf.Ticker(SYMBOL)

    if timeframe in ("2H", "4H"):
        hourly = ticker.history(
            period=config["period"],
            interval="60m",
            auto_adjust=False,
            actions=False,
        )
        if hourly is None or hourly.empty:
            raise RuntimeError(f"No hourly data available for {timeframe}.")

        hourly = hourly[~hourly.index.duplicated(keep="last")].sort_index()
        rule = "2h" if timeframe == "2H" else "4h"

        # Build higher-timeframe candles from hourly candles.
        # Labels mark the end of each resampled candle.
        # Count source candles so an unfinished/partial 2H or 4H
        # bucket is not mistaken for a completed higher-timeframe bar.
        resampled = hourly.resample(
            rule,
            closed="left",
            label="right",
        ).agg({
            "Open": "first",
            "High": "max",
            "Low": "min",
            "Close": "last",
            "Volume": "sum",
        })
        counts = hourly["Close"].resample(
            rule,
            closed="left",
            label="right",
        ).count()
        expected_count = 2 if timeframe == "2H" else 4
        resampled = resampled.loc[counts == expected_count]
        resampled = resampled.dropna(
            subset=["Open", "High", "Low", "Close"]
        )

        return _rows_to_candles(
            resampled,
            timestamp_is_bar_end=True,
            minutes=config["minutes"],
        )

    df = ticker.history(
        period=config["period"],
        interval=config["data_interval"],
        auto_adjust=False,
        actions=False,
    )
    return _rows_to_candles(
        df,
        timestamp_is_bar_end=False,
        minutes=config["minutes"],
    )


def get_m1_candles():
    ticker = yf.Ticker(SYMBOL)
    df = ticker.history(
        period="7d",
        interval="1m",
        auto_adjust=False,
        actions=False,
    )
    return _rows_to_candles(
        df,
        timestamp_is_bar_end=False,
        minutes=1,
    )


# ============================================================
# STATE / DUPLICATE PROTECTION
# ============================================================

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


def already_sent(state, signal_key):
    sent = state.get("sent_signals", [])
    if not isinstance(sent, list):
        sent = []
    return signal_key in sent


def remember_signal(state, signal_key):
    sent = state.get("sent_signals", [])
    if not isinstance(sent, list):
        sent = []
    sent.append(signal_key)
    state["sent_signals"] = sent[-300:]
    save_state(state)


# ============================================================
# CANDLE PATTERNS
# ============================================================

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


# ============================================================
# MARKET STRUCTURE
# ============================================================

def swing_points(candles, radius=2):
    highs = []
    lows = []

    for i in range(radius, len(candles) - radius):
        candle = candles[i]
        high_values = [
            candles[j]["high"]
            for j in range(i - radius, i + radius + 1)
            if j != i
        ]
        low_values = [
            candles[j]["low"]
            for j in range(i - radius, i + radius + 1)
            if j != i
        ]

        if all(candle["high"] > value for value in high_values):
            highs.append((i, candle["high"]))
        if all(candle["low"] < value for value in low_values):
            lows.append((i, candle["low"]))

    return highs, lows


def market_structure(candles):
    highs, lows = swing_points(candles)

    if len(highs) < 2 or len(lows) < 2:
        return "UNKNOWN"

    higher_highs = highs[-1][1] > highs[-2][1]
    higher_lows = lows[-1][1] > lows[-2][1]
    lower_highs = highs[-1][1] < highs[-2][1]
    lower_lows = lows[-1][1] < lows[-2][1]

    if higher_highs and higher_lows:
        return "BULLISH"
    if lower_highs and lower_lows:
        return "BEARISH"
    return "RANGING"


# ============================================================
# LIQUIDITY SWEEP
# ============================================================

def find_sweep(candles, side, before_index):
    earliest = max(1, before_index - SWEEP_LOOKBACK)

    for i in range(before_index - 1, earliest - 1, -1):
        start = max(0, i - SWEEP_LOOKBACK)
        history = candles[start:i]
        if len(history) < 5:
            continue

        candle = candles[i]

        if side == "BUY":
            previous_low = min(item["low"] for item in history)
            if candle["low"] < previous_low and candle["close"] > previous_low:
                return {
                    "index": i,
                    "level": previous_low,
                    "time": candle["time"],
                }
        else:
            previous_high = max(item["high"] for item in history)
            if candle["high"] > previous_high and candle["close"] < previous_high:
                return {
                    "index": i,
                    "level": previous_high,
                    "time": candle["time"],
                }

    return None


# ============================================================
# ORDER BLOCK
# ============================================================

def find_order_block(candles, sweep_index, signal_index, side):
    start = max(0, sweep_index)

    for i in range(signal_index - 1, start - 1, -1):
        candle = candles[i]

        if side == "BUY" and candle["close"] < candle["open"]:
            return {
                "low": candle["low"],
                "high": candle["open"],
                "time": candle["time"],
                "index": i,
            }

        if side == "SELL" and candle["close"] > candle["open"]:
            return {
                "low": candle["open"],
                "high": candle["high"],
                "time": candle["time"],
                "index": i,
            }

    return None


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram(message):
    response = requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": message},
        timeout=20,
    )
    response.raise_for_status()

    result = response.json()
    if not result.get("ok"):
        raise RuntimeError("Telegram rejected the message.")


def format_signal(timeframe, side, entry, sl, tp1, tp2, tp3):
    if side == "BUY":
        sl_distance = entry - sl
        tp1_distance = tp1 - entry
        tp2_distance = tp2 - entry
        tp3_distance = tp3 - entry
    else:
        sl_distance = sl - entry
        tp1_distance = entry - tp1
        tp2_distance = entry - tp2
        tp3_distance = entry - tp3

    def pips(distance):
        return int(round(distance / PIP_SIZE))

    return (
        f"ENB TRADING AI - {timeframe}\n\n"
        f"Status: SIGNAL ONLY - EXECUTE MANUALLY\n"
        f"Symbol: XAUUSD\n"
        f"Side: {side}\n\n"
        f"Entry: {entry:.2f}\n"
        f"SL: {sl:.2f} ({pips(sl_distance)} pips)\n"
        f"TP1: {tp1:.2f} ({pips(tp1_distance)} pips)\n"
        f"TP2: {tp2:.2f} ({pips(tp2_distance)} pips)\n"
        f"TP3: {tp3:.2f} ({pips(tp3_distance)} pips)\n\n"
        f"Data: Yahoo Finance GC=F"
    )


# ============================================================
# SETUP SEARCH
# ============================================================

def find_latest_setup(setup_candles, structure_candles, m1, timeframe):
    trend = market_structure(structure_candles)
    print(f"{timeframe} market structure: {trend}")

    if trend not in ("BULLISH", "BEARISH"):
        print(f"{timeframe}: rejected because structure is not directional.")
        return None

    expected_side = "BUY" if trend == "BULLISH" else "SELL"
    latest_index = len(setup_candles) - 1
    first_index = max(1, latest_index - ENGULF_SEARCH_BARS + 1)
    timeframe_minutes = TIMEFRAMES[timeframe]["minutes"]
    # Preserve the original M5 freshness window. Other timeframes
    # may use up to two completed setup-timeframe bars.
    max_age_minutes = (
        20 if timeframe == "M5"
        else MAX_SETUP_AGE_BARS * timeframe_minutes
    )

    for signal_index in range(latest_index, first_index - 1, -1):
        signal = setup_candles[signal_index]
        previous = setup_candles[signal_index - 1]
        side = engulfing(signal, previous)

        if side is None:
            continue

        if side != expected_side:
            print(
                f"{timeframe}: rejected engulfing direction {side}; "
                f"structure is {trend}."
            )
            continue

        print(f"{timeframe}: candidate {side} engulfing at {signal['time']}.")

        sweep = find_sweep(setup_candles, side, signal_index)
        if sweep is None:
            print(f"{timeframe}: rejected; no preceding liquidity sweep.")
            continue

        signal_time = pd.Timestamp(signal["time"])
        sweep_time = pd.Timestamp(sweep["time"])

        if sweep_time >= signal_time:
            print(f"{timeframe}: rejected; sweep did not precede confirmation.")
            continue

        now = (
            pd.Timestamp.now(tz=signal_time.tz)
            if signal_time.tz is not None
            else pd.Timestamp.now()
        )
        age_minutes = (now - signal_time).total_seconds() / 60

        if age_minutes < 0 or age_minutes > max_age_minutes:
            print(
                f"{timeframe}: rejected; setup age is "
                f"{age_minutes:.1f} minutes."
            )
            continue

        ob = find_order_block(
            setup_candles,
            sweep["index"],
            signal_index,
            side,
        )
        if ob is None:
            print(f"{timeframe}: rejected; no suitable order block.")
            continue

        confirmation = None

        for candle in reversed(m1):
            candle_time = pd.Timestamp(candle["time"])

            if candle_time <= signal_time:
                break

            touched = (
                candle["low"] <= ob["high"]
                and candle["high"] >= ob["low"]
            )

            if touched and rejection_confirmation(candle, side):
                confirmation = candle
                break

        if confirmation is None:
            print(
                f"{timeframe}: waiting for post-setup M1 rejection "
                "inside the order-block zone."
            )
            continue

        return {
            "side": side,
            "signal": signal,
            "sweep": sweep,
            "ob": ob,
            "confirmation": confirmation,
            "trend": trend,
        }

    print(f"{timeframe}: no fresh fully confirmed setup.")
    return None


# ============================================================
# SIGNAL GENERATION
# ============================================================

def process_timeframe(timeframe, setup_candles, structure_candles, m1, state):
    print(f"\nScanning {timeframe}...")

    setup = find_latest_setup(
        setup_candles,
        structure_candles,
        m1,
        timeframe,
    )

    if setup is None:
        return

    side = setup["side"]
    signal = setup["signal"]
    ob = setup["ob"]

    entry = round((ob["low"] + ob["high"]) / 2, 2)
    reference_price = m1[-1]["close"]
    distance = abs(reference_price - entry)

    if distance > MAX_ENTRY_DISTANCE:
        print(
            f"{timeframe}: rejected; entry is too far from reference price. "
            f"Entry={entry:.2f}, reference={reference_price:.2f}, "
            f"distance={distance:.2f}."
        )
        return

    if side == "BUY":
        sl = round(min(signal["low"], ob["low"]) - PRICE_BUFFER, 2)
        risk = entry - sl
        if risk <= 0:
            print(f"{timeframe}: rejected; invalid BUY risk.")
            return

        tp1 = round(entry + 2 * risk, 2)
        tp2 = round(entry + 4 * risk, 2)
        tp3_distance = max(6 * risk, 150 * PIP_SIZE)
        tp3 = round(entry + tp3_distance, 2)

    else:
        sl = round(max(signal["high"], ob["high"]) + PRICE_BUFFER, 2)
        risk = sl - entry
        if risk <= 0:
            print(f"{timeframe}: rejected; invalid SELL risk.")
            return

        tp1 = round(entry - 2 * risk, 2)
        tp2 = round(entry - 4 * risk, 2)
        tp3_distance = max(6 * risk, 150 * PIP_SIZE)
        tp3 = round(entry - tp3_distance, 2)

    key = (
        f"{timeframe}:{side}:{signal['time']}:"
        f"{setup['confirmation']['time']}"
    )

    if already_sent(state, key):
        print(f"{timeframe}: duplicate signal prevented.")
        return

    message = format_signal(
        timeframe=timeframe,
        side=side,
        entry=entry,
        sl=sl,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
    )

    send_telegram(message)
    remember_signal(state, key)
    print(f"{timeframe}: {side} signal sent successfully.")


# ============================================================
# MAIN SCAN
# ============================================================

def main():
    print("\nENB Gold Sniper scan started.")
    print(f"Market data: Yahoo Finance {SYMBOL}")
    print("Timeframes: M5, M15, M30, 2H, 4H")
    print("Signal mode: manual execution only.")

    state = load_state()

    # Fetch M1 once; it is used for entry refinement on every timeframe.
    m1 = get_m1_candles()

    # M5 retains its original M15 market-structure filter.
    m15 = get_candles("M15")

    for timeframe in ("M5", "M15", "M30", "2H", "4H"):
        try:
            setup_candles = (
                m15 if timeframe == "M15"
                else get_candles(timeframe)
            )

            structure_candles = m15 if timeframe == "M5" else setup_candles

            process_timeframe(
                timeframe,
                setup_candles,
                structure_candles,
                m1,
                state,
            )

        except Exception as exc:
            print(
                f"{timeframe} scan error: "
                f"{type(exc).__name__}: {exc}"
            )


# ============================================================
# CONTINUOUS RUNNER
# ============================================================

if __name__ == "__main__":
    print("ENB GOLD SNIPER — CONTINUOUS MODE")
    print("Market checks scheduled every 60 seconds.")

    while True:
        try:
            main()
        except Exception as exc:
            print(f"SCAN ERROR: {type(exc).__name__}: {exc}")

        print("Next market check in 60 seconds.")
        time.sleep(60)
