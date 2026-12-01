"""Read-only testnet replay of alternative holding limits for filled anomaly trades."""

import asyncio
import json
from contextlib import closing
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from zoneinfo import ZoneInfo

import requests

from news_testnet import round_price
from rest_backoff import fapi_public_get

MINUTE = 60_000
HORIZONS = (30, 60, 120)
# Fixed shadow hypothesis. Both approaches use the original stop and 60-minute cap.
TRAIL_START = .03
TRAIL_GIVEBACK = .35
FEE = .0005
EXIT_SLIPPAGE = .0005
TESTNET = "https://testnet.binancefuture.com"
ZONE = ZoneInfo("Asia/Shanghai")
SCHEMA = """
CREATE TABLE IF NOT EXISTS market_exit_shadow (
    trade_id TEXT PRIMARY KEY, checked_ms INTEGER NOT NULL, result_json TEXT
);
"""


def _candles(session, endpoint, symbol, first, last, proxy):
    path = "/fapi/v1/" + endpoint
    result = fapi_public_get(
        session, TESTNET + path, path, background=True,
        params={"symbol": symbol, "interval": "1m", "startTime": first,
                "endTime": last + MINUTE - 1, "limit": (last - first) // MINUTE + 1},
        timeout=(3, 6), proxies={"https": proxy} if proxy else None,
    )
    if result.status_code != 200:
        raise ValueError("testnet candles unavailable")
    return {int(bar[0]): tuple(float(field) for field in bar[1:5]) for bar in result.json()}


def _early_exit(order):
    if not order["early_ts"]:
        return None
    early = datetime.fromisoformat(order["early_ts"])
    early = early.replace(tzinfo=ZONE) if early.tzinfo is None else early
    return int(early.timestamp() * 1000)


def replay_profit_protection(order, marks, prices, trigger, *, trailing):
    first = ((order["opened_ms"] + MINUTE - 1) // MINUTE) * MINUTE
    end = first + 60 * MINUTE
    entry, qty = order["entry_price"], order["quantity"]
    sign = 1 if order["direction"] == "LONG" else -1
    peak = 0.0
    early = _early_exit(order)
    if early is not None and not order["opened_ms"] <= early <= order["opened_ms"] + 60 * MINUTE:
        early = None
    armed_exit = False
    reason = "time"
    for stamp in range(first, end + MINUTE, MINUTE):
        opened = prices[stamp][0]
        if early is not None and early < stamp:
            stamp, reason = early, "recorded_early"
            break
        if armed_exit or stamp == end:
            exit_price = opened
            reason = "trail" if armed_exit else "time"
            break
        if early is not None and early < stamp + MINUTE:
            stamp, reason = early, "recorded_early"
            break
        _, high, low, close = marks[stamp]
        if (sign == 1 and low <= trigger) or (sign == -1 and high >= trigger):
            exit_price = min(trigger, opened) if sign == 1 else max(trigger, opened)
            reason = "stop"
            break
        unrealized = sign * (close / entry - 1)
        peak = max(peak, unrealized)
        armed_exit = trailing and peak >= TRAIL_START and unrealized <= peak * (1 - TRAIL_GIVEBACK)
    if reason == "recorded_early":
        gross = order["early_pnl"]
        exit_price = entry + sign * gross / qty
    else:
        exit_price *= 1 - sign * EXIT_SLIPPAGE
        gross = sign * (exit_price - entry) * qty
    peak_usdt = max(peak * entry * qty, gross)
    return {
        "net_usdt": round(gross - FEE * (entry + exit_price) * qty, 4),
        "peak_usdt": round(peak_usdt, 4),
        "giveback_usdt": round(max(0.0, peak_usdt - gross), 4),
        "exit_ms": stamp,
        "reason": reason,
    }


def replay(order, marks, prices, trigger):
    first = ((order["opened_ms"] + MINUTE - 1) // MINUTE) * MINUTE
    entry, qty = order["entry_price"], order["quantity"]
    sign = 1 if order["direction"] == "LONG" else -1
    early_ms = _early_exit(order)
    results = {}
    for minutes in HORIZONS:
        end = first + minutes * MINUTE
        if early_ms is not None and order["opened_ms"] <= early_ms <= order["opened_ms"] + minutes * MINUTE:
            gross = order["early_pnl"]
            exit_price = entry + sign * gross / qty
            reason = "recorded_early"
        else:
            exit_price = prices[end][0]
            reason = "time"
            for stamp in range(first, end, MINUTE):
                _, high, low, _ = marks[stamp]
                if (sign == 1 and low <= trigger) or (sign == -1 and high >= trigger):
                    exit_price = min(trigger, prices[stamp][0]) if sign == 1 else max(trigger, prices[stamp][0])
                    reason = "stop"
                    break
            exit_price *= 1 - sign * EXIT_SLIPPAGE
            gross = sign * (exit_price - entry) * qty
        net = gross - FEE * (entry + exit_price) * qty
        results[str(minutes)] = {"net_usdt": round(net, 4), "reason": reason}
    results["profit_protection"] = {
        "baseline": replay_profit_protection(order, marks, prices, trigger, trailing=False),
        "trailing": replay_profit_protection(order, marks, prices, trigger, trailing=True),
    }
    return results


def summarize_profit_protection(results):
    summary = {}
    for rule in ("baseline", "trailing"):
        rows = sorted((result[rule] for result in results), key=lambda row: row["exit_ms"])
        equity = peak = drawdown = 0.0
        for row in rows:
            equity += row["net_usdt"]
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        summary[rule] = {
            "net_usdt": round(equity, 4),
            "average_giveback_usdt": round(sum(r["giveback_usdt"] for r in rows) / len(rows), 4),
            "max_drawdown_usdt": round(drawdown, 4),
        }
    return {"samples": len(results), **summary}


def sample_one(db, config, catalog, now_ms):
    if config.get("binance_testnet") is not True or not catalog:
        return
    with closing(db.connect(readonly=True)) as conn:
        row = conn.execute(
            """SELECT n.client_id,n.symbol,n.direction,n.opened_ms,n.entry_price,n.quantity,
                      c.ts AS early_ts,c.pnl_usdt AS early_pnl,x.result_json AS previous_json
               FROM news_testnet_orders n
               LEFT JOIN market_exit_shadow x ON x.trade_id=n.client_id
               LEFT JOIN trade_closes c ON c.trade_id=n.client_id AND c.is_primary=1
                    AND c.reason IN ('Algo成交','异动保护或外部平仓') AND c.pnl_usdt IS NOT NULL
               WHERE n.strategy='market_scan' AND n.entry_price>0 AND n.quantity>0
                 AND n.opened_ms BETWEEN ? AND ?
                 AND (x.trade_id IS NULL OR
                       (json_extract(x.result_json,'$.profit_protection') IS NULL AND x.checked_ms<?))
               ORDER BY n.opened_ms LIMIT 1""",
            (now_ms - 2 * 86_400_000, now_ms - (max(HORIZONS) + 2) * MINUTE, now_ms - 15 * MINUTE),
        ).fetchone()
    if row is None:
        return
    result = None
    opening = Decimal(str(row["entry_price"]))
    long = row["direction"] == "LONG"
    tick_stop = round_price(catalog, row["symbol"], opening * Decimal("0.98" if long else "1.02"),
                            ROUND_UP if long else ROUND_DOWN)
    if tick_stop:
        first = ((row["opened_ms"] + MINUTE - 1) // MINUTE) * MINUTE
        last = first + max(HORIZONS) * MINUTE
        try:
            with requests.Session() as session:
                session.trust_env = False
                proxy = config.get("proxy")
                marks = _candles(session, "markPriceKlines", row["symbol"], first, last, proxy)
                prices = _candles(session, "klines", row["symbol"], first, last, proxy)
            result = replay(row, marks, prices, float(tick_stop))
        except (requests.RequestException, KeyError, TypeError, ValueError):
            pass
    with closing(db.connect()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO market_exit_shadow VALUES (?,?,?)",
                     (row["client_id"], now_ms, json.dumps(result, allow_nan=False) if result is not None else row["previous_json"]))


async def watch(db, get_config):
    from jin10_collector import CATALOG, read_catalog
    from news_event_quotes import now_ms
    import logging
    import sqlite3

    with closing(db.connect()) as conn, conn:
        conn.execute(SCHEMA)
    while True:
        stamp = now_ms()
        try:
            await asyncio.to_thread(sample_one, db, get_config(), read_catalog(CATALOG, stamp / 1000), stamp)
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).warning("异动退出对照暂无法读写")
        await asyncio.sleep(60)
