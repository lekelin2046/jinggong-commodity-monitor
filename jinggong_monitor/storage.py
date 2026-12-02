#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite 存储层（阶段 1：精工板块切库）

地位
----
`data/market.db` 是**读侧权威**：`docs/data.json`、报表、查询一律从库里出。
Excel 仍然被写入，但降级为「业务交付副本」，不再是导出链的必经中转。

写侧契约
--------
- 主抓取 `daily_update_all.write_excel()`：先写库，再写 Excel（Excel 失败不影响库）
- 其余补数脚本（backfill_lme_official / refetch_* / sync_from_web / manual_fill_*）：
  只写 Excel，由 `sync_jinggong_from_excel()` 在导出前整表对齐进库
- 这样 7 条写入路径无需逐个改，且任何一条写坏 Excel，库里仍有完整数据

失败策略
--------
所有函数抛异常由调用方决定；主流程必须 try/except，库故障不得阻断当日报表产出。
"""
from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_DIR / "data" / "market.db"

SHEET_NAME = "日均价（2026年市场）"
DATA_YEAR = 2026

# 与 export_excel_to_json.py / daily_update_all.py 保持同一份列映射
COLUMN_MAP = {
    2: "ADC12", 3: "A380", 4: "AlSi9Cu3", 5: "A356", 6: "A00_AL",
    7: "CU", 8: "SI_441", 9: "SI_3303", 10: "MG", 11: "MN", 12: "SI_331",
    13: "Wenxi_MG", 14: "AM60B", 15: "AZ91D", 16: "W", 17: "WTI",
    18: "IRON_ORE", 19: "COKE", 20: "SS_304", 21: "SS_409", 22: "SS_439",
    23: "SS_441", 24: "NICKEL_IRON", 25: "HIGH_CARBON_FECR",
    26: "ADC12_JAPAN_CIF", 27: "LME_AL",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS dim_variety (
    board        TEXT NOT NULL,
    variety      TEXT NOT NULL,
    display_name TEXT,
    unit         TEXT,
    source       TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (board, variety)
);
CREATE TABLE IF NOT EXISTS fact_price (
    board      TEXT NOT NULL,
    variety    TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    price      REAL,
    unit       TEXT,
    source     TEXT,
    PRIMARY KEY (board, variety, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_fact_price_date ON fact_price (board, trade_date);
CREATE TABLE IF NOT EXISTS fact_ingest_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    board      TEXT,
    variety    TEXT,
    trade_date TEXT,
    source     TEXT,
    status     TEXT,
    note       TEXT,
    created_at TEXT
);
"""


# ---------------------------------------------------------------- 连接与建表

def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def ensure_schema(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or connect()
    conn.executescript(SCHEMA)
    conn.commit()
    if own:
        conn.close()


def _log(conn, board, source, status, note):
    conn.execute(
        "INSERT INTO fact_ingest_log(board,variety,trade_date,source,status,note,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (board, None, None, source, status, note,
         datetime.datetime.now().isoformat(timespec="seconds")))


# ---------------------------------------------------------------- 写入

def upsert_day(board: str, trade_date: str, items: dict, source: str | None = None,
               unit: str | None = None) -> int:
    """写入某板块某一天的价格。items: {variety: price}，None / <=0 的值跳过。"""
    rows = [(board, code, trade_date, float(price), unit, source)
            for code, price in items.items()
            if price is not None and float(price) > 0]
    if not rows:
        return 0
    conn = connect()
    try:
        ensure_schema(conn)
        conn.executemany(
            "INSERT INTO fact_price(board,variety,trade_date,price,unit,source)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(board,variety,trade_date) DO UPDATE SET"
            "   price=excluded.price,"
            "   unit=COALESCE(excluded.unit, fact_price.unit),"
            "   source=COALESCE(excluded.source, fact_price.source)",
            rows)
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def replace_board(board: str, data: dict, source: str | None = None) -> dict:
    """用整份 data（{date: {variety: price}}）替换某板块，返回增删改统计。

    注意：这是**破坏性**操作（会删除库里有而 data 中没有的行），
    目前只供一次性迁移/重建使用；日常同步请用 sync_jinggong_from_excel()。
    """
    conn = connect()
    try:
        ensure_schema(conn)
        old = {}
        for d, v, p in conn.execute(
                "SELECT trade_date, variety, price FROM fact_price WHERE board=?", (board,)):
            old[(d, v)] = p

        new = {(d, v): float(p) for d, items in data.items()
               for v, p in items.items() if p is not None}

        added = [k for k in new if k not in old]
        removed = [k for k in old if k not in new]
        updated = [k for k in new if k in old and abs(new[k] - old[k]) > 1e-9]

        with conn:
            conn.executemany(
                "DELETE FROM fact_price WHERE board=? AND trade_date=? AND variety=?",
                [(board, d, v) for d, v in removed])
            conn.executemany(
                "INSERT INTO fact_price(board,variety,trade_date,price,source)"
                " VALUES(?,?,?,?,?)"
                " ON CONFLICT(board,variety,trade_date) DO UPDATE SET price=excluded.price",
                [(board, v, d, p, source) for (d, v), p in new.items()])
            if added or removed or updated:
                _log(conn, board, source or "sync", "ok",
                     f"+{len(added)} ~{len(updated)} -{len(removed)}")
        return {"added": len(added), "updated": len(updated), "removed": len(removed)}
    finally:
        conn.close()


# ---------------------------------------------------------------- 读 Excel（与导出脚本同口径）

def _parse_value(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if s in ("", "——", "-", "—"):
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def read_excel_data(excel_path: Path, sheet_name: str = SHEET_NAME) -> dict:
    """读 Excel 主表 → {date: {code: price}}。同一日期多行时保留填充最多的一行。"""
    import openpyxl

    wb = openpyxl.load_workbook(str(excel_path), data_only=True)
    try:
        if sheet_name not in wb.sheetnames:
            raise RuntimeError(f"Excel 缺少 sheet：{sheet_name}")
        ws = wb[sheet_name]
        data, best_fill = {}, {}
        for r in range(2, ws.max_row + 1):
            dv = ws.cell(r, 1).value
            if dv is None:
                continue
            if isinstance(dv, datetime.datetime):
                if dv.year != DATA_YEAR:
                    continue
                d = dv.strftime("%Y-%m-%d")
            elif isinstance(dv, str):
                s = dv.strip()
                if not s or s.startswith("备注"):
                    continue
                parsed = None
                for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
                    try:
                        parsed = datetime.datetime.strptime(s, fmt)
                        break
                    except ValueError:
                        continue
                if parsed is None or parsed.year != DATA_YEAR:
                    continue
                d = parsed.strftime("%Y-%m-%d")
            else:
                continue

            day = {}
            for col, code in COLUMN_MAP.items():
                val = _parse_value(ws.cell(r, col).value)
                if val is not None:
                    day[code] = val
            if day and (d not in best_fill or len(day) > best_fill[d]):
                best_fill[d] = len(day)
                data[d] = day
        return data
    finally:
        wb.close()


def sync_jinggong_from_excel(excel_path: Path) -> dict:
    """把精工 Excel 主表对齐进库。

    只增改、**不删除**：Excel 保存失败或某天只写了一半时，库里已有的数据必须保住，
    这正是切库的意义。代价是「在 Excel 里删掉某个值」不会同步到库——
    需要删除时用 manual_fix.py 显式处理。

    返回 {added, updated, only_in_db}，only_in_db 用于提示「库里有而 Excel 没有」。
    """
    data = read_excel_data(excel_path)
    new = {(d, v): float(p) for d, items in data.items()
           for v, p in items.items() if p is not None}

    conn = connect()
    try:
        ensure_schema(conn)
        old = {}
        for d, v, p in conn.execute(
                "SELECT trade_date, variety, price FROM fact_price WHERE board='jinggong'"):
            old[(d, v)] = p

        added = [k for k in new if k not in old]
        updated = [k for k in new if k in old and abs(new[k] - old[k]) > 1e-9]
        only_in_db = [k for k in old if k not in new]

        with conn:
            conn.executemany(
                "INSERT INTO fact_price(board,variety,trade_date,price,source)"
                " VALUES('jinggong',?,?,?,'excel_sync')"
                " ON CONFLICT(board,variety,trade_date) DO UPDATE SET"
                "   price=excluded.price, source=excluded.source",
                [(v, d, p) for (d, v), p in new.items()])
            if added or updated:
                _log(conn, "jinggong", "excel_sync", "ok",
                     f"+{len(added)} ~{len(updated)} keep_db_only={len(only_in_db)}")
        return {"added": len(added), "updated": len(updated),
                "only_in_db": len(only_in_db)}
    finally:
        conn.close()


# ---------------------------------------------------------------- 其余板块 JSON → 库

def sync_board_from_json(board: str, json_path, since: str | None = None) -> dict:
    """把某板块的看板 JSON 增量对齐进库（只增改、**不删除**）。

    看板 JSON 本身就是抓取脚本的最终产物，直接以它为源，不再另写一套解析。
    since: 只同步 >= 该日期的数据（日常只需覆盖近段，含隆众回补）；
           None 表示全量（首次建库用）。
    """
    import json as _json

    doc = _json.loads(Path(json_path).read_text(encoding="utf-8"))
    data = doc.get("data") or {}
    if since:
        data = {d: v for d, v in data.items() if d >= since}
    if not data:
        return {"added": 0, "updated": 0}

    names = doc.get("display_names") or {}
    units = doc.get("units") or {}
    new = {(d, v): float(p) for d, items in data.items()
           for v, p in (items or {}).items() if p is not None}

    conn = connect()
    try:
        ensure_schema(conn)
        with conn:
            conn.executemany(
                "INSERT INTO dim_variety(board,variety,display_name,unit,enabled)"
                " VALUES(?,?,?,?,1)"
                " ON CONFLICT(board,variety) DO UPDATE SET"
                "   display_name=COALESCE(excluded.display_name, dim_variety.display_name),"
                "   unit=COALESCE(excluded.unit, dim_variety.unit)",
                [(board, v, names.get(v), units.get(v))
                 for v in sorted({v for _, v in new})])

        old = {}
        sql = "SELECT trade_date, variety, price FROM fact_price WHERE board=?"
        args = (board,)
        if since:
            sql += " AND trade_date>=?"
            args = (board, since)
        for d, v, p in conn.execute(sql, args):
            old[(d, v)] = p

        added = [k for k in new if k not in old]
        updated = [k for k in new if k in old and abs(new[k] - old[k]) > 1e-9]

        with conn:
            conn.executemany(
                "INSERT INTO fact_price(board,variety,trade_date,price,source)"
                " VALUES(?,?,?,?,'json_sync')"
                " ON CONFLICT(board,variety,trade_date) DO UPDATE SET"
                "   price=excluded.price, source=excluded.source",
                [(board, v, d, p) for (d, v), p in new.items()])
            if added or updated:
                _log(conn, board, "json_sync", "ok",
                     f"+{len(added)} ~{len(updated)}")
        return {"added": len(added), "updated": len(updated)}
    finally:
        conn.close()


# ---------------------------------------------------------------- 读库 / 导出

def get_data(board: str) -> dict:
    conn = connect()
    try:
        ensure_schema(conn)
        data: dict = {}
        for d, v, p in conn.execute(
                "SELECT trade_date, variety, price FROM fact_price"
                " WHERE board=? AND price IS NOT NULL ORDER BY trade_date", (board,)):
            data.setdefault(d, {})[v] = p
        return data
    finally:
        conn.close()


def build_jinggong_doc() -> dict:
    """生成与 docs/data.json 完全同构的文档（品种按 Excel 列顺序排列）。"""
    raw = get_data("jinggong")
    order = {code: i for i, code in enumerate(COLUMN_MAP.values())}
    data = {d: dict(sorted(raw[d].items(), key=lambda kv: order.get(kv[0], 999)))
            for d in sorted(raw)}
    dates = sorted(data)
    return {
        "last_updated": dates[-1] if dates else None,
        "total_days": len(dates),
        "varieties": list(COLUMN_MAP.values()),
        "data": data,
    }
