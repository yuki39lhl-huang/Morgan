"""Read-only paired mainnet and testnet top-of-book estimates for anomaly signals."""

import argparse
import asyncio
import json
import logging
import sqlite3
from contextlib import closing

import aiohttp

from market_wait_shadow import exit_net
from news_entry_shadow import entry_terms
from news_event_quotes import STREAM, book_stream, now_ms, read_until

MAINNET = "wss://fstream.binance.com/public/ws"
HORIZONS = (5, 15)
QUOTE_GRACE_MS = 8_000
MAX_QUOTE_SKEW_MS = 5_000
MAX_JOBS = 3
log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS mainnet_market_shadow (
    event_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, action TEXT NOT NULL,
    signal_ms INTEGER NOT NULL, result_json TEXT NOT NULL
);
"""


async def capture(session, base, proxy, symbol, action, ready, deadline):
    result = {"status": "connect_error", "horizons": {}}
    connected = False
    try:
        async with asyncio.timeout(max(0, (deadline - now_ms()) / 1000)) as opening:
            async with book_stream(session, base, symbol, proxy, deadline) as socket:
                connected = True
                opening.reschedule(None)
                result["status"] = "no_quote"
                quote = await read_until(socket, symbol, deadline, ready)
                if quote is None:
                    return result
                entry, blocked = entry_terms(action, quote)
                result["quote"] = quote
                mid = (quote["ask"] + quote["bid"]) / 2
                result["spread_bps"] = round(10_000 * (quote["ask"] - quote["bid"]) / mid, 4)
                side = "ask" if action == "long" else "bid"
                result["top_depth_usdt"] = round(quote[side] * quote[side + "_qty"], 4)
                result["status"] = blocked or "partial"
                if entry is None:
                    return result
                result["entry"] = entry
                for minutes in HORIZONS:
                    target = ready + minutes * 60_000
                    while now_ms() < target + QUOTE_GRACE_MS:
                        next_quote = await read_until(socket, symbol, target + QUOTE_GRACE_MS, target)
                        if next_quote is None:
                            break
                        pnl = exit_net(entry, next_quote)
                        if pnl is not None:
                            result["horizons"][str(minutes)] = {
                                "net_usdt": pnl, "exchange_ms": next_quote["exchange_ms"],
                            }
                            break
                if len(result["horizons"]) == len(HORIZONS):
                    result["status"] = "complete"
    except TimeoutError:
        if not connected:
            result["status"] = "connect_timeout"
    except (aiohttp.ClientError, OSError):
        pass
    return result


def paired_horizons(mainnet, testnet):
    if "entry" not in mainnet or "entry" not in testnet:
        return {}
    if abs(mainnet["quote"]["exchange_ms"] - testnet["quote"]["exchange_ms"]) > MAX_QUOTE_SKEW_MS:
        return {}
    pairs = {}
    for minutes, main in mainnet["horizons"].items():
        test = testnet["horizons"].get(minutes)
        if test and abs(main["exchange_ms"] - test["exchange_ms"]) <= MAX_QUOTE_SKEW_MS:
            pairs[minutes] = {"mainnet_net_usdt": main["net_usdt"], "testnet_net_usdt": test["net_usdt"]}
    return pairs


def save(db, key, symbol, action, stamp, result):
    with closing(db.connect()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO mainnet_market_shadow VALUES (?,?,?,?,?)",
                     (key, symbol, action, stamp, json.dumps(result, allow_nan=False)))


async def observe(session, db, key, symbol, action, stamp, ready, deadline, proxy):
    mainnet, testnet = await asyncio.gather(
        capture(session, MAINNET, proxy, symbol, action, ready, deadline),
        capture(session, STREAM, proxy, symbol, action, ready, deadline),
    )
    await asyncio.to_thread(save, db, key, symbol, action, stamp, {
        "mainnet": mainnet, "testnet": testnet, "paired": paired_horizons(mainnet, testnet),
    })


def report(db):
    with closing(db.connect(readonly=True)) as conn:
        rows = [json.loads(row[0]) for row in conn.execute("SELECT result_json FROM mainnet_market_shadow")]
    print(f"只读对照信号 {len(rows)} 条")
    for minutes in HORIZONS:
        pairs = [row["paired"][str(minutes)] for row in rows if str(minutes) in row["paired"]]
        print(f"{minutes} 分钟双边同时间样本 {len(pairs)} 条")
        for venue in ("mainnet", "testnet"):
            if pairs:
                print(venue, round(sum(row[venue + "_net_usdt"] for row in pairs), 4), "USDT")


if __name__ == "__main__":
    import trade_db
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        report(trade_db)
    except sqlite3.OperationalError as exc:
        if "no such table: mainnet_market_shadow" not in str(exc):
            raise
        print("采集进程尚未初始化")
