"""Compare anomaly entry filters against recorded testnet trades and paired quote samples."""

import argparse
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


TRADES = """
SELECT c.ts, c.pnl_usdt, c.reason, s.setup, t.direction, s.metrics_json
FROM trade_closes c
JOIN trades t USING (trade_id)
LEFT JOIN news_testnet_orders o ON o.client_id = t.trade_id AND o.strategy = 'market_scan'
LEFT JOIN market_scan_signals s ON s.event_key = o.event_key
WHERE t.regime = 'market_scan' AND c.is_primary = 1
ORDER BY c.ts, c.id
"""


def total(rows):
    return sum(row["pnl_usdt"] for row in rows)


def summarize(rows):
    wins = sum(row["pnl_usdt"] > 0 for row in rows)
    losses = sum(row["pnl_usdt"] < 0 for row in rows)
    return f"{len(rows)} 笔 | 盈 {wins} / 亏 {losses} | {total(rows):+.4f} USDT"


def compare_filters(rows):
    days = defaultdict(list)
    setups = defaultdict(list)
    reasons = defaultdict(list)
    for row in rows:
        days[row["ts"][:10]].append(row)
        setups[row["setup"] or "unknown", row["direction"]].append(row)
        reasons[row["reason"]].append(row)

    print("账本已实现盈亏，未扣手续费和资金费")
    print("全部", summarize(rows))
    for groups in (setups, reasons, days):
        for key, group in sorted(groups.items()):
            print(key, summarize(group))

    candidates = (
        ("3 分钟成交额至少为基准的 2 倍",
         lambda m: m["volume_ratio"] < 2),
        ("末根振幅不超过 3 分钟净涨跌幅",
         lambda m: m["last_bar_range_pct"] > abs(m["move_pct"])),
    )
    for name, reject in candidates:
        print(f"\n{name}（静态过滤已成交样本）")
        for day, group in [*sorted(days.items()), ("全部", rows)]:
            blocked = []
            unknown = 0
            for row in group:
                try:
                    if reject(json.loads(row["metrics_json"])):
                        blocked.append(row)
                except (KeyError, TypeError, ValueError):
                    unknown += 1
            print(f"{day} | 拦截 {summarize(blocked)} | 假设剔除后 {total(group) - total(blocked):+.4f} USDT"
                  f" | 特征缺失 {unknown} 笔")


def compare_fast_entries(db):
    samples = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM market_fast_shadow")]
    print(f"\n秒级入场影子共 {len(samples)} 条（当前仅覆盖做多突破）")
    for method in ("confirm", "retest"):
        decided = sum(row[method]["status"] == "no_entry" for row in samples)
        print(f"{method} 明确未入场 {decided} 条")
        for minutes in ("5", "15"):
            pairs = [(row["immediate"][minutes], row[method][minutes])
                     for row in samples if minutes in row["immediate"] and minutes in row[method]]
            if pairs:
                immediate, alternative = map(sum, zip(*pairs))
                print(f"{minutes} 分钟 | 配对 {len(pairs)} | 即时 {immediate:+.4f} | "
                      f"备选 {alternative:+.4f} | 差额 {alternative - immediate:+.4f} USDT（估算扣费滑点）")
            else:
                print(f"{minutes} 分钟 | 无可比样本")


def compare_exit_cohort(db, since):
    start = int(since.timestamp() * 1000)
    rows = db.execute(
        """SELECT x.result_json FROM news_testnet_orders o
           JOIN market_scan_signals s USING (event_key)
           LEFT JOIN market_exit_shadow x ON x.trade_id=o.client_id
           WHERE o.strategy='market_scan' AND o.opened_ms>0 AND s.detected_ms>=?
             AND json_extract(s.metrics_json,'$.volume_ratio')>=2""",
        (start,),
    ).fetchall()
    results = [json.loads(row[0]) for row in rows if row[0]]
    paired = [r for r in results if all(k in r for k in ("30", "60", "120"))]
    print(f"\n{since.isoformat(timespec='seconds')} 起｜量比 ≥2 成交 {len(rows)} 笔｜退出对照齐全 {len(paired)} 笔")
    if paired:
        for minutes in ("30", "60", "120"):
            pnl = sum(r[minutes]["net_usdt"] for r in paired)
            print(f"{minutes} 分钟 | {pnl:+.4f} USDT（估算扣费滑点）")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(__file__).with_name("trade_data.db"))
    parser.add_argument("--exit-since", type=datetime.fromisoformat,
                        help="按信号时间统计量比至少 2 倍的退出回放，未指定时区时使用北京时间")
    args = parser.parse_args()
    since = args.exit_since
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        compare_filters(db.execute(TRADES).fetchall())
        compare_fast_entries(db)
        if since is not None:
            compare_exit_cohort(db, since)


if __name__ == "__main__":
    main()
