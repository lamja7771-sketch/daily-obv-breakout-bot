
import os
import json
import time
import math
import random
import threading
import requests

from concurrent.futures import ThreadPoolExecutor, as_completed


# ============================================================
# GATE.IO 3-CANDLE BULLISH BREAKOUT BOT
# ============================================================
# Pattern:
#   Candle 1: bullish candle closes above a resistance/level
#              (SMA50, confirmed swing level, or repeated-test zone)
#   Candle 2: bearish pullback candle (any size)
#   Candle 3: live price breaks above Candle 2 high
#
# Candle 1 and Candle 2 must be completed candles.
# Candle 3 is live/forming.
#
# Scans every 5 minutes through GitHub Actions.
# LONG ONLY.
# ============================================================


# ============================================================
# CONFIGURATION
# ============================================================

BASE_URL = "https://api.gateio.ws/api/v4"

TIMEFRAMES = {
    "15m": {"interval": "15m", "seconds": 15 * 60},
    "1h": {"interval": "1h", "seconds": 60 * 60},
    "4h": {"interval": "4h", "seconds": 4 * 60 * 60},
}

CANDLE_LIMIT = 120
SMA_LENGTH = 50
SWING_LENGTH = 5

ZONE_TOLERANCE_PERCENT = 0.30
MIN_ZONE_TOUCHES = 2

MAX_WORKERS = 8
MAX_RETRIES = 4
RETRY_DELAY = 1.5
REQUEST_TIMEOUT = 20

# Conservative shared request pacing.
# All worker threads use the same limiter.
REQUESTS_PER_SECOND = 18.0
REQUEST_INTERVAL = 1.0 / REQUESTS_PER_SECOND

HISTORY_FILE = "signals.json"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TELEGRAM_CHAT_ID_2 = os.getenv("TELEGRAM_CHAT_ID_2")

HEADERS = {
    "Accept": "application/json",
    "User-Agent": "GateIO-3-Candle-Breakout-Bot/1.0",
}

# Thread-safe request limiter.
rate_lock = threading.Lock()
next_request_time = 0.0
blocked_until = 0.0

# Each worker gets its own HTTP session.
thread_local = threading.local()


# ============================================================
# BANNER
# ============================================================

print("=" * 68)
print("GATE.IO 3-CANDLE BULLISH BREAKOUT BOT")
print("=" * 68)
print("Market: Gate.io USDT perpetual futures")
print("Timeframes: 15m / 1h / 4h")
print("Candle 1: bullish close above a qualifying level")
print("Candle 2: bearish pullback; any candle size")
print("Candle 3: live price above Candle 2 HIGH")
print("Levels: SMA50 + swing highs/lows + repeated-test zones")
print("Direction: LONG ONLY")
print("Alert: live/intrabar; Candle 3 does not need to close")
print(f"API pacing: {REQUESTS_PER_SECOND} requests/second")
print("=" * 68)


# ============================================================
# HTTP SESSION
# ============================================================

def get_session():
    if not hasattr(thread_local, "session"):
        thread_local.session = requests.Session()
        thread_local.session.headers.update(HEADERS)

    return thread_local.session


# ============================================================
# SHARED API RATE LIMITER
# ============================================================

def wait_for_request_slot():
    """
    Reserve a shared request slot across all worker threads.

    If Gate.io returns HTTP 429, all workers respect the
    shared blocked_until timestamp.
    """
    global next_request_time

    while True:
        with rate_lock:
            now = time.time()

            scheduled_time = max(
                now,
                next_request_time,
                blocked_until,
            )

            next_request_time = (
                scheduled_time + REQUEST_INTERVAL
            )

        delay = scheduled_time - time.time()

        if delay > 0:
            time.sleep(delay)

        # Check again in case another thread received a 429
        # while this thread was waiting.
        with rate_lock:
            if time.time() >= blocked_until:
                return


def apply_rate_limit(response, attempt):
    """
    Pause all workers after a 429 response.
    Uses Gate's reset header or Retry-After when available.
    """
    global blocked_until

    now = time.time()
    wait_time = 0.0

    reset_timestamp = response.headers.get(
        "X-Gate-RateLimit-Reset-Timestamp"
    )

    retry_after = response.headers.get("Retry-After")

    if reset_timestamp:
        try:
            reset_value = float(reset_timestamp)

            # Support either seconds or milliseconds.
            if reset_value > 1_000_000_000_000:
                reset_value /= 1000.0

            wait_time = max(0.0, reset_value - now)

        except (TypeError, ValueError):
            wait_time = 0.0

    if wait_time <= 0 and retry_after:
        try:
            wait_time = max(0.0, float(retry_after))
        except (TypeError, ValueError):
            wait_time = 0.0

    if wait_time <= 0:
        wait_time = RETRY_DELAY * attempt

    wait_time += random.uniform(0.2, 0.8)

    with rate_lock:
        blocked_until = max(
            blocked_until,
            time.time() + wait_time,
        )

    print(
        f"Gate rate limit reached. "
        f"Pausing requests for {wait_time:.1f}s..."
    )


# ============================================================
# API REQUEST
# ============================================================

def api_get(endpoint, params=None):
    last_error = None
    request_session = get_session()

    for attempt in range(1, MAX_RETRIES + 1):

        wait_for_request_slot()

        try:
            response = request_session.get(
                BASE_URL + endpoint,
                params=params,
                timeout=REQUEST_TIMEOUT,
            )

            if response.status_code == 429:
                last_error = "HTTP 429 rate limit"
                apply_rate_limit(response, attempt)
                continue

            response.raise_for_status()

            return response.json()

        except Exception as exc:
            last_error = exc

            if attempt < MAX_RETRIES:
                delay = (
                    RETRY_DELAY * attempt
                    + random.uniform(0.2, 0.8)
                )

                print(
                    f"API error. Retry {attempt}/{MAX_RETRIES} "
                    f"in {delay:.1f}s: {exc}"
                )

                time.sleep(delay)

    raise RuntimeError(
        f"API request failed after {MAX_RETRIES} attempts: "
        f"{last_error}"
    )


# ============================================================
# CONTRACTS
# ============================================================

def get_contracts():
    data = api_get("/futures/usdt/contracts")
    contracts = []

    if not isinstance(data, list):
        return contracts

    for item in data:
        if not isinstance(item, dict):
            continue

        name = item.get("name")

        if not name or not name.endswith("_USDT"):
            continue

        if item.get("in_delisting", False):
            continue

        contracts.append(name)

    return contracts


# ============================================================
# LIVE PRICES
# ============================================================

def get_all_live_prices():
    data = api_get("/futures/usdt/tickers")
    prices = {}

    if not isinstance(data, list):
        return prices

    for ticker in data:
        if not isinstance(ticker, dict):
            continue

        contract = ticker.get("contract")
        last_price = ticker.get("last")

        if not contract or last_price is None:
            continue

        try:
            price = float(last_price)

            if math.isfinite(price) and price > 0:
                prices[contract] = price

        except (TypeError, ValueError):
            continue

    return prices


# ============================================================
# CANDLE NORMALIZATION
# ============================================================

def normalize_candles(data):
    candles = []

    if not isinstance(data, list):
        raise ValueError("Invalid candle response")

    for item in data:
        try:
            if isinstance(item, dict):
                timestamp = item.get(
                    "t",
                    item.get("timestamp")
                )

                open_price = item.get(
                    "o",
                    item.get("open")
                )

                high = item.get("h", item.get("high"))
                low = item.get("l", item.get("low"))
                close = item.get("c", item.get("close"))

                if None in (timestamp, high, low, close):
                    continue

                candle = {
                    "timestamp": int(float(timestamp)),
                    "open": (
                        float(open_price)
                        if open_price is not None
                        else None
                    ),
                    "high": float(high),
                    "low": float(low),
                    "close": float(close),
                }

            elif isinstance(item, (list, tuple)) and len(item) >= 5:
                # Gate.io futures candle format:
                # [timestamp, volume, close, high, low]
                # If open is supplied as a sixth item, use it.

                candle = {
                    "timestamp": int(float(item[0])),
                    "close": float(item[2]),
                    "high": float(item[3]),
                    "low": float(item[4]),
                    "open": (
                        float(item[5])
                        if len(item) >= 6
                        else None
                    ),
                }

            else:
                continue

            values = (
                candle["high"],
                candle["low"],
                candle["close"],
            )

            if not all(math.isfinite(v) for v in values):
                continue

            if (
                candle["open"] is not None
                and not math.isfinite(candle["open"])
            ):
                continue

            if candle["low"] <= 0 or candle["high"] <= 0:
                continue

            candles.append(candle)

        except (TypeError, ValueError, IndexError):
            continue

    # Remove duplicate timestamps and sort oldest to newest.
    unique = {
        candle["timestamp"]: candle
        for candle in candles
    }

    candles = sorted(
        unique.values(),
        key=lambda item: item["timestamp"],
    )

    # Gate's compact futures candle response may not include open.
    # Retain the existing previous-close fallback.
    for index, candle in enumerate(candles):
        if candle["open"] is None:
            if index == 0:
                candle["open"] = candle["close"]
            else:
                candle["open"] = candles[index - 1]["close"]

    return candles


# ============================================================
# FETCH CANDLES
# ============================================================

def get_candles(contract, interval):
    params = {
        "contract": contract,
        "interval": interval,
        "limit": CANDLE_LIMIT,
    }

    raw = api_get(
        "/futures/usdt/candlesticks",
        params=params,
    )

    candles = normalize_candles(raw)

    if len(candles) < SMA_LENGTH + 3:
        raise ValueError(
            f"Not enough candles: received {len(candles)}, "
            f"need at least {SMA_LENGTH + 3}"
        )

    return candles


# ============================================================
# SIGNAL HISTORY
# ============================================================

def load_history():
    if not os.path.exists(HISTORY_FILE):
        return {}

    try:
        with open(
            HISTORY_FILE,
            "r",
            encoding="utf-8",
        ) as file:
            data = json.load(file)

        return data if isinstance(data, dict) else {}

    except Exception as exc:
        print(f"History read warning: {exc}")
        return {}


def save_history(history):
    temp_file = HISTORY_FILE + ".tmp"

    with open(
        temp_file,
        "w",
        encoding="utf-8",
    ) as file:
        json.dump(
            history,
            file,
            indent=2,
            ensure_ascii=False,
        )

    os.replace(temp_file, HISTORY_FILE)


# ============================================================
# SMA
# ============================================================

def sma_at(candles, index, length=SMA_LENGTH):
    start = index - length + 1

    if start < 0:
        return None

    closes = [
        candles[i]["close"]
        for i in range(start, index + 1)
    ]

    if len(closes) != length:
        return None

    return sum(closes) / length


# ============================================================
# CONFIRMED SWING LEVELS
# ============================================================

def find_confirmed_swing_levels(candles_before_c1):
    """
    Finds confirmed swing highs and lows using SWING_LENGTH
    bars on both sides.

    Only candles before Candle 1 are supplied.
    """

    levels = []
    n = len(candles_before_c1)
    left_right = SWING_LENGTH

    if n < (left_right * 2 + 1):
        return levels

    for i in range(
        left_right,
        n - left_right,
    ):
        candle = candles_before_c1[i]

        left = candles_before_c1[
            i - left_right:i
        ]

        right = candles_before_c1[
            i + 1:i + left_right + 1
        ]

        is_swing_high = all(
            candle["high"] > other["high"]
            for other in left + right
        )

        is_swing_low = all(
            candle["low"] < other["low"]
            for other in left + right
        )

        if is_swing_high:
            levels.append({
                "price": candle["high"],
                "kind": "SWING HIGH",
                "touches": 1,
            })

        if is_swing_low:
            levels.append({
                "price": candle["low"],
                "kind": "SWING LOW",
                "touches": 1,
            })

    return levels


# ============================================================
# HORIZONTAL ZONES
# ============================================================

def build_horizontal_zones(candles_before_c1):
    """
    Builds horizontal zones from confirmed swing levels.

    A single confirmed swing is accepted as an automatic level.
    A zone with MIN_ZONE_TOUCHES or more historical tests is
    labelled as a repeated-test zone.
    """

    swing_levels = find_confirmed_swing_levels(
        candles_before_c1
    )

    zones = []

    for candidate in swing_levels:
        level = candidate["price"]

        tolerance = (
            level * ZONE_TOLERANCE_PERCENT / 100.0
        )

        touches = 0

        for candle in candles_before_c1:
            if (
                candle["low"] <= level + tolerance
                and candle["high"] >= level - tolerance
            ):
                touches += 1

        zones.append({
            "price": level,
            "kind": (
                "REPEATED-TEST ZONE"
                if touches >= MIN_ZONE_TOUCHES
                else candidate["kind"]
            ),
            "touches": touches,
        })

    return zones


# ============================================================
# FIND BROKEN LEVEL
# ============================================================

def find_broken_level(candles, c1_index):
    """
    Candle 1 must close above a level.
    The previous candle must have closed at or below it.
    """

    c1 = candles[c1_index]
    previous = candles[c1_index - 1]

    candidates = []

    # SMA50 crossover.
    sma_now = sma_at(candles, c1_index)
    sma_previous = sma_at(candles, c1_index - 1)

    if (
        sma_now is not None
        and sma_previous is not None
    ):
        if (
            previous["close"] <= sma_previous
            and c1["close"] > sma_now
        ):
            candidates.append({
                "price": sma_now,
                "kind": "SMA50",
                "touches": 0,
            })

    # Swing levels and repeated-test zones.
    historical = candles[:c1_index]

    zones = build_horizontal_zones(historical)

    for zone in zones:
        level = zone["price"]

        if (
            previous["close"] <= level
            and c1["close"] > level
        ):
            candidates.append(zone)

    if not candidates:
        return None

    # Choose the highest crossed level below Candle 1 close.
    candidates.sort(
        key=lambda item: item["price"],
        reverse=True,
    )

    return candidates[0]


# ============================================================
# PATTERN DETECTION
# ============================================================

def check_timeframe(
    contract,
    timeframe,
    live_price,
    now,
):
    settings = TIMEFRAMES[timeframe]

    interval_seconds = settings["seconds"]

    candles = get_candles(
        contract,
        settings["interval"],
    )

    # Current candle opening timestamp according to UTC.
    current_candle_open = (
        now // interval_seconds
    ) * interval_seconds

    # Use only completed candles.
    completed = [
        candle
        for candle in candles
        if (
            candle["timestamp"] + interval_seconds
            <= now
        )
    ]

    if len(completed) < SMA_LENGTH + 2:
        return None

    # Latest two completed candles.
    c1 = completed[-2]
    c2 = completed[-1]

    # Confirm consecutive candles.
    if (
        c2["timestamp"]
        != c1["timestamp"] + interval_seconds
    ):
        return None

    # Candle 2 must immediately precede live Candle 3.
    if (
        c2["timestamp"] + interval_seconds
        != current_candle_open
    ):
        return None

    # Candle 1 must be bullish.
    if c1["close"] <= c1["open"]:
        return None

    # Candle 2 must be bearish.
    if c2["close"] >= c2["open"]:
        return None

    timestamp_to_index = {
        candle["timestamp"]: index
        for index, candle in enumerate(candles)
    }

    c1_index = timestamp_to_index.get(
        c1["timestamp"]
    )

    if c1_index is None or c1_index < SMA_LENGTH:
        return None

    broken_level = find_broken_level(
        candles,
        c1_index,
    )

    if broken_level is None:
        return None

    # Candle 3 live breakout.
    if live_price <= c2["high"]:
        return None

    distance_percent = (
        (live_price - c2["high"]) / c2["high"]
    ) * 100.0

    return {
        "contract": contract,
        "timeframe": timeframe,
        "direction": "LONG",
        "level": broken_level["price"],
        "level_type": broken_level["kind"],
        "level_touches": broken_level.get("touches", 0),

        "candle1_timestamp": c1["timestamp"],
        "candle1_open": c1["open"],
        "candle1_close": c1["close"],

        "candle2_timestamp": c2["timestamp"],
        "candle2_high": c2["high"],
        "candle2_low": c2["low"],
        "candle2_open": c2["open"],
        "candle2_close": c2["close"],

        "live_price": live_price,
        "breakout_distance_percent": distance_percent,
        "candle3_timestamp": current_candle_open,
    }


# ============================================================
# WORKER
# ============================================================

def check_contract_timeframe(args):
    contract, timeframe, live_price, now = args

    try:
        return check_timeframe(
            contract,
            timeframe,
            live_price,
            now,
        )

    except Exception as exc:
        return {
            "error": str(exc),
            "contract": contract,
            "timeframe": timeframe,
        }


# ============================================================
# SIGNAL DEDUPLICATION
# ============================================================

def signal_key(signal):
    return (
        f"{signal['contract']}_"
        f"{signal['timeframe']}_"
        f"{signal['candle1_timestamp']}_"
        f"{signal['candle2_timestamp']}_"
        f"{signal['candle3_timestamp']}_"
        f"{signal['level_type']}_"
        f"{signal['level']:.12g}"
    )


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram(message, chat_id):
    if not TELEGRAM_BOT_TOKEN:
        print("Telegram bot token missing.")
        return False

    if not chat_id:
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    payload = {
        "chat_id": chat_id,
        "text": message,
        "disable_web_page_preview": True,
    }

    try:
        response = requests.post(
            url,
            json=payload,
            timeout=20,
        )

        if response.status_code == 200:
            try:
                result = response.json()

                if result.get("ok") is True:
                    return True

                print(
                    "Telegram rejected message: "
                    f"{str(result)[:300]}"
                )
                return False

            except ValueError:
                print("Telegram returned invalid JSON.")
                return False

        print(
            f"Telegram error {response.status_code}: "
            f"{response.text[:300]}"
        )

        return False

    except Exception as exc:
        print(f"Telegram exception: {exc}")
        return False


# ============================================================
# BUILD TELEGRAM MESSAGE
# ============================================================

def build_message(signals):
    lines = [
        "🚨 3-CANDLE BULLISH BREAKOUT",
        "🟢 LIVE BREAKOUT — CANDLE 3 FORMING",
        "Gate.io USDT Futures",
        "",
    ]

    timeframe_order = {
        "15m": 0,
        "1h": 1,
        "4h": 2,
    }

    signals = sorted(
        signals,
        key=lambda item: (
            timeframe_order.get(
                item["timeframe"],
                9,
            ),
            item["contract"],
        ),
    )

    for signal in signals:
        symbol = signal["contract"].replace(
            "_USDT",
            "",
        )

        lines.extend([
            f"🟢 {symbol} — {signal['timeframe']}",
            (
                "Level broken by Candle 1: "
                f"{signal['level']:.10g}"
            ),
            f"Level type: {signal['level_type']}",
            (
                "Candle 1 close: "
                f"{signal['candle1_close']:.10g}"
            ),
            (
                "Candle 2 high: "
                f"{signal['candle2_high']:.10g}"
            ),
            (
                "Live price: "
                f"{signal['live_price']:.10g}"
            ),
            (
                "Above Candle 2 high: "
                f"+{signal['breakout_distance_percent']:.2f}%"
            ),
            (
                "Pattern: Green breakout → Red pullback "
                "→ Live high break"
            ),
            "",
        ])

    lines.extend([
        "⚠️ Candle 3 is still forming. This is an intrabar alert.",
        "Confirm your setup and manage risk. DYOR.",
    ])

    return "\n".join(lines)


# ============================================================
# SEND ALERTS
# ============================================================

def send_alerts(signals):
    if not signals:
        print("No new signals to send.")
        return None

    message = build_message(signals)

    sent_1 = (
        send_telegram(message, TELEGRAM_CHAT_ID)
        if TELEGRAM_CHAT_ID
        else False
    )

    sent_2 = (
        send_telegram(message, TELEGRAM_CHAT_ID_2)
        if TELEGRAM_CHAT_ID_2
        else False
    )

    if sent_1 or sent_2:
        print(
            f"Telegram alert sent for "
            f"{len(signals)} setup(s)."
        )
    else:
        print(
            "Telegram alert failed for all configured chats."
        )

    return sent_1, sent_2


# ============================================================
# MAIN SCAN
# ============================================================

def main():
    started = time.time()
    now = int(time.time())

    history = load_history()

    print(
        f"Existing signal history: {len(history)}"
    )

    # --------------------------------------------------------
    # GET CONTRACTS
    # --------------------------------------------------------

    try:
        contracts = get_contracts()

    except Exception as exc:
        print(
            f"Could not fetch Gate.io contracts: {exc}"
        )
        return

    print(
        f"USDT futures contracts: {len(contracts)}"
    )

    if not contracts:
        print("No eligible contracts.")
        return

    # --------------------------------------------------------
    # GET LIVE PRICES
    # --------------------------------------------------------

    try:
        live_prices = get_all_live_prices()

    except Exception as exc:
        print(
            f"Could not fetch live prices: {exc}"
        )
        return

    print(
        f"Live prices received: {len(live_prices)}"
    )

    # --------------------------------------------------------
    # BUILD SCAN JOBS
    # --------------------------------------------------------

    scan_jobs = []

    for contract in contracts:
        live_price = live_prices.get(contract)

        if live_price is None:
            continue

        for timeframe in TIMEFRAMES:
            scan_jobs.append((
                contract,
                timeframe,
                live_price,
                now,
            ))

    print(
        f"Scanning {len(scan_jobs)} "
        f"contract/timeframe combinations..."
    )

    # --------------------------------------------------------
    # EXECUTE SCAN
    # --------------------------------------------------------

    setups = []
    errors = []

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = {
            executor.submit(
                check_contract_timeframe,
                job,
            ): job[:2]
            for job in scan_jobs
        }

        completed_count = 0

        for future in as_completed(futures):
            result = future.result()

            completed_count += 1

            if result is None:
                pass

            elif "error" in result:
                errors.append(result)

            else:
                setups.append(result)

            if (
                completed_count % 200 == 0
                or completed_count == len(scan_jobs)
            ):
                print(
                    f"Progress: "
                    f"{completed_count}/{len(scan_jobs)}"
                )

    # --------------------------------------------------------
    # SCAN RESULTS
    # --------------------------------------------------------

    print(f"Setups found: {len(setups)}")

    if errors:
        print(
            f"API/candle errors: {len(errors)}"
        )

        for error in errors[:8]:
            print(
                f"  {error['contract']} "
                f"{error['timeframe']}: "
                f"{error['error']}"
            )

    # --------------------------------------------------------
    # IDENTIFY NEW SIGNALS
    # --------------------------------------------------------

    new_signals = []

    for signal in setups:
        key = signal_key(signal)

        if key not in history:
            new_signals.append(signal)

            history[key] = {
                "contract": signal["contract"],
                "timeframe": signal["timeframe"],
                "candle1_timestamp": (
                    signal["candle1_timestamp"]
                ),
                "candle2_timestamp": (
                    signal["candle2_timestamp"]
                ),
                "candle3_timestamp": (
                    signal["candle3_timestamp"]
                ),
                "level_type": signal["level_type"],
                "level": signal["level"],
                "telegram_sent": False,
            }

    print(
        f"New signals: {len(new_signals)}"
    )

    # --------------------------------------------------------
    # SEND UNSENT NEW SIGNALS
    # --------------------------------------------------------

    unsent_signals = []

    for signal in new_signals:
        key = signal_key(signal)

        if not history[key].get(
            "telegram_sent",
            False,
        ):
            unsent_signals.append(signal)

    if unsent_signals:
        result = send_alerts(unsent_signals)

        if result:
            sent_1, sent_2 = result

            # Mark sent if at least one configured destination
            # successfully received the message.
            if sent_1 or sent_2:
                for signal in unsent_signals:
                    key = signal_key(signal)

                    history[key]["telegram_sent"] = True

    else:
        print("No new Telegram alerts.")

    # --------------------------------------------------------
    # SAVE HISTORY
    # --------------------------------------------------------

    save_history(history)

    # --------------------------------------------------------
    # FINISH
    # --------------------------------------------------------

    runtime = time.time() - started

    print("=" * 68)
    print("SCAN COMPLETE")
    print(f"Runtime: {runtime:.1f} seconds")
    print(f"History records: {len(history)}")
    print("=" * 68)


# ============================================================
# RUN
# ============================================================

if __name__ == "__main__":
    main()
