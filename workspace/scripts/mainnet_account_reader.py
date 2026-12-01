"""Cache signed, read-only Binance USD-M mainnet account snapshots."""
import argparse
import fcntl
import hashlib
import hmac
import json
import logging
import math
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode

import requests

from rest_backoff import fapi_public_get, response_limited

ROOT = Path(__file__).resolve().parent
DEST = ROOT.parents[1] / "logs" / "mainnet-shadow" / "account.json"
HOST = "https://fapi.binance.com"
PATHS = {
    "account": ("/fapi/v2/account", 60),
    "orders": ("/fapi/v1/openOrders", 120),
    "algo_orders": ("/fapi/v1/openAlgoOrders", 120),
}
log = logging.getLogger(__name__)


def number(value):
    if value is None or isinstance(value, bool):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def read_account(body):
    fields = {"wallet_balance": "totalWalletBalance", "available_balance": "availableBalance",
              "unrealized_pnl": "totalUnrealizedProfit"}
    totals = {name: number(body[remote]) for name, remote in fields.items()}
    if any(value is None for value in totals.values()) or not isinstance(body["positions"], list):
        raise ValueError("invalid account")
    positions = []
    for item in body["positions"]:
        qty = number(item["positionAmt"])
        if qty is None:
            raise ValueError("invalid quantity")
        if qty:
            positions.append({
                "symbol": item["symbol"],
                "side": "LONG" if qty > 0 else "SHORT",
                "quantity": abs(qty),
                "entry_price": number(item.get("entryPrice")),
                "unrealized_pnl": number(item.get("unrealizedProfit")),
            })
    return {**totals, "positions": positions}


def read_orders(body, conditional):
    if not isinstance(body, list):
        raise ValueError("invalid orders")
    return [{
        "symbol": order["symbol"], "side": order["side"],
        "position_side": order.get("positionSide"),
        "type": order["orderType" if conditional else "type"],
        "status": order["algoStatus" if conditional else "status"],
        "quantity": number(order.get("quantity" if conditional else "origQty")),
        "price": number(order.get("price")),
        "trigger_price": number(order.get("triggerPrice" if conditional else "stopPrice")),
    } for order in body]


def read_snapshot(path):
    try:
        result = json.loads(path.read_text())
        if isinstance(result, dict) and result.get("environment") == "mainnet_usdm":
            return {key: result[key] for key in PATHS if isinstance(result.get(key), dict)}
    except (OSError, ValueError):
        pass
    return {}


def save_snapshot(path, cache):
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".account-", dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            json.dump({"environment": "mainnet_usdm", **cache}, stream, ensure_ascii=False, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def public_config_and_key():
    config = json.loads((ROOT / "config.json").read_text())
    secrets_path = ROOT / "secrets.json"
    if secrets_path.is_file():
        config.update(json.loads(secrets_path.read_text()))
    return config["binance_mainnet_api_key"], config["binance_mainnet_api_secret"], config.get("proxy")


def signed_get(session, group, key, secret, proxy):
    endpoint, _ = PATHS[group]
    if not key or not secret:
        return None, "credential_missing"
    query = urlencode({"timestamp": time.time_ns() // 1_000_000, "recvWindow": 5000})
    signature = hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()
    try:
        response = fapi_public_get(
            session, HOST + endpoint + "?" + query + "&signature=" + signature, endpoint,
            background=True, headers={"X-MBX-APIKEY": key}, verify=True, allow_redirects=False,
            proxies={"https": proxy} if proxy else None, timeout=(4, 8),
        )
        if response_limited(response):
            return None, "rate_limited"
        if response.status_code != 200:
            return None, "http_" + str(response.status_code)
        data = response.json()
        result = read_account(data) if group == "account" else read_orders(data, group == "algo_orders")
        return result, None
    except requests.RequestException:
        return None, "connection_failed"
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None, "invalid_response"


def record(cache, group, data, error, now_ms):
    previous = cache.get(group, {})
    cache[group] = {"checked_ms": now_ms, "updated_ms": previous.get("updated_ms"),
                    "data": previous.get("data"), "error": error}
    if error is None:
        cache[group].update(updated_ms=now_ms, data=data)


def poll(path):
    cache = read_snapshot(path)
    due = dict.fromkeys(PATHS, 0.0)
    with requests.Session() as session:
        session.trust_env = False
        while True:
            for group, (_, interval) in PATHS.items():
                if time.monotonic() < due[group]:
                    continue
                try:
                    key, secret, proxy = public_config_and_key()
                    data, error = signed_get(session, group, key, secret, proxy)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    data, error = None, "credential_unavailable"
                record(cache, group, data, error, time.time_ns() // 1_000_000)
                save_snapshot(path, cache)
                due[group] = time.monotonic() + (max(120, interval) if error else interval)
                if error:
                    log.warning("%s · %s", group, error)
                    if group == "account" or error == "rate_limited":
                        # 账户认证失败或进了共享 REST 退避，暂缓其他账户查询。
                        for key in due:
                            due[key] = max(due[key], due[group])
                        break
            time.sleep(max(1, min(due.values()) - time.monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", required=True)
    parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    DEST.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with DEST.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "主网账户只读进程已运行\n")
        poll(DEST)


if __name__ == "__main__":
    main()
