#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""market_db.py — 阶段 0：把现有文件数据导入 SQLite，并校验可无损还原。

为什么要先做这一步
------------------
迁移到数据库最大的风险不是建表，而是「导入时悄悄丢数」。本脚本只做**只读导入 +
导出比对**，不碰任何生产写入路径（daily_update_all.py / 各 JSON 仍照旧）。

用法
----
    python3 tools/market_db.py init                 # 建库建表（data/market.db）
    python3 tools/market_db.py import               # Excel + 四个 JSON -> SQLite
    python3 tools/market_db.py export --out <dir>   # 从库导出 JSON 到指定目录
    python3 tools/market_db.py verify               # 导入后导出并与 docs/ 逐日比对
    python3 tools/market_db.py stats                # 库内数据概览

表结构
------
    dim_variety    品种维度（板块/品种/显示名/单位/来源/启用）
    fact_price     日价格事实（板块/品种/日期/价格/单位/来源）
    fact_ingest_log 导入留痕

命名沿用 master 项目 customer_master.db 的 dim_/fact_ 约定。
"""
from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

try:
    import openpyxl
except ImportError:  # pragma: no cover
    print("ERROR: openpyxl 未安装（pip install openpyxl）", file=sys.stderr)
    sys.exit(1)

SCRIPT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = SCRIPT_DIR / "data" / "market.db"
DOCS_DIR = SCRIPT_DIR / "docs"
EXCEL_PATH = SCRIPT_DIR / "2026年有色金属市场价格.xlsx"

# 与 export_excel_to_json.py 保持同一份映射，避免出现第二套口径
JINGGONG_SHEET = "日均价（2026年市场）"
COLUMN_MAP = {
    2: "ADC12", 3: "A380", 4: "AlSi9Cu3", 5: "A356", 6: "A00_AL",
    7: "CU", 8: "SI_441", 9: "SI_3303", 10: "MG", 11: "MN", 12: "SI_331",
    13: "Wenxi_MG", 14: "AM60B", 15: "AZ91D", 16: "W", 17: "WTI",
    18: "IRON_ORE", 19: "COKE", 20: "SS_304", 21: "SS_409", 22: "SS_439",
    23: "SS_441", 24: "NICKEL_IRON", 25: "HIGH_CARBON_FECR",
    26: "ADC12_JAPAN_CIF", 27: "LME_AL",
}
JSON_BOARDS = ["mand", "finest", "plastic"]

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


def connect(create: bool = False) -> sqlite3.Connection:
    if not create and not DB_PATH.exists():
        print(f"ERROR: 库不存在，先执行 init：{DB_PATH}", file=sys.stderr)
        sys.exit(1)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")       # 读不阻塞写
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def cmd_init() -> None:
    conn = connect(create=True)
    conn.executescript(SCHEMA)
    conn.commit()
    print(f"OK: 已建库 {DB_PATH}")
    print("    journal_mode =", conn.execute("PRAGMA journal_mode").fetchone()[0])
    conn.close()


def _parse_value(val):
    """与 export_excel_to_json.parse_value 完全一致。"""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if s in ("", "——", "-", "—"):
        return None
    s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def _read_jinggong_excel() -> dict[str, dict[str, float]]:
    """按 export_excel_to_json.py 的同一套规则读取 Excel（含同日多行取最完整行）。"""
    wb = openpyxl.load_workbook(EXCEL_PATH, data_only=True)
    if JINGGONG_SHEET not in wb.sheetnames:
        raise RuntimeError(f"Excel 缺少 sheet：{JINGGONG_SHEET}")
    ws = wb[JINGGONG_SHEET]

    data: dict[str, dict[str, float]] = {}
    best_fill: dict[str, int] = {}

    for r in range(2, ws.max_row + 1):
        date_val = ws.cell(r, 1).value
        if date_val is None:
            continue
        if isinstance(date_val, datetime.datetime):
            if date_val.year != 2026:
                continue
            date_str = date_val.strftime("%Y-%m-%d")
        elif isinstance(date_val, str):
            s = date_val.strip()
            if not s or s.startswith("备注"):
                continue
            parsed = None
            for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
                try:
                    parsed = datetime.datetime.strptime(s, fmt)
                    break
                except ValueError:
                    continue
            if parsed is None or parsed.year != 2026:
                continue
            date_str = parsed.strftime("%Y-%m-%d")
        else:
            continue

        day = {}
        for col, code in COLUMN_MAP.items():
            val = _parse_value(ws.cell(r, col).value)
            if val is not None:
                day[code] = val
        if day and (date_str not in best_fill or len(day) > best_fill[date_str]):
            best_fill[date_str] = len(day)
            data[date_str] = day

    wb.close()
    return data


def _read_json_board(board: str) -> tuple[dict, dict]:
    path = DOCS_DIR / board / "data.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    return doc, (doc.get("data") or {})


def cmd_import() -> None:
    conn = connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM fact_price WHERE board IN ('jinggong','mand','finest','plastic')")
    cur.execute("DELETE FROM dim_variety")
    now = datetime.datetime.now().isoformat(timespec="seconds")

    # ---- 精工：Excel ----
    jg = _read_jinggong_excel()
    rows = []
    unit_by_code = {}
    for code in COLUMN_MAP.values():
        unit_by_code[code] = "元/吨"
        cur.execute(
            "INSERT OR REPLACE INTO dim_variety(board,variety,display_name,unit,source,enabled)"
            " VALUES(?,?,?,?,?,1)", ("jinggong", code, code, "元/吨", "Excel"))
    for d, items in jg.items():
        for code, price in items.items():
            rows.append(("jinggong", code, d, price, unit_by_code.get(code), "Excel"))
    cur.executemany(
        "INSERT OR REPLACE INTO fact_price(board,variety,trade_date,price,unit,source)"
        " VALUES(?,?,?,?,?,?)", rows)
    cur.execute("INSERT INTO fact_ingest_log(board,variety,trade_date,source,status,note,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                ("jinggong", None, None, "Excel", "ok", f"{len(rows)} 条", now))
    print(f"  精工(Excel)：{len(jg)} 天 / {len(rows)} 条")

    # ---- 其余板块：JSON ----
    for board in JSON_BOARDS:
        doc, data = _read_json_board(board)
        varieties = doc.get("varieties") or sorted({v for items in data.values() for v in items})
        names = doc.get("display_names") or {}
        meta = doc.get("meta") or {}
        units = doc.get("units") or {}
        default_unit = doc.get("unit")

        cur.executemany(
            "INSERT OR REPLACE INTO dim_variety(board,variety,display_name,unit,source,enabled)"
            " VALUES(?,?,?,?,?,1)",
            [(board, v, names.get(v, v),
              units.get(v) or (meta.get(v, {}) or {}).get("unit") or default_unit,
              (meta.get(v, {}) or {}).get("source")) for v in varieties])

        rows = [(board, v, d, p, (meta.get(v, {}) or {}).get("unit") or default_unit,
                 (meta.get(v, {}) or {}).get("source"))
                for d, items in data.items() for v, p in items.items()]
        cur.executemany(
            "INSERT OR REPLACE INTO fact_price(board,variety,trade_date,price,unit,source)"
            " VALUES(?,?,?,?,?,?)", rows)
        cur.execute("INSERT INTO fact_ingest_log(board,variety,trade_date,source,status,note,created_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (board, None, None, "json", "ok", f"{len(rows)} 条", now))
        print(f"  {board}(JSON)：{len(data)} 天 / {len(rows)} 条")

    conn.commit()
    total = cur.execute("SELECT COUNT(*) FROM fact_price").fetchone()[0]
    print(f"OK: 入库合计 {total} 条 -> {DB_PATH}")
    conn.close()


def _load_board_from_db(conn, board: str) -> dict[str, dict[str, float]]:
    data: dict[str, dict[str, float]] = {}
    for d, v, p in conn.execute(
            "SELECT trade_date, variety, price FROM fact_price"
            " WHERE board=? AND price IS NOT NULL ORDER BY trade_date", (board,)):
        data.setdefault(d, {})[v] = p
    return data


def build_export(conn, board: str) -> dict:
    """按现有 JSON 结构重建整份文档（data/last_updated/total_days 由库重算）。"""
    data = _load_board_from_db(conn, board)
    dates = sorted(data)
    if board == "jinggong":
        return {
            "last_updated": dates[-1] if dates else None,
            "total_days": len(dates),
            "varieties": list(COLUMN_MAP.values()),
            "data": data,
        }
    # 非精工板块：顶层其余字段沿用现有文件（source/unit/meta/display_names 等属配置）
    template = json.loads((DOCS_DIR / board / "data.json").read_text(encoding="utf-8"))
    out = dict(template)
    out["data"] = data
    out["last_updated"] = dates[-1] if dates else None
    out["total_days"] = len(dates)
    return out


def cmd_export(out_dir: Path) -> None:
    conn = connect()
    out_dir.mkdir(parents=True, exist_ok=True)
    for board, sub in [("jinggong", ""), *[(b, b) for b in JSON_BOARDS]]:
        doc = build_export(conn, board)
        target = out_dir / sub / "data.json" if sub else out_dir / "data.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  导出 {target}（{len(doc['data'])} 天）")
    conn.close()


def _diff_board(board: str, src: dict, dst: dict) -> dict:
    s, d = src.get("data") or {}, dst.get("data") or {}
    s_dates, d_dates = set(s), set(d)
    only_src = sorted(s_dates - d_dates)
    only_dst = sorted(d_dates - s_dates)

    value_diffs = []
    for day in sorted(s_dates & d_dates):
        sv, dv = s[day], d[day]
        for v in sorted(set(sv) | set(dv)):
            a, b = sv.get(v), dv.get(v)
            if a is None and b is None:
                continue
            if a is None or b is None or abs(float(a) - float(b)) > 1e-9:
                value_diffs.append((day, v, a, b))
    return {
        "board": board,
        "src_days": len(s_dates), "dst_days": len(d_dates),
        "only_src": only_src, "only_dst": only_dst,
        "value_diffs": value_diffs,
    }


def cmd_verify(report_path: Path | None = None) -> int:
    conn = connect()
    tmp = Path(tempfile.mkdtemp(prefix="marketdb-verify."))
    results = []
    for board, sub in [("jinggong", ""), *[(b, b) for b in JSON_BOARDS]]:
        exported = build_export(conn, board)
        src_path = DOCS_DIR / sub / "data.json" if sub else DOCS_DIR / "data.json"
        source = json.loads(src_path.read_text(encoding="utf-8"))
        results.append(_diff_board(board, source, exported))
    conn.close()

    lines = ["# SQLite 阶段 0 导入比对报告", "",
             f"生成时间：{datetime.datetime.now():%Y-%m-%d %H:%M}", ""]
    ok = True
    for r in results:
        clean = not r["only_src"] and not r["only_dst"] and not r["value_diffs"]
        ok = ok and clean
        mark = "一致" if clean else "有差异"
        lines += [f"## {r['board']}：{mark}", "",
                  f"- 源文件天数：{r['src_days']}，库导出天数：{r['dst_days']}",
                  f"- 仅源文件有：{len(r['only_src'])} 天",
                  f"- 仅库内有：{len(r['only_dst'])} 天",
                  f"- 数值差异：{len(r['value_diffs'])} 处", ""]
        if r["only_src"][:10]:
            lines.append(f"- 仅源文件有的日期（前 10）：{', '.join(r['only_src'][:10])}")
        if r["only_dst"][:10]:
            lines.append(f"- 仅库内有的日期（前 10）：{', '.join(r['only_dst'][:10])}")
        if r["value_diffs"][:10]:
            lines.append("- 数值差异（前 10）：")
            for day, v, a, b in r["value_diffs"][:10]:
                lines.append(f"  - {day} {v}: 源={a} 库={b}")
        lines.append("")

    lines += ["## 结论", "",
              "全部板块零差异，可进入阶段 1（写入侧切库）。" if ok
              else "存在差异，**不要进入阶段 1**，先定位差异来源。", ""]
    text = "\n".join(lines)
    if report_path:
        report_path.write_text(text, encoding="utf-8")
        print(f"报告已写入：{report_path}")
    print(text)
    return 0 if ok else 1


def cmd_stats() -> None:
    conn = connect()
    print(f"库：{DB_PATH}")
    for board, days, rows, first, last in conn.execute(
            "SELECT board, COUNT(DISTINCT trade_date), COUNT(*), MIN(trade_date), MAX(trade_date)"
            " FROM fact_price GROUP BY board ORDER BY board"):
        print(f"  {board:10s} {days:5d} 天  {rows:6d} 条  {first} -> {last}")
    n = conn.execute("SELECT COUNT(*) FROM dim_variety").fetchone()[0]
    print(f"  dim_variety: {n} 个品种")
    conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="阶段 0：文件数据导入 SQLite 并校验")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("import")
    p_exp = sub.add_parser("export")
    p_exp.add_argument("--out", required=True)
    p_ver = sub.add_parser("verify")
    p_ver.add_argument("--report", default="")
    sub.add_parser("stats")
    args = ap.parse_args()

    if args.cmd == "init":
        cmd_init()
    elif args.cmd == "import":
        cmd_import()
    elif args.cmd == "export":
        cmd_export(Path(args.out))
    elif args.cmd == "verify":
        return cmd_verify(Path(args.report) if args.report else None)
    elif args.cmd == "stats":
        cmd_stats()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
