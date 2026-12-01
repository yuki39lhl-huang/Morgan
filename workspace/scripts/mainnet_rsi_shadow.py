"""Compare public Binance mainnet RSI with the local testnet candle cache."""
import argparse
import asyncio
import fcntl
import json
import logging
import math
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import numpy as np
import requests

from news_event_quotes import read_until
from rest_backoff import fapi_public_get
from rsi_fade import HOUR_MS, rsi_side, wilder_rsi

SCRIPT_DIR = Path(__file__).resolve().parent
LOG_DIR = SCRIPT_DIR.parents[1] / "logs"
DEST = LOG_DIR / "mainnet-shadow" / "rsi.sqlite3"
TESTNET_CACHE = LOG_DIR / "binance_closed_1h_klines.json"
KLINES = "/fapi/v1/klines"
MARKET_STREAM = "wss://fstream.binance.com/market/stream?streams="
BOOK_STREAM = "wss://fstream.binance.com/public/ws"
KLINE_KEEP = 120
BOOK_WINDOW = 45_000
BACKFILL_INTERVAL = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS mainnet_bars (
    symbol TEXT NOT NULL, open_ms INTEGER NOT NULL, close REAL NOT NULL,
    PRIMARY KEY(symbol,open_ms)
);
CREATE TABLE IF NOT EXISTS mainnet_ohlc (
    symbol TEXT NOT NULL, open_ms INTEGER NOT NULL, open REAL NOT NULL,
    high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume REAL NOT NULL,
    PRIMARY KEY(symbol,open_ms)
);
CREATE TABLE IF NOT EXISTS mainnet_live_quotes (
    symbol TEXT PRIMARY KEY, price REAL NOT NULL, checked_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rsi_comparisons (
    symbol TEXT NOT NULL, open_ms INTEGER NOT NULL, recorded_ms INTEGER NOT NULL,
    mainnet_close REAL NOT NULL, testnet_close REAL NOT NULL,
    mainnet_rsi REAL NOT NULL, testnet_rsi REAL NOT NULL,
    mainnet_signal TEXT, testnet_signal TEXT, book_json TEXT,
    PRIMARY KEY(symbol,open_ms)
);
CREATE TABLE IF NOT EXISTS feed_status (
    id INTEGER PRIMARY KEY CHECK (id=1), status TEXT NOT NULL, checked_ms INTEGER NOT NULL
);
"""
log = logging.getLogger(__name__)


def now_ms():
    return time.time_ns() // 1_000_000


def closed_point(opened, closed, price, now):
    try:
        opened, closed, price = int(opened), int(closed), float(price)
    except (TypeError, ValueError, OverflowError):
        return None
    if opened >= 0 and opened % HOUR_MS == 0 and closed == opened + HOUR_MS - 1 <= now:
        if math.isfinite(price) and price > 0:
            return opened, price
    return None


def rest_points(rows, now):
    for row in rows:
        if isinstance(row, list) and len(row) >= 7:
            point = closed_point(row[0], row[6], row[4], now)
            if point is not None:
                yield point


def closed_candle(row, now):
    if not isinstance(row, (list, tuple)) or len(row) < 7:
        return None
    point = closed_point(row[0], row[6], row[4], now)
    if point is None:
        return None
    try:
        opened, high, low, close, volume = map(float, row[1:6])
    except (TypeError, ValueError, OverflowError):
        return None
    if (all(math.isfinite(value) for value in (opened, high, low, close, volume))
            and 0 < low <= min(opened, close) <= max(opened, close) <= high and volume >= 0):
        return (point[0], opened, high, low, close, volume)
    return None


def save_ohlc(db, symbol, candles):
    if not candles:
        return
    with db:
        db.executemany("INSERT OR IGNORE INTO mainnet_ohlc VALUES(?,?,?,?,?,?,?)",
                       ((symbol, *bar) for bar in candles))
        save_bars(db, symbol, ((bar[0], bar[4]) for bar in candles))


def load_testnet(path, now):
    try:
        payload = json.loads(path.read_text())
        host = urlsplit(payload.get("market", "")).hostname
        if host not in {"testnet.binancefuture.com", "demo-fapi.binance.com"}:
            return {}
        return {symbol: list(rest_points(rows, now)) for symbol, rows in payload["candles"].items()
                if isinstance(rows, list)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def save_bars(db, symbol, rows):
    with db:
        db.executemany(
            "INSERT OR IGNORE INTO mainnet_bars VALUES(?,?,?)",
            ((symbol, *point) for point in rows),
        )


def compare(db, cache, symbols, now):
    latest = (now // HOUR_MS - 1) * HOUR_MS
    pending_books = []
    with db:
        for symbol in symbols:
            main = dict(db.execute(
                "SELECT open_ms,close FROM mainnet_bars WHERE symbol=? AND open_ms<=? ORDER BY open_ms DESC LIMIT ?",
                (symbol, latest, KLINE_KEEP),
            ))
            test = dict(cache.get(symbol, []))
            times = np.array(sorted(main.keys() & test.keys()), dtype=np.int64)
            if not len(times):
                continue
            recorded = {row[0] for row in db.execute(
                "SELECT open_ms FROM rsi_comparisons WHERE symbol=? AND open_ms>=?",
                (symbol, int(times[0])),
            )}
            a = wilder_rsi(np.array([main[t] for t in times]), times)
            b = wilder_rsi(np.array([test[t] for t in times]), times)
            for t, main_rsi, test_rsi in zip(times, a, b):
                if t in recorded or not math.isfinite(main_rsi) or not math.isfinite(test_rsi):
                    continue
                t = int(t)
                x, y = rsi_side(main_rsi), rsi_side(test_rsi)
                inserted = db.execute(
                    """INSERT OR IGNORE INTO rsi_comparisons
                       VALUES (?,?,?,?,?,?,?,?,?,NULL)""",
                    (symbol, t, now, main[t], test[t], float(main_rsi), float(test_rsi), x, y),
                ).rowcount
                if inserted and (x or y) and 0 <= now - t - HOUR_MS < BOOK_WINDOW:
                    pending_books.append((symbol, t))
    return pending_books


def fetch_history(symbol, latest, proxy):
    with requests.Session() as session:
        session.trust_env = False
        response = fapi_public_get(
            session, "https://fapi.binance.com" + KLINES, KLINES, background=True,
            params={"symbol": symbol + "USDT", "interval": "1h", "limit": KLINE_KEEP,
                    "endTime": latest + HOUR_MS - 1},
            proxies={"https": proxy} if proxy else None, timeout=(3, 6),
        )
        if response.status_code != 200:
            log.warning("补线 %s HTTP %s", symbol, response.status_code)
            return []
        rows = response.json()
        return [bar for row in rows if (bar := closed_candle(row, latest + HOUR_MS - 1))] if isinstance(rows, list) else []


async def backfill(db, symbols, proxy):
    while True:
        for symbol in symbols:
            latest = (now_ms() // HOUR_MS - 1) * HOUR_MS
            # 给刚收盘的 WebSocket 留出传输时间。
            if now_ms() - (latest + HOUR_MS) >= BOOK_WINDOW:
                oldest = latest - (KLINE_KEEP - 1) * HOUR_MS
                count = db.execute(
                    "SELECT COUNT(*) FROM mainnet_ohlc WHERE symbol=? AND open_ms BETWEEN ? AND ?",
                    (symbol, oldest, latest),
                ).fetchone()[0]
                if count < KLINE_KEEP:
                    try:
                        save_ohlc(db, symbol, await asyncio.to_thread(fetch_history, symbol, latest, proxy))
                    except (requests.RequestException, ValueError) as exc:
                        log.warning("补线 %s %s", symbol, type(exc).__name__)
                    await asyncio.sleep(BACKFILL_INTERVAL)
        await asyncio.sleep(BACKFILL_INTERVAL)


async def observe_books(db, session, proxy, rows):
    async def read(symbol, opened):
        pair = symbol + "USDT"
        closed = opened + HOUR_MS
        deadline = min(closed + BOOK_WINDOW, now_ms() + 7000)
        quote = None
        try:
            if deadline > now_ms():
                async with asyncio.timeout((deadline - now_ms()) / 1000):
                    async with session.ws_connect(f"{BOOK_STREAM}/{pair.lower()}@bookTicker", proxy=proxy) as ws:
                        quote = await read_until(ws, pair, deadline, closed)
        except (TimeoutError, aiohttp.ClientError, OSError):
            pass
        result = {"status": "observed" if quote else "no_fresh_quote", "quote": quote}
        with db:
            db.execute("UPDATE rsi_comparisons SET book_json=? WHERE symbol=? AND open_ms=?",
                       (json.dumps(result), symbol, opened))

    # 单轮最多三条盘口订阅同时连接，过时的候选只留状态。
    for i in range(0, len(rows), 3):
        await asyncio.gather(*(read(*row) for row in rows[i:i + 3]))


async def compare_loop(db, session, proxy, symbols):
    while True:
        now = now_ms()
        rows = compare(db, load_testnet(TESTNET_CACHE, now), symbols, now)
        await observe_books(db, session, proxy, rows)
        await asyncio.sleep(5 if now % HOUR_MS < 60_000 else 20)


async def stream_bars(db, session, symbols, proxy):
    url = MARKET_STREAM + "/".join(s.lower() + "usdt@kline_1h" for s in symbols)
    pairs = {s + "USDT": s for s in symbols}
    delay = 3
    while True:
        try:
            async with asyncio.timeout(12):
                ws = await session.ws_connect(url, proxy=proxy, heartbeat=20)
            next_health = 0
            next_quote = {}
            async with ws:
                async for message in ws:
                    if message.type != aiohttp.WSMsgType.TEXT:
                        break
                    envelope = message.json()
                    if not isinstance(envelope, dict) or not isinstance(data := envelope.get("data"), dict):
                        continue
                    bar = data.get("k", {})
                    if not isinstance(bar, dict):
                        continue
                    if data.get("e") != "kline" or bar.get("i") != "1h" or bar.get("s") not in pairs:
                        continue
                    now = now_ms()
                    if now >= next_health:
                        with db:
                            db.execute("INSERT OR REPLACE INTO feed_status VALUES(1,'live',?)", (now,))
                        next_health = now + 30_000
                    delay = 3
                    symbol = pairs[bar["s"]]
                    if now >= next_quote.get(symbol, 0):
                        try:
                            price, stamp = float(bar["c"]), int(data["E"])
                        except (KeyError, TypeError, ValueError, OverflowError):
                            price, stamp = 0, 0
                        if math.isfinite(price) and price > 0 and abs(now - stamp) <= 30_000:
                            with db:
                                db.execute("INSERT OR REPLACE INTO mainnet_live_quotes VALUES(?,?,?)",
                                           (symbol, price, stamp))
                            next_quote[symbol] = now + 5_000
                    if bar.get("x") is True:
                        row = tuple(bar.get(key) for key in ("t", "o", "h", "l", "c", "v", "T"))
                        if candle := closed_candle(row, now):
                            save_ohlc(db, symbol, [candle])
            raise ConnectionError("closed")
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
            with db:
                db.execute("INSERT OR REPLACE INTO feed_status VALUES(1,'reconnecting',?)", (now_ms(),))
            log.warning("主网只读行情重连 %s", type(exc).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def run(db, symbols, proxy):
    async with aiohttp.ClientSession() as session, asyncio.TaskGroup() as tasks:
        tasks.create_task(stream_bars(db, session, symbols, proxy))
        tasks.create_task(backfill(db, symbols, proxy))
        tasks.create_task(compare_loop(db, session, proxy, symbols))


def print_summary(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        state = db.execute("SELECT status,checked_ms FROM feed_status WHERE id=1").fetchone()
        stats = db.execute(
            """SELECT symbol,COUNT(*),SUM(mainnet_signal IS NOT testnet_signal),MAX(open_ms)
               FROM rsi_comparisons WHERE open_ms>=? GROUP BY symbol""", (now_ms() - 49 * HOUR_MS,),
        ).fetchall()
        latest = db.execute(
            """SELECT symbol,open_ms,mainnet_rsi,testnet_rsi,mainnet_signal,testnet_signal
               FROM rsi_comparisons WHERE mainnet_signal IS NOT testnet_signal
               ORDER BY open_ms DESC LIMIT 6""",
        ).fetchall()
        print(json.dumps({"feed": state, "last_48h": stats, "latest_differences": latest}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--watch", action="store_true")
    mode.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    if args.summary:
        print_summary(DEST)
        return
    config = json.loads((SCRIPT_DIR / "config.json").read_text())
    symbols = list(dict.fromkeys(config.get("rsi_fade", {}).get("symbols", [])))
    if not symbols or any(not isinstance(s, str) or not re.fullmatch("[A-Z0-9]+", s) for s in symbols):
        parser.error("缺少有效 RSI 币池")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    DEST.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with DEST.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "主网 RSI 影子进程已运行\n")
        with closing(sqlite3.connect(DEST, timeout=2)) as db:
            db.executescript(SCHEMA)
            asyncio.run(run(db, symbols, config.get("proxy")))


if __name__ == "__main__":
    main()
