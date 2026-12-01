"""Read the existing local risk state for the trading dashboard."""
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

RISK_REASONS = {
    "model_error": "模型调用失败", "interrupted": "分析中断",
    "needs_confirmation": "来源待确认", "late_news": "新闻到达过晚",
    "catalog_unavailable": "测试网合约目录不可用", "no_testnet_contract": "测试网无该合约",
    "testnet_disabled": "测试网开仓未启用", "stale_decision": "信号已过期",
    "no_quote": "拿不到有效盘口", "wide_spread": "盘口价差过宽",
    "thin_book": "盘口深度不足", "testnet_price_deviation": "测试网价格偏离",
    "testnet_capacity": "仓位或执行容量不足", "testnet_position_conflict": "同合约已有仓位",
    "testnet_quantity": "订单精度或名义金额不符", "testnet_setup_failed": "逐仓或杠杆设置失败",
    "testnet_rejected": "测试网订单被拒或未成交", "testnet_expired": "订单队列已过期",
    "analysis_budget": "达到分析频率上限", "market_not_regular": "标的非正常交易时段",
    "low_entry_volume": "成交额未达开仓门槛",
    "schedule_unavailable": "交易时段未确认", "corporate_action_blackout": "公司行为窗口",
}
LOG_EVENTS = (
    (re.compile(r"REST -1003/418"), "交易所请求被限流"),
    (re.compile(r"平仓未成交|平仓.*未成交"), "平仓未确认，监控继续对账"),
    (re.compile(r"保护单巡检失败|爆仓保护检查失败"), "交易所保护检查失败"),
    (re.compile(r"RSI 影子模型失败"), "RSI 影子模型调用失败"),
    (re.compile(r"RSI 入场跳过：无法核对账户共享仓位"), "RSI 无法核对账户仓位"),
    (re.compile(r"Market scan reconnect"), "异动行情断流，启动重连"),
)
TAIL_BYTES = 131072
SOURCE_RECENT_OK_MS = 15 * 60_000
SOURCE_TRANSIENT_ERRORS = {"ReadTimeout", "ConnectTimeout", "ConnectionError", "Timeout", "ProxyError"}


def read_rest_status(path, now):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.15)) as db:
            row = db.execute("SELECT deadline, probe_until FROM cooldown WHERE id=1").fetchone()
            if row:
                deadline, probe = row
                if deadline > now:
                    return {"status": "limited", "until_ms": int(deadline * 1000)}
                return {"status": "recovering", "until_ms": int(probe * 1000) if probe > now else None}
            row = db.execute("SELECT resume_at FROM usage WHERE id=1").fetchone()
            if row and row[0] > now:
                return {"status": "recovering", "until_ms": int(row[0] * 1000)}
    except (OSError, sqlite3.Error):
        return {"status": "unknown"}
    return {"status": "clear"}


def read_pipeline_status(db, now_ms):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    sources = []
    if "news_source_health" in tables:
        sources = [dict(row) for row in db.execute(
            """SELECT source,last_ok_ms,checked_ms,last_error AS error
               FROM news_source_health
               WHERE last_status='error' ORDER BY checked_ms DESC"""
        )]
        for source in sources:
            error = source["error"]
            if error == "quota_exhausted":
                source["status"] = "quota_exhausted"
            elif error in SOURCE_TRANSIENT_ERRORS and source["last_ok_ms"] is not None and (
                now_ms - source["last_ok_ms"] <= SOURCE_RECENT_OK_MS
            ):
                source["status"] = "retrying"
            else:
                source["status"] = "error"
    active_orders = None
    if "news_testnet_orders" in tables:
        active_orders = db.execute(
            "SELECT COUNT(*) FROM news_testnet_orders WHERE status IN ('queued','submitting','closing')"
        ).fetchone()[0]
    events = []
    for table, stamp, channel in (
        ("news_entry_decisions", "started_ms", "新闻"), ("market_scan_signals", "detected_ms", "异动"),
    ):
        if table not in tables:
            continue
        placeholders = ",".join("?" for _ in RISK_REASONS)
        rows = db.execute(
            f"""SELECT symbol,status,{stamp} FROM {table}
                WHERE {stamp}>=? AND status IN ({placeholders})
                ORDER BY {stamp} DESC LIMIT 8""", (now_ms - 86_400_000, *RISK_REASONS),
        )
        for symbol, status, at in rows:
            events.append({"at_ms": at, "channel": channel, "label": RISK_REASONS[status], "symbol": symbol})
    return sources, active_orders, events


def recent_log_events(log_root, now):
    events = {}
    for relative, channel in (("trading/monitor.log", "交易监控"), ("news/news_entry_shadow.log", "异动")):
        try:
            with (log_root / relative).open("rb") as stream:
                start = max(0, stream.seek(0, 2) - TAIL_BYTES)
                stream.seek(start)
                if start:
                    stream.readline()
                lines = stream.read(TAIL_BYTES).decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if not any(term in line for term in ("[WARNING]", "[ERROR]")):
                continue
            try:
                at = datetime.fromisoformat(line[:19]).replace(tzinfo=now.tzinfo)
            except ValueError:
                continue
            if not now - timedelta(hours=6) <= at <= now + timedelta(seconds=5):
                continue
            for pattern, title in LOG_EVENTS:
                if (channel, title) not in events and pattern.search(line):
                    events[channel, title] = {"at_ms": int(at.timestamp() * 1000), "channel": channel, "label": title}
    return list(events.values())


def pause_until(state, now):
    try:
        until = datetime.fromisoformat(state.get("paused_until") or "")
    except (TypeError, ValueError):
        return None
    until = until.replace(tzinfo=now.tzinfo) if until.tzinfo is None else until
    return int(until.timestamp() * 1000) if until > now else None
