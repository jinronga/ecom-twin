"""Noon 授权报表。保留每个站点、SKU、来源的每日观测，评分使用当前选品剧本。"""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import date
from decimal import Decimal

from .selection import PlaybookError, load_playbooks, match_playbook, score_candidate
from .store import utcnow

CURRENCIES = {"SA": "SAR", "AE": "AED"}
COLUMNS = (
    "采样日期 来源 站点 SKU 品名 类目 关键词 币种 本币售价 评分 评价数 类目排名 近期销量标签原文 预估销量 估算周期天数 "
    "采购价人民币 重量kg 本币兑美元 人民币兑美元 头程美元 出库费美元 其他成本美元 佣金率 需求分 竞争分 评分依据"
).split()
REQUIRED = ("采样日期", "来源", "站点", "SKU", "品名", "币种", "本币售价")
COSTS = ("采购价人民币", "重量kg", "本币兑美元", "人民币兑美元", "头程美元", "出库费美元", "其他成本美元", "佣金率")
INTEGERS = ("评价数", "类目排名", "预估销量", "估算周期天数")
POSITIVE = ("本币售价", "类目排名", "估算周期天数", "重量kg", "人民币兑美元", "本币兑美元")
MAXIMUM = {"评分": 5, "佣金率": 1, "需求分": 100, "竞争分": 100, "本币兑美元": 10, "人民币兑美元": 10}
MAX_ROWS = 5000
MAX_BYTES = 4 * 1024 * 1024


def _parse_row(fields: dict) -> dict:
    if None in fields or None in fields.values():
        raise ValueError("列数与表头不一致")
    row = {k: fields.get(k, "").strip() for k in COLUMNS}
    for key in REQUIRED:
        if not row[key]:
            raise ValueError(f"缺少{key}")
    for key, val in row.items():
        if len(val) > 300 or any(ord(c) < 32 for c in val):
            raise ValueError(f"{key}过长或含有控制字符")
    region = row["站点"] = row["站点"].upper()
    if region not in CURRENCIES:
        raise ValueError("站点应为 SA 或 AE")
    row["币种"] = row["币种"].upper()
    if CURRENCIES[region] != row["币种"]:
        raise ValueError(f"{region} 站点应使用 {CURRENCIES[region]}")
    try:
        day = date.fromisoformat(row["采样日期"])
    except ValueError:
        raise ValueError("采样日期应为 YYYY-MM-DD") from None
    if day.isoformat() != row["采样日期"] or day > date.today():
        raise ValueError("采样日期应为 YYYY-MM-DD，不能晚于今天")
    for key in (*COSTS, *INTEGERS, "本币售价", "评分", "需求分", "竞争分"):
        value = row[key]
        if not value:
            row[key] = None
            continue
        try:
            number = float(value)
        except ValueError:
            raise ValueError(f"{key}要填数字，比例请填小数") from None
        if not math.isfinite(number) or number < 0 or number > MAXIMUM.get(key, 1e10):
            raise ValueError(f"{key}不在有效范围内")
        if key in POSITIVE and number == 0:
            raise ValueError(f"{key}必须大于零")
        if key in INTEGERS and not number.is_integer():
            raise ValueError(f"{key}必须为整数")
        row[key] = int(number) if key in INTEGERS else number
    if (row["预估销量"] is None) != (row["估算周期天数"] is None):
        raise ValueError("预估销量与估算周期天数要同时填写或同时留空")
    if any(row[k] is not None for k in ("需求分", "竞争分")) and not row["评分依据"]:
        raise ValueError("填写需求分或竞争分时请提供评分依据")
    return row


def import_csv(store, text: str, *, preview: bool) -> dict:
    """预检和提交共用校验。已存在的同日观测不能被另一个文件静默覆盖。"""
    if not isinstance(text, str) or len(text.encode()) > MAX_BYTES or "\ufffd" in text:
        raise ValueError("请提供不超过 4 MB 的 UTF-8 CSV")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    rows = {}
    try:
        header = reader.fieldnames or []
        if len(header) != len(set(header)) or set(header) - set(COLUMNS) or set(REQUIRED) - set(header):
            raise ValueError("表头缺失、重复或含未知字段，请按模板填写")
        for fields in reader:
            if len(rows) >= MAX_ROWS:
                raise ValueError(f"每次最多 {MAX_ROWS} 行，请分批导入")
            item = _parse_row(fields)
            key = tuple(item[k] for k in ("站点", "SKU", "来源", "采样日期"))
            if key in rows:
                raise ValueError("同一文件里站点、SKU、来源和采样日期重复")
            rows[key] = (reader.line_num, json.dumps(item, ensure_ascii=False))
    except (ValueError, csv.Error) as exc:
        raise ValueError(f"第 {reader.line_num} 行：{exc}") from exc
    if not rows:
        raise ValueError("CSV 没有商品记录")
    stamp = utcnow().isoformat()
    new = []
    with store.conn.immediate() as conn:
        for key, (line, payload) in rows.items():
            old = conn.execute("SELECT payload FROM noon_observations WHERE region=? AND sku=? "
                               "AND source=? AND observed_on=?", key).fetchone()
            if old is None:
                new.append((*key, payload, stamp))
            elif old[0] != payload:
                raise ValueError(f"第 {line} 行与库中同日同来源的商品记录冲突，未覆盖原数据")
        stats = {"total": len(rows), "added": len(new), "unchanged": len(rows) - len(new),
                 "regions": sorted({k[0] for k in rows})}
        if not preview:
            conn.executemany("INSERT INTO noon_observations(region,sku,source,observed_on,payload,imported_at) "
                             "VALUES (?,?,?,?,?,?)", new)
    if not preview:
        store.audit("noon", stamp, "import", "console", stats)
    return stats


def _assess(row, book, floor):
    missing = [key for key in COSTS if row[key] is None]
    if not row["类目"]:
        missing.append("类目")
    if missing:
        return {"missing_fields": missing}
    candidate = dict(name=row["品名"], category=row["类目"], weight_kg=row["重量kg"],
                     price=float(Decimal(str(row["本币售价"])) * Decimal(str(row["本币兑美元"]))),
                     source_price=row["采购价人民币"], exchange_rate=row["人民币兑美元"],
                     shipping=row["头程美元"], other_cost=row["出库费美元"] + row["其他成本美元"],
                     commission_rate=row["佣金率"], demand=row["需求分"], competition=row["竞争分"],
                     evidence=row["评分依据"])
    result = score_candidate(candidate, book.rules, floor)
    if result.get("missing"):
        result["score"] = None
    return result


def _delta(row, last, key):
    if row is None or last is None or row[key] is None or last[key] is None:
        return None
    return round(row[key] - last[key], 4)


def query(store, memory, floor: float, params: dict) -> dict:
    """同一 SKU 的不同来源分别展示，变化量一律相对同一来源的上次观测。"""
    region = str(params.get("region", "SA")).upper()
    if region not in CURRENCIES:
        raise ValueError("站点应为 SA 或 AE")
    page = int(params.get("page", 1))
    if not 1 <= page <= 1000000:
        raise ValueError("页码无效")
    size = 30
    books, errors = load_playbooks(memory.all())
    try:
        book = match_playbook(books, region, "noon")
    except PlaybookError as exc:
        book = None
        errors.append(str(exc))
    sku, source = params.get("sku"), params.get("source")
    if sku and source:
        records = store.conn.execute(
            "SELECT payload FROM noon_observations WHERE region=? AND sku=? AND source=? "
            "ORDER BY observed_on DESC LIMIT ? OFFSET ?", (region, sku, source, size + 1, (page - 1) * size)
        ).fetchall()
        return {"history": [json.loads(r[0]) for r in records[:size]], "more": len(records) > size}
    keyword = str(params.get("keyword", "")).strip().casefold()
    items = []
    categories = set()
    records = store.conn.execute("""
        WITH latest AS (
            SELECT region,sku,source,max(observed_on) AS observed_on FROM noon_observations
            WHERE region=? GROUP BY region,sku,source
        )
        SELECT o.payload, (SELECT p.payload FROM noon_observations p WHERE p.region=o.region
          AND p.sku=o.sku AND p.source=o.source AND p.observed_on<o.observed_on
          ORDER BY p.observed_on DESC LIMIT 1) AS previous
        FROM latest JOIN noon_observations o USING(region,sku,source,observed_on)
        ORDER BY o.observed_on DESC, o.sku, o.source""", (region,)).fetchall()
    today = date.today()
    for rec in records:
        row = json.loads(rec["payload"])
        if row["类目"]:
            categories.add(row["类目"])
        if (sku and sku != row["SKU"]) or (source and source != row["来源"]):
            continue
        if params.get("category") and row["类目"] != params["category"]:
            continue
        if keyword and not any(keyword in row[k].casefold() for k in ("SKU", "品名", "关键词", "来源")):
            continue
        last = json.loads(rec["previous"]) if rec["previous"] else None
        assessment = _assess(row, book, floor) if book else {}
        stale = bool(book and (today - date.fromisoformat(row["采样日期"])).days > book.rules.research_max_age_days)
        items.append({"data": row, "assessment": assessment, "stale": stale,
                      "previous_date": last["采样日期"] if last else None, "price_change": _delta(row, last, "本币售价"),
                      "rank_gain": _delta(last, row, "类目排名") if last and last["类目"] == row["类目"] else None,
                      "review_change": _delta(row, last, "评价数")})
    sorts = {"score": lambda x: x["assessment"].get("score"), "rank": lambda x: x["data"]["类目排名"],
             "gain": lambda x: x["rank_gain"], "reviews": lambda x: x["review_change"],
             "margin": lambda x: x["assessment"].get("margin", {}).get("margin_rate")}
    sort = params.get("sort", "date")
    if sort in sorts:
        sign = 1 if sort == "rank" else -1

        def order(item):
            value = sorts[sort](item)
            return (value is None, sign * (value or 0))

        items.sort(key=order)
    elif sort != "date":
        raise ValueError("排序方式无效")
    return {"items": items[(page - 1) * size:page * size], "total": len(items), "more": page * size < len(items),
            "categories": sorted(categories), "columns": COLUMNS, "book": book.name if book else "", "errors": errors,
            "skus": len({i["data"]["SKU"] for i in items}),
            "rising": sum((i["rank_gain"] or 0) > 0 for i in items),
            "passed": sum(bool(i["assessment"].get("passed")) and not i["stale"] for i in items)}


def submit_lead(store, params):
    key = tuple(params.get(k) for k in ("region", "sku", "source"))
    rec = store.conn.execute("SELECT payload FROM noon_observations WHERE region=? AND sku=? AND source=? "
                             "ORDER BY observed_on DESC LIMIT 1", key).fetchone()
    if not rec:
        raise ValueError("找不到该商品")
    row = json.loads(rec[0])
    if row["采样日期"] != params.get("date"):
        raise ValueError("已有更新的记录，请刷新再试")
    rule, title = f'Noon 商品库 · {row["来源"]}', f'{row["SKU"]} · {row["品名"]}'
    old = store.conn.execute("SELECT id,snapshot_id FROM leads WHERE rule=? AND region=? AND title=? "
                             "AND status IN ('新','在看')", (rule, key[0], title)).fetchone()
    if old:
        return {"lead": old[0], "snapshot": old[1], "existing": True}
    data = {"noon_market": {"status": "ok", "items": [row], "observed_on": row["采样日期"]}}
    sid = store.add_research_snapshot(key[0], "noon", rule, "1", "", data, [], [])
    lid = store.add_lead({"rule": rule, "region": key[0], "platform": "noon", "title": title, "snapshot_id": sid,
                          "direction": row["类目"], "evidence": f'{sid} · {row["来源"]} · {row["采样日期"]} · '
                          f'{row["本币售价"]} {row["币种"]}', "suggestion": "用 noon_market 复核采样日期、货源和费用后再选品"})
    store.audit("lead", lid, "submitted", "console", {"snapshot": sid})
    return {"lead": lid, "snapshot": sid, "existing": False}
