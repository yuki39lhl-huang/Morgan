"""Discover Binance perpetual anomalies and queue independent testnet entries."""

import asyncio
import json
import logging
import math
import sqlite3
from collections import defaultdict, deque
from contextlib import closing
from statistics import median

import aiohttp
import requests

import news_testnet
import market_wait_shadow
import mainnet_market_shadow
from news_entry_shadow import entry_terms
from news_event_quotes import now_ms, read_until, testnet_book_stream

log = logging.getLogger(__name__)
MARKET = "wss://fstream.binance.com/market/ws/!miniTicker@arr"
SCHEDULE = "https://fapi.binance.com/fapi/v1/tradingSchedule"
KLINE_PATH = "/fapi/v1/klines"
KLINE_URL = "https://fapi.binance.com" + KLINE_PATH
MINUTE = 60_000
BAR_MS = market_wait_shadow.BAR_MS
SCAN_BARS = 15
BAR_CACHE_TTL = 120 * MINUTE
BACKFILL_INTERVAL = 30_000
BACKFILL_RETRY = 5 * MINUTE
CLOSE_GRACE = 10_000
ENTRY_WINDOW = 45_000
HORIZONS = (5, 15, 30, 60, 120)
MARKOUT_GRACE_MS = 75_000
MIN_24H_USDT = 5_000_000
MAX_PER_GROUP = 8
MAX_ANALYSES = 5
RANK_REFRESH_MS = 10_000
RANK_LIMIT = 20
SCHEMA = """
CREATE TABLE IF NOT EXISTS market_scan_signals (
    event_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, detected_ms INTEGER NOT NULL,
    signal_ms INTEGER NOT NULL, setup TEXT NOT NULL, action TEXT, status TEXT NOT NULL,
    reason TEXT, metrics_json TEXT NOT NULL, observed_price REAL NOT NULL,
    markouts_json TEXT NOT NULL DEFAULT '{}', quote_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_market_scan_detected ON market_scan_signals(detected_ms);
CREATE TABLE IF NOT EXISTS market_scan_health (
    id INTEGER PRIMARY KEY CHECK (id=1), checked_ms INTEGER NOT NULL, status TEXT NOT NULL,
    universe INTEGER NOT NULL, subscriptions INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS market_scan_rankings (
    id INTEGER PRIMARY KEY CHECK (id=1), checked_ms INTEGER NOT NULL,
    window_minutes INTEGER NOT NULL, rows_json TEXT NOT NULL
);
"""
PROMPT = (
    "你只评估币安测试网短线异动。输入是已收盘行情摘要。"
    "如果量能和价格支持该方向、不是追高杀低且尚有短线延续空间，输出输入给出的方向。"
    "若放量冲高回落、反弹证据不足或盘口风险难以判断，输出 wait 或 skip。"
    "只输出 JSON 对象，字段 action 为 long、short、wait、skip，reason 为一句简短中文。"
)


def init(db):
    db.executescript(SCHEMA + market_wait_shadow.SCHEMA + mainnet_market_shadow.SCHEMA)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if "quote_status" not in {row[1] for row in db.execute("PRAGMA table_info(market_scan_signals)")}:
            db.execute("ALTER TABLE market_scan_signals ADD COLUMN quote_status TEXT")
    news_testnet.ensure_schema(db)


def contracts_for(catalog):
    return {row["symbol"]: row for row in (catalog or {}).get("symbols", [])
            if row.get("status") == "TRADING" and row.get("quoteAsset") == "USDT"
            and row.get("contractType") in {"PERPETUAL", "TRADIFI_PERPETUAL"}}


def scan_setup(bars):
    if len(bars) != SCAN_BARS or any(b["time"] - a["time"] != BAR_MS for a, b in zip(bars, bars[1:])):
        return None
    current = bars[-1]
    earlier = bars[:-3]
    base = median(sum(b["quote"] for b in earlier[i:i + 3]) for i in range(0, 12, 3))
    if base <= 0:
        return None
    volume_ratio = sum(b["quote"] for b in bars[-3:]) / base
    move = current["close"] / earlier[-1]["close"] - 1
    if volume_ratio < 1.5 or abs(move) < .015:
        return None
    peak = max(b["high"] for b in earlier)
    trough = min(b["low"] for b in bars[-6:])
    if move > 0 and trough / peak - 1 <= -.02 and current["close"] >= bars[-2]["high"]:
        setup, action = "rebound", "long"
    elif current["close"] > peak:
        setup, action = "breakout", "long"
    elif current["close"] < min(b["low"] for b in earlier):
        setup, action = "breakout", "short"
    else:
        return None
    return {"setup": setup, "direction": action, "move_pct": round(move * 100, 4),
            "volume_ratio": round(volume_ratio, 4), "close": current["close"],
            "last_bar_range_pct": round((current["high"] - current["low"]) / current["close"] * 100, 4),
            "wait_shadow": {"high": current["high"], "low": current["low"],
                            "base_volume": base / 3, "breakout_level": peak}}


def model_result(request, symbol, signal):
    metrics = {key: value for key, value in signal.items() if key != "wait_shadow"}
    text = request([{"role": "system", "content": PROMPT},
                    {"role": "user", "content": json.dumps({"symbol": symbol, **metrics})}],
                   timeout=(3, 7), temperature=0, json_mode=True)
    obj = json.loads(text)
    action, reason = obj["action"], obj["reason"]
    if action not in (signal["direction"], "wait", "skip") or not isinstance(reason, str) or not reason.strip():
        raise ValueError("invalid market scan model response")
    return action, reason.strip()[:240]


def signal_claim(db, key, symbol, stamp, observed, signal):
    with closing(db.connect()) as conn, conn:
        return bool(conn.execute(
            """INSERT INTO market_scan_signals
               (event_key,symbol,detected_ms,signal_ms,setup,status,metrics_json,observed_price)
               VALUES (?,?,?,?,?,'detected',?,?) ON CONFLICT(event_key) DO NOTHING""",
            (key, symbol, observed, stamp, signal["setup"], json.dumps(signal), signal["close"]),
        ).rowcount)


def signal_status(db, key, status, *, action=None, reason=None, watch=None, quote_status=None):
    with closing(db.connect()) as conn, conn:
        conn.execute("""UPDATE market_scan_signals SET status=?,action=COALESCE(?,action),
                     reason=COALESCE(?,reason),quote_status=COALESCE(?,quote_status)
                     WHERE event_key=?""", (status, action, reason, quote_status, key))
        if watch is not None:
            market_wait_shadow.arm(conn, key, *watch)


def read_schedule(proxy):
    from rest_backoff import fapi_public_get

    with requests.Session() as session:
        session.trust_env = False
        response = fapi_public_get(
            session, SCHEDULE, "/fapi/v1/tradingSchedule", background=True,
            proxies={"https": proxy} if proxy else None, timeout=(4, 6),
        )
        if response.status_code != 200:
            return None
        body = response.json()
        return body.get("marketSchedules") if isinstance(body, dict) else None


def closed_bar(values):
    try:
        opened, closed, high, low, price, quote = values
        opened, closed = int(opened), int(closed)
        high, low, price, quote = map(float, (high, low, price, quote))
    except (TypeError, ValueError, OverflowError):
        return None
    if opened % BAR_MS or closed != opened + BAR_MS - 1:
        return None
    if not all(map(math.isfinite, (low, price, high, quote))) or not 0 < low <= price <= high or quote < 0:
        return None
    return {"time": opened, "high": high, "low": low, "close": price, "quote": quote}


def fetch_closed_bars(symbol, start, end, proxy):
    from rest_backoff import fapi_public_get

    try:
        with requests.Session() as session:
            session.trust_env = False
            response = fapi_public_get(
                session, KLINE_URL, KLINE_PATH, background=True,
                params={"symbol": symbol, "interval": "5m", "startTime": start,
                        "endTime": end + BAR_MS - 1, "limit": (end - start) // BAR_MS + 1},
                proxies={"https": proxy} if proxy else None, timeout=(3, 5),
            )
            if response.status_code != 200:
                return []
            payload = response.json()
    except (requests.RequestException, ValueError):
        return []
    if not isinstance(payload, list):
        return []
    rows = []
    for item in payload:
        if not isinstance(item, list) or len(item) < 8:
            continue
        row = closed_bar((item[0], item[6], item[2], item[3], item[4], item[7]))
        if row and start <= row["time"] <= end:
            rows.append(row)
    return rows


def eligible_tradfi(contract, schedule, now, deadline, config):
    blocks = config.get("market_scan_symbol_blackouts") or {}
    if int(blocks.get(contract["symbol"], 0)) > now:
        return "corporate_action_blackout"
    if contract["contractType"] != "TRADIFI_PERPETUAL":
        return None
    market = contract.get("underlyingType")
    if contract["symbol"] in {"SKHYNIXUSDT", "SAMSUNGUSDT", "HYUNDAIUSDT"}:
        market = "KR_EQUITY"
    sessions = (schedule or {}).get(market, {}).get("sessions", [])
    if not sessions:
        return "schedule_unavailable"
    if not any(row.get("type") == "REGULAR" and row["startTime"] <= now
               and row["endTime"] >= deadline + news_testnet.SCAN_HOLD_SECONDS * 1000 for row in sessions):
        return "market_not_regular"
    return None


def health(db, status, seen, watched):
    with closing(db.connect()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO market_scan_health VALUES(1,?,?,?,?)",
                     (now_ms(), status, seen, watched))


def store_ranking(db, stamp, window_minutes, rows):
    if not rows:
        return
    with closing(db.connect()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO market_scan_rankings VALUES(1,?,?,?)",
                     (stamp, window_minutes, json.dumps(rows, allow_nan=False)))


def update_markouts(db, ticks, now):
    with closing(db.connect()) as conn, conn:
        rows = conn.execute("""SELECT event_key,symbol,signal_ms,observed_price,markouts_json
                             FROM market_scan_signals WHERE signal_ms>=?""", (now - max(HORIZONS) * MINUTE - 2 * MARKOUT_GRACE_MS,))
        for key, symbol, stamp, entry, prior in rows:
            tick, price = ticks.get(symbol, (0, 0))
            results = json.loads(prior)
            for horizon in HORIZONS:
                target = stamp + horizon * MINUTE
                if str(horizon) in results:
                    continue
                if target <= tick < target + MARKOUT_GRACE_MS:
                    results[str(horizon)] = round((price / entry - 1) * 100, 4)
                elif now >= target + MARKOUT_GRACE_MS:
                    results[str(horizon)] = None
            new = json.dumps(results)
            if new != prior:
                conn.execute("UPDATE market_scan_signals SET markouts_json=? WHERE event_key=?", (new, key))


async def evaluate(session, db, key, symbol, signal, stamp, request, proxy, shadow_tasks=None, mainnet_tasks=None):
    try:
        action, reason = await asyncio.wait_for(asyncio.to_thread(model_result, request, symbol, signal), 12)
    except (TimeoutError, ValueError, TypeError, KeyError, requests.RequestException) as exc:
        await asyncio.to_thread(signal_status, db, key, "model_error", reason=type(exc).__name__)
        return
    if action in {"wait", "skip"}:
        watch = (symbol, stamp, signal) if action == "wait" and "wait_shadow" in signal else None
        await asyncio.to_thread(signal_status, db, key, action, action=action, reason=reason, watch=watch)
        return
    await asyncio.to_thread(signal_status, db, key, "checking_book", action=action, reason=reason)
    deadline = stamp + ENTRY_WINDOW
    if now_ms() >= deadline:
        await asyncio.to_thread(signal_status, db, key, "stale_decision")
        return
    diagnosis = {}
    connected = False
    ready = now_ms()
    quote_deadline = min(deadline, ready + 7_000)
    if mainnet_tasks is not None and len(mainnet_tasks) < mainnet_market_shadow.MAX_JOBS:
        task = asyncio.create_task(mainnet_market_shadow.observe(
            session, db, key, symbol, action, stamp, ready, quote_deadline, proxy))
        mainnet_tasks.add(task)
        task.add_done_callback(mainnet_tasks.discard)
        task.add_done_callback(report_task_result)
    try:
        async with asyncio.timeout(max(0, (quote_deadline - now_ms()) / 1000)):
            async with testnet_book_stream(session, symbol, proxy, quote_deadline) as ws:
                connected = True
                quote = await read_until(ws, symbol, quote_deadline, stamp, diagnosis=diagnosis)
    except TimeoutError:
        quote = None
        if not connected:
            diagnosis["connect_timeout"] = True
    except (aiohttp.ClientError, OSError):
        quote = None
        diagnosis["connection_error"] = True
    if quote is None:
        reason = next((name for name in ("connect_timeout", "connection_error", "stale", "invalid", "close")
                       if diagnosis.get(name)), "no_updates")
        await asyncio.to_thread(signal_status, db, key, "no_quote", quote_status=reason)
        return
    entry, blocked = entry_terms(action, quote)
    if blocked:
        await asyncio.to_thread(signal_status, db, key, blocked)
        return
    if abs(entry["reference"] / signal["close"] - 1) > .005:
        await asyncio.to_thread(signal_status, db, key, "testnet_price_deviation")
        return
    event = {"event_key": key, "stage": "confirmed", "symbol": symbol}
    end = min(deadline, quote["received_ms"] + 25_000)
    queued = await asyncio.to_thread(news_testnet.enqueue, db, event, entry, end, now_ms(),
                                     strategy=news_testnet.SCAN_STRATEGY)
    if not queued:
        await asyncio.to_thread(signal_status, db, key, "expired_or_duplicate")
    elif (shadow_tasks is not None and len(shadow_tasks) < market_wait_shadow.QUOTE_SLOTS
          and action == "long" and signal["setup"] == "breakout"):
        task = asyncio.create_task(market_wait_shadow.observe_fast(
            db, session, proxy, symbol, stamp, signal, key, entry))
        shadow_tasks.add(task)
        task.add_done_callback(shadow_tasks.discard)
        task.add_done_callback(report_task_result)


class Feed:
    def __init__(self):
        self.ticks = {}
        self.liquidity = {}
        self.day_open = {}
        self.history = defaultdict(lambda: deque(maxlen=34))
        self.bars = {}
        self.last_live_bar = {}
        self.retry_after = {}
        self.watched = set()
        self.shadow_watched = set()

    def update(self, entries, now):
        for row in entries:
            try:
                symbol, stamp = row["s"], int(row["E"])
                price, value = float(row["c"]), float(row["q"])
            except (KeyError, ValueError, TypeError):
                continue
            if (not symbol.endswith("USDT") or abs(stamp - now) > 8_000
                    or not math.isfinite(price) or price <= 0
                    or not math.isfinite(value) or value < MIN_24H_USDT
                    or stamp <= self.ticks.get(symbol, (0, 0))[0]):
                continue
            self.ticks[symbol] = (stamp, price)
            self.liquidity[symbol] = value
            try:
                opened = float(row["o"])
                if math.isfinite(opened) and opened > 0:
                    self.day_open[symbol] = opened
            except (KeyError, TypeError, ValueError):
                pass
            hist = self.history[symbol]
            if not hist or stamp - hist[-1][0] >= 30_000:
                hist.append((stamp, price))

    def leaderboard(self, contracts, now):
        rows = []
        for symbol, (stamp, price) in self.ticks.items():
            if now - stamp > 15_000:
                continue
            hist = self.history[symbol]

            def change(minutes):
                target = stamp - minutes * MINUTE
                reference = next(((ts, old) for ts, old in reversed(hist) if ts <= target), None)
                if reference and target - reference[0] <= 45_000:
                    return round((price / reference[1] - 1) * 100, 4)
                return None

            opened = self.day_open.get(symbol)
            rows.append({
                "symbol": symbol, "contract_type": contracts.get(symbol, {}).get("contractType"),
                "last_price": price, "change_5m": change(5), "change_15m": change(15),
                "change_24h": round((price / opened - 1) * 100, 4) if opened else None,
                "quote_volume_24h": self.liquidity[symbol],
            })
        field, window = ("change_5m", 5) if any(row["change_5m"] is not None for row in rows) else ("change_24h", 1440)
        rows = [row for row in rows if row[field] is not None]
        rows.sort(key=lambda row: (-abs(row[field]), -row["quote_volume_24h"], row["symbol"]))
        return window, rows[:RANK_LIMIT]


    def pick(self, contracts, now):
        groups = defaultdict(list)
        for symbol, (stamp, price) in self.ticks.items():
            if now - stamp > 15_000:
                continue
            hist = self.history[symbol]
            past = next((old for t, old in hist if 4 * MINUTE <= stamp - t <= 6 * MINUTE), None)
            move = abs(price / past - 1) if past else 0
            # Prewarm the busiest pairs and retain a fixed budget of anomaly candidates.
            group = (contracts.get(symbol) or {}).get("contractType", "PERPETUAL")
            groups[group].append((move, self.liquidity[symbol], symbol))
        selected = set()
        for group in groups.values():
            liquid = sorted(group, key=lambda item: item[1], reverse=True)[:3]
            selected.update(row[-1] for row in liquid)
            remaining = [row for row in group if row not in liquid]
            ranked = sorted(remaining, key=lambda row: (row[0] >= .006,
                            row[-1] in self.watched, row[0], row[1]), reverse=True)
            selected.update(row[-1] for row in ranked[:MAX_PER_GROUP - len(liquid)])
        return selected

    def merge_bars(self, symbol, rows, *, live=False):
        if not rows:
            return
        cached = {row["time"]: row for row in self.bars.get(symbol, ())}
        for row in rows:
            if live or row["time"] not in cached:
                cached[row["time"]] = row
        self.bars[symbol] = [cached[ts] for ts in sorted(cached)[-SCAN_BARS:]]

    def prune_bars(self, now):
        for symbol, bars in list(self.bars.items()):
            if now - bars[-1]["time"] > BAR_CACHE_TTL:
                del self.bars[symbol]
                self.last_live_bar.pop(symbol, None)
        self.retry_after = {symbol: until for symbol, until in self.retry_after.items() if until > now}

    def backfill_candidate(self, contracts, now):
        latest = ((now - CLOSE_GRACE) // BAR_MS - 1) * BAR_MS
        oldest = latest - (SCAN_BARS - 1) * BAR_MS
        for symbol in sorted(self.watched & contracts.keys(),
                             key=lambda symbol: (-self.liquidity.get(symbol, 0), symbol)):
            if self.retry_after.get(symbol, 0) > now:
                continue
            known = {row["time"] for row in self.bars.get(symbol, ())}
            missing = [ts for ts in range(oldest, latest + 1, BAR_MS) if ts not in known]
            if missing:
                self.retry_after[symbol] = now + BACKFILL_RETRY
                return symbol, missing[0], missing[-1]
        return None

    def close_bar(self, payload, now):
        symbol, bar = payload["s"], payload["k"]
        if symbol not in self.watched and symbol not in self.shadow_watched:
            return None
        if bar.get("x") is not True:
            return None
        row = closed_bar((bar.get("t"), bar.get("T"), bar.get("h"), bar.get("l"), bar.get("c"), bar.get("q")))
        if not row:
            return None
        opened = row["time"]
        stamp = opened + BAR_MS
        if not 0 <= now - stamp < ENTRY_WINDOW or opened <= self.last_live_bar.get(symbol, -1):
            return None
        self.last_live_bar[symbol] = opened
        self.merge_bars(symbol, [row], live=True)
        hist = self.bars[symbol]
        if hist[-1]["time"] != opened or symbol not in self.watched:
            return None
        signal = scan_setup(hist)
        return (symbol, stamp, signal) if signal else None

    async def subscribe(self, ws, watched, *, pending_shadow=(), reconnecting=False):
        extras = [symbol for symbol in pending_shadow if symbol not in watched]
        shadow = set(extras[:market_wait_shadow.SHADOW_KLINE_SLOTS])
        target = watched | shadow
        current = set() if reconnecting else self.watched | self.shadow_watched
        for request_id, method, symbols in ((1, "UNSUBSCRIBE", current - target),
                                           (2, "SUBSCRIBE", target - current)):
            if symbols:
                await ws.send_json({"method": method, "id": request_id,
                                    "params": [f"{symbol.lower()}@kline_5m" for symbol in sorted(symbols)]})
        self.watched = watched
        self.shadow_watched = shadow


async def watch(db, get_config, request, session):
    from binance_auto_trade import BASE_URL
    from jin10_collector import CATALOG, read_catalog

    with closing(db.connect()) as conn:
        init(conn)
    backoff = 5
    tasks = set()
    shadow_tasks = set()
    mainnet_tasks = set()
    schedule_task = None
    backfill_task = None
    next_backfill = next_schedule = budget_window = analyses = 0
    schedule = None
    feed = Feed()
    try:
        while True:
            cfg = get_config()
            if cfg.get("market_scan_enabled") is not True:
                await asyncio.to_thread(health, db, "disabled", 0, 0)
                await asyncio.sleep(15)
                continue
            proxy = cfg.get("proxy")
            scan_at = rank_at = 0
            reconnecting = True
            contracts = {}
            try:
                async with asyncio.timeout(12):
                    ws = await session.ws_connect(MARKET, proxy=proxy)
                async with ws:
                    while True:
                        msg = await ws.receive(timeout=20)
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            raise OSError("market scan websocket closed")
                        value = msg.json()
                        now = now_ms()
                        if isinstance(value, list):
                            feed.update(value, now)
                            backoff = 5
                        elif "code" in value and "id" in value:
                            raise ValueError("market scan subscription rejected")
                        if now >= scan_at:
                            cfg = get_config()
                            if cfg.get("market_scan_enabled") is not True:
                                break
                            contracts = contracts_for(read_catalog(CATALOG, now / 1000))
                            feed.prune_bars(now)
                            pending_shadow = await asyncio.to_thread(
                                market_wait_shadow.pending_symbols, db, now - ENTRY_WINDOW)
                            await feed.subscribe(ws, feed.pick(contracts, now),
                                                 pending_shadow=pending_shadow, reconnecting=reconnecting)
                            reconnecting = False
                            await asyncio.to_thread(health, db, "live", len(feed.ticks), len(feed.watched))
                            await asyncio.to_thread(update_markouts, db, dict(feed.ticks), now)
                            await asyncio.to_thread(market_wait_shadow.expire, db, now)
                            scan_at = now + MINUTE
                            if schedule_task and schedule_task.done():
                                try:
                                    schedule = schedule_task.result()
                                except (requests.RequestException, TypeError, ValueError):
                                    schedule = None
                                schedule_task = None
                            if now >= next_schedule and schedule_task is None:
                                schedule_task = asyncio.create_task(asyncio.to_thread(read_schedule, proxy))
                                next_schedule = now + 60 * MINUTE
                        if backfill_task and backfill_task[1].done():
                            symbol, job = backfill_task
                            backfill_task = None
                            feed.merge_bars(symbol, job.result())
                        if backfill_task is None and now >= next_backfill:
                            missing = feed.backfill_candidate(contracts, now)
                            if missing:
                                symbol, start, end = missing
                                job = asyncio.create_task(asyncio.to_thread(fetch_closed_bars, symbol, start, end, proxy))
                                backfill_task = (symbol, job)
                                next_backfill = now + BACKFILL_INTERVAL
                        if isinstance(value, list) and now >= rank_at:
                            window, ranking = feed.leaderboard(contracts, now)
                            await asyncio.to_thread(store_ranking, db, now, window, ranking)
                            rank_at = now + RANK_REFRESH_MS
                        if not isinstance(value, dict) or value.get("e") != "kline":
                            continue
                        symbol = value["s"]
                        previous = feed.last_live_bar.get(symbol)
                        candidate = feed.close_bar(value, now)
                        if feed.last_live_bar.get(symbol) != previous:
                            await check_wait_shadow(db, session, proxy, symbol, value, feed, shadow_tasks)
                        if not candidate:
                            continue
                        symbol, stamp, signal = candidate
                        key = f"market_scan:{symbol}:{stamp}"
                        if not await asyncio.to_thread(signal_claim, db, key, symbol, stamp, now, signal):
                            continue
                        contract = contracts.get(symbol)
                        reason = "no_testnet_contract" if not contract else eligible_tradfi(
                            contract, schedule, now, stamp + ENTRY_WINDOW, cfg)
                        if reason is None and not news_testnet.testnet_enabled(cfg, BASE_URL, news_testnet.SCAN_STRATEGY):
                            reason = "testnet_disabled"
                        min_volume = cfg.get("market_scan_entry_min_volume_ratio", 1.5)
                        if reason is None and signal["volume_ratio"] < min_volume:
                            reason = "low_entry_volume"
                        minute = now // MINUTE
                        if minute != budget_window:
                            budget_window, analyses = minute, 0
                        if reason is None and (analyses >= MAX_ANALYSES or len(tasks) >= MAX_ANALYSES):
                            reason = "analysis_budget"
                        if reason:
                            await asyncio.to_thread(signal_status, db, key, reason)
                            continue
                        analyses += 1
                        task = asyncio.create_task(evaluate(
                            session, db, key, symbol, signal, stamp, request, proxy, shadow_tasks, mainnet_tasks))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                        task.add_done_callback(report_task_result)
            except (TimeoutError, aiohttp.ClientError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                log.warning("Market scan reconnect (%s)", type(exc).__name__)
                await asyncio.to_thread(health, db, "reconnecting", 0, 0)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)
    finally:
        pending = list(tasks | shadow_tasks | mainnet_tasks)
        if schedule_task:
            pending.append(schedule_task)
        if backfill_task:
            pending.append(backfill_task[1])
        for running in pending:
            running.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def check_wait_shadow(db, session, proxy, symbol, payload, feed, tasks):
    bar = dict(feed.bars[symbol][-1])
    if bar["time"] != feed.last_live_bar[symbol]:
        return
    try:
        opened = float(payload["k"]["o"])
    except (KeyError, TypeError, ValueError):
        return
    if not bar["low"] <= opened <= bar["high"]:
        return
    bar["open"] = opened
    stamp = bar["time"] + BAR_MS
    for key, direction, level, methods in await asyncio.to_thread(
            market_wait_shadow.claims, db, symbol, stamp, bar):
        if len(tasks) >= market_wait_shadow.QUOTE_SLOTS:
            await asyncio.to_thread(market_wait_shadow.update, db, key, methods, "quote_budget")
            continue
        task = asyncio.create_task(market_wait_shadow.observe(
            db, session, proxy, symbol, stamp, bar["close"], key, direction, level, methods))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        task.add_done_callback(report_task_result)


def report_task_result(task):
    if not task.cancelled() and (exc := task.exception()):
        log.error("Market scan analysis failed (%s)", type(exc).__name__)
