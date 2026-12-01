"""Public testnet mark prices for positions outside the dashboard's RSI quote feed."""

import asyncio
import json
import logging
import math
import re
import time
from pathlib import Path
from threading import Lock, Thread

import aiohttp

log = logging.getLogger(__name__)
STREAM = "wss://stream.binancefuture.com/stream?streams="
MAX_AGE_MS = 15_000
REFRESH_SECONDS = 2


class HoldingMarks:
    def __init__(self, directory: Path, symbols, proxy):
        self.positions_path = directory / "crypto_positions.json"
        self.fixed_symbols = set(symbols)
        self.proxy = proxy
        self._lock = Lock()
        self._quotes = {}

    def start(self):
        Thread(target=lambda: asyncio.run(self._run()), name="dashboard-holding-marks", daemon=True).start()

    def _held_pairs(self):
        try:
            rows = json.loads(self.positions_path.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(rows, list):
            return None
        return {
            base + "USDT" for pos in rows
            if isinstance(pos, dict) and isinstance(base := pos.get("symbol"), str)
            and re.fullmatch(r"[A-Z0-9]{2,24}", base)
            and (base not in self.fixed_symbols or pos.get("regime") in {"market_scan", "news_trend"})
        }

    def _update(self, event, pairs, now_ms):
        if not isinstance(event, dict) or event.get("e") != "markPriceUpdate" or event.get("s") not in pairs:
            return False
        try:
            price = float(event["p"])
            timestamp = int(event["E"])
        except (TypeError, ValueError, KeyError, OverflowError):
            return False
        if not math.isfinite(price) or price <= 0 or not -2_000 <= now_ms - timestamp <= MAX_AGE_MS:
            return False
        symbol = event["s"].removesuffix("USDT")
        with self._lock:
            prior = self._quotes.get(symbol)
            if prior is None or timestamp > prior[1]:
                self._quotes[symbol] = (price, timestamp)
        return True

    def snapshot(self, now_ms):
        with self._lock:
            return {symbol: price for symbol, (price, stamp) in self._quotes.items()
                    if -2_000 <= now_ms - stamp <= MAX_AGE_MS}

    async def _read(self, session, pairs, proxy):
        path = "/".join(f"{pair.lower()}@markPrice@1s" for pair in sorted(pairs))
        async with asyncio.timeout(6):
            ws = await session.ws_connect(STREAM + path, proxy=proxy, heartbeat=20)
        async with ws:
            next_check = 0
            last_valid = time.monotonic()
            while True:
                now = time.monotonic()
                if now >= next_check:
                    held = self._held_pairs()
                    if held is not None and held != pairs:
                        return
                    next_check = now + REFRESH_SECONDS
                try:
                    message = await ws.receive(timeout=REFRESH_SECONDS)
                except TimeoutError:
                    message = None
                if message is not None:
                    if message.type != aiohttp.WSMsgType.TEXT:
                        raise OSError("testnet mark price stream closed")
                    value = message.json()
                    if isinstance(value, dict) and self._update(value.get("data"), pairs, time.time_ns() // 1_000_000):
                        last_valid = time.monotonic()
                if time.monotonic() - last_valid > MAX_AGE_MS / 1000:
                    raise TimeoutError("no fresh testnet mark price")

    async def _run(self):
        async with aiohttp.ClientSession(trust_env=False) as session:
            while True:
                pairs = self._held_pairs()
                if not pairs:
                    await asyncio.sleep(REFRESH_SECONDS)
                    continue
                with self._lock:
                    self._quotes = {base: quote for base, quote in self._quotes.items() if base + "USDT" in pairs}
                for proxy in (None, self.proxy) if self.proxy else (None,):
                    try:
                        await self._read(session, pairs, proxy)
                        break
                    except (aiohttp.ClientError, OSError, ValueError) as exc:
                        log.info("看板标记价流重连（%s）", type(exc).__name__)
                else:
                    await asyncio.sleep(REFRESH_SECONDS)
