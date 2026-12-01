"""Compare two responses to an AI wait using public testnet quotes."""
import asyncio
import json
from contextlib import closing

import aiohttp

from news_entry_shadow import entry_terms
from news_event_quotes import now_ms, read_until, testnet_book_stream

BAR_MS = 300_000
WINDOW = 2 * BAR_MS
QUOTE_WINDOW = 7_000
QUOTE_SLOTS = 4
SHADOW_KLINE_SLOTS = 4
MAX_EXTENSION = .03
MAX_TESTNET_DEVIATION = .005
HORIZONS = (5, 15)
SAMPLE_MS = 5_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS market_wait_shadow (
    event_key TEXT NOT NULL,
    method TEXT NOT NULL,
    symbol TEXT NOT NULL,
    signal_ms INTEGER NOT NULL,
    deadline_ms INTEGER NOT NULL,
    direction TEXT NOT NULL,
    level REAL NOT NULL,
    base_volume REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'watching',
    checked_ms INTEGER,
    trigger TEXT,
    result_json TEXT,
    PRIMARY KEY(event_key,method)
);
CREATE TABLE IF NOT EXISTS market_fast_shadow (
    event_key TEXT PRIMARY KEY, signal_ms INTEGER NOT NULL, result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_market_wait_pending
    ON market_wait_shadow(symbol, status, deadline_ms);
"""
METHODS = ("retest_only", "breakout_or_retest")


def arm(conn, key, symbol, stamp, signal):
    levels = signal["wait_shadow"]
    direction = signal["direction"]
    level = levels["high" if direction == "long" else "low"]
    conn.executemany(
        """INSERT OR IGNORE INTO market_wait_shadow
           (event_key,method,symbol,signal_ms,deadline_ms,direction,level,base_volume)
           VALUES (?,?,?,?,?,?,?,?)""",
        [(key, method, symbol, stamp, stamp + WINDOW, direction, level, levels["base_volume"])
         for method in METHODS],
    )


def pending_symbols(db, now):
    with closing(db.connect(readonly=True)) as conn:
        return [row[0] for row in conn.execute(
            """SELECT symbol FROM market_wait_shadow
               WHERE status='watching' AND deadline_ms>=?
               GROUP BY symbol ORDER BY MIN(deadline_ms), symbol""",
            (now,),
        )]


def confirmation(direction, level, base_volume, bar):
    sign = 1 if direction == "long" else -1
    close = bar["close"]
    if sign * (close - level) <= 0:
        return None
    far = bar["high"] if sign == 1 else bar["low"]
    near = bar["low"] if sign == 1 else bar["high"]
    if sign * (bar["open"] - level) >= 0 and sign * (near - level) <= 0:
        return "retest"
    span = abs(far - near)
    if (span > 0 and sign * (close - bar["open"]) >= .5 * span
            and abs(far - close) <= .25 * span and bar["quote"] >= 1.5 * base_volume):
        return "breakout"
    return None


def claims(db, symbol, stamp, bar):
    batches = {}
    with closing(db.connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute(
            """SELECT event_key,method,direction,level,base_volume
               FROM market_wait_shadow WHERE symbol=? AND status='watching'
                 AND signal_ms<? AND deadline_ms>=? AND (checked_ms IS NULL OR checked_ms<?)""",
            (symbol, stamp, stamp, stamp),
        ).fetchall():
            key, method, direction, level, volume = row
            trigger = confirmation(direction, level, volume, bar)
            qualifies = trigger == "retest" or (trigger == "breakout" and method == "breakout_or_retest")
            conn.execute(
                """UPDATE market_wait_shadow SET checked_ms=?, trigger=?, status=?
                   WHERE event_key=? AND method=?""",
                (stamp, trigger if qualifies else None, "checking_book" if qualifies else "watching", key, method),
            )
            if qualifies:
                batch = batches.setdefault(key, (direction, level, []))
                batch[2].append(method)
    return [(key, *batch) for key, batch in batches.items()]


def update(db, key, methods, status, result=None):
    details = json.dumps(result, allow_nan=False) if result is not None else None
    with closing(db.connect()) as conn, conn:
        conn.executemany(
            """UPDATE market_wait_shadow SET status=?,result_json=COALESCE(?,result_json)
               WHERE event_key=? AND method=?""",
            [(status, details, key, method) for method in methods],
        )


def expire(db, now):
    with closing(db.connect()) as conn, conn:
        conn.execute(
            """UPDATE market_wait_shadow
               SET status=CASE WHEN checked_ms=deadline_ms THEN 'expired' ELSE 'missing_live_bar' END
               WHERE status='watching' AND deadline_ms<?""",
            (now - 45_000,),
        )
        conn.execute(
            """UPDATE market_wait_shadow SET status='incomplete'
               WHERE status IN ('checking_book','monitoring') AND checked_ms<?""",
            (now - 16 * 60_000,),
        )


def exit_net(entry, quote):
    long = entry["action"] == "long"
    side = "bid" if long else "ask"
    qty = entry["quantity"]
    if quote[side + "_qty"] < qty:
        return None
    slip = entry["slippage_bps_per_side"] / 10_000
    fee = entry["fee_bps_per_side"] / 10_000
    fill = quote[side] * (1 - slip if long else 1 + slip)
    gross = qty * (fill - entry["price"]) * (1 if long else -1)
    return round(gross - qty * (fill + entry["price"]) * fee, 6)


FAST_CONFIRM_MS = 15_000
FAST_RETEST_MS = 30_000
FAST_SAMPLE_MS = 1_000
FAST_NAMES = ("immediate", "confirm", "retest")


def fast_entries(signal, initial, quotes, deadline):
    anchor = initial["quote"]["received_ms"]
    levels = signal["wait_shadow"]
    support = initial["reference"] * levels["breakout_level"] / signal["close"]
    first_bid = initial["quote"]["bid"]
    retest_line = support * 1.001
    above = 0
    touched = False
    entries = {"immediate": initial}
    for quote in quotes:
        stamp = quote["received_ms"]
        if stamp > deadline:
            break
        entry, blocked = entry_terms("long", quote)
        if stamp <= anchor + FAST_CONFIRM_MS:
            above = above + 1 if quote["bid"] >= max(support, first_bid * 1.0005) else 0
            if above >= 2 and stamp >= anchor + 3_000 and not blocked:
                if abs(entry["reference"] / signal["close"] - 1) <= MAX_TESTNET_DEVIATION:
                    entries.setdefault("confirm", entry)
        if touched and quote["bid"] > retest_line and not blocked:
            if abs(entry["reference"] / signal["close"] - 1) <= MAX_TESTNET_DEVIATION:
                entries.setdefault("retest", entry)
        touched |= (quote["bid"] + quote["ask"]) / 2 <= retest_line
    return entries


async def observe_fast(db, session, proxy, symbol, stamp, signal, key, initial):
    anchor = initial["quote"]["received_ms"]
    entry_deadline = min(anchor + FAST_RETEST_MS, stamp + 45_000)
    quote_deadline = min(entry_deadline, now_ms() + QUOTE_WINDOW)
    quotes = []
    entries = {"immediate": initial}
    results = {name: {} for name in FAST_NAMES}
    entries_checked = False
    try:
        async with asyncio.timeout_at(asyncio.get_running_loop().time() + max(0, (quote_deadline - now_ms()) / 1000)) as opening:
            async with testnet_book_stream(session, symbol, proxy, quote_deadline) as ws:
                opening.reschedule(None)
                last = anchor
                end = anchor + HORIZONS[-1] * 60_000 + 2 * SAMPLE_MS
                while now_ms() < end:
                    step = FAST_SAMPLE_MS if last < entry_deadline else SAMPLE_MS
                    book = await read_until(ws, symbol, end, last + step)
                    if book is None:
                        break
                    last = book["received_ms"]
                    if last <= entry_deadline:
                        quotes.append(book)
                        continue
                    if not entries_checked:
                        entries = fast_entries(signal, initial, quotes, entry_deadline)
                        entries_checked = True
                    for minutes in HORIZONS:
                        target = anchor + minutes * 60_000
                        if target <= last <= target + 2 * SAMPLE_MS:
                            for name, entry in entries.items():
                                net = exit_net(entry, book)
                                if net is not None:
                                    results[name].setdefault(str(minutes), net)
    except (aiohttp.ClientError, OSError, TimeoutError):
        pass
    finally:
        if not entries_checked:
            entries = fast_entries(signal, initial, quotes, entry_deadline)
        for name in FAST_NAMES:
            window_end = min(entry_deadline, anchor + FAST_CONFIRM_MS) if name == "confirm" else entry_deadline
            covered = any(window_end - 3_000 <= quote["received_ms"] <= window_end for quote in quotes)
            results[name]["status"] = (
                "done" if "15" in results[name] else "no_entry" if name not in entries and covered else "incomplete"
            )
            if name in entries:
                results[name]["entry_delay_ms"] = entries[name]["quote"]["received_ms"] - anchor
        with closing(db.connect()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO market_fast_shadow VALUES (?,?,?)",
                         (key, stamp, json.dumps(results, allow_nan=False)))


async def observe(db, session, proxy, symbol, stamp, close, key, direction, level, methods):
    status, result = "no_quote", None
    sign = 1 if direction == "long" else -1
    quote_deadline = min(stamp + 45_000, now_ms() + QUOTE_WINDOW)
    connected = False
    try:
        async with asyncio.timeout(max(0, (quote_deadline - now_ms()) / 1000)) as opening:
            async with testnet_book_stream(session, symbol, proxy, quote_deadline) as ws:
                connected = True
                opening.reschedule(None)
                book = await read_until(ws, symbol, quote_deadline, stamp)
                if book is None:
                    return
                result = {"quote": book, "confirmation_close": close}
                entry, blocked = entry_terms(direction, book)
                if blocked:
                    status = blocked
                    return
                if abs(entry["reference"] / close - 1) > MAX_TESTNET_DEVIATION:
                    status = "testnet_price_deviation"
                    return
                if sign * (entry["price"] / level - 1) > MAX_EXTENSION:
                    status = "extension_limit"
                    return
                entered = book["received_ms"]
                result = {"entry": entry, "horizons": {}, "worst_sampled_net_usdt": None,
                          "samples": 0, "funding_included": False}
                status = "incomplete"
                await asyncio.to_thread(update, db, key, methods, "monitoring", result)
                last = entered
                end = entered + HORIZONS[-1] * 60_000 + 2 * SAMPLE_MS
                while now_ms() < end:
                    book = await read_until(ws, symbol, end, last + SAMPLE_MS)
                    if book is None:
                        break
                    last = book["received_ms"]
                    age = last - entered
                    net = exit_net(entry, book)
                    if net is None:
                        continue
                    result["samples"] += 1
                    worst = result["worst_sampled_net_usdt"]
                    result["worst_sampled_net_usdt"] = net if worst is None else min(net, worst)
                    for minutes in HORIZONS:
                        target = minutes * 60_000
                        if target <= age <= target + 2 * SAMPLE_MS:
                            result["horizons"].setdefault(str(minutes), net)
                if len(result["horizons"]) == len(HORIZONS):
                    status = "done"
    except TimeoutError:
        if not connected:
            status = "quote_connect_timeout"
    except (OSError, aiohttp.ClientError):
        if not connected:
            status = "quote_connection_error"
    finally:
        await asyncio.to_thread(update, db, key, methods, status, result)
