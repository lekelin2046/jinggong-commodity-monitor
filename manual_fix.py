#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人工修正单个数据点（阶段 1 起唯一的人工改数入口）

背景
----
切库后 `docs/data.json` 由库导出，直接改 Excel 虽然仍会被同步进库，
但缺少留痕。本脚本把「改 Excel + 改库 + 记变更 + 重出 JSON」收成一步。

用法
----
    python3 manual_fix.py --date 2026-11-27 --code CU --price 79500
    python3 manual_fix.py --date 2026-11-27 --code CU --price 79500 --reason "长江现货更正"
    python3 manual_fix.py --date 2026-11-27 --code CU --price 79500 --dry-run

会做四件事：
1. 写 Excel 对应日期行、对应列（原子保存 + 写前备份）
2. Upsert 进 data/market.db
3. 追加 docs/changelog.json（source=manual_xlsx）
4. 重新导出 docs/data.json
"""
from __future__ import annotations

import argparse
import datetime
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import openpyxl  # noqa: E402

from changelog import (  # noqa: E402
    SOURCE_MANUAL_XLSX, current_commit_sha, norm_value, record_changes,
)
from jinggong_monitor import storage  # noqa: E402
from jinggong_monitor.safe_io import atomic_save_workbook  # noqa: E402

EXCEL_PATH = SCRIPT_DIR / "2026年有色金属市场价格.xlsx"
SHEET_NAME = storage.SHEET_NAME
CODE_TO_COL = {code: col for col, code in storage.COLUMN_MAP.items()}


def _find_row(ws, date_str: str) -> int | None:
    target = datetime.date.fromisoformat(date_str)
    for r in range(2, ws.max_row + 1):
        v = ws.cell(r, 1).value
        if isinstance(v, datetime.datetime) and v.date() == target:
            return r
        if isinstance(v, str) and v.strip()[:10].replace("/", "-") == date_str:
            return r
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="人工修正单个价格点")
    ap.add_argument("--date", required=True, help="YYYY-MM-DD")
    ap.add_argument("--code", required=True, help=f"品种代码，如 CU；可选：{', '.join(CODE_TO_COL)}")
    ap.add_argument("--price", required=True, type=float)
    ap.add_argument("--reason", default="", help="修正原因，写入变更记录")
    ap.add_argument("--dry-run", action="store_true", help="只打印将要做的改动")
    args = ap.parse_args()

    if args.code not in CODE_TO_COL:
        print(f"ERROR: 未知品种 {args.code}", file=sys.stderr)
        return 2
    if args.price <= 0:
        print("ERROR: 价格必须大于 0", file=sys.stderr)
        return 2
    try:
        datetime.date.fromisoformat(args.date)
    except ValueError:
        print(f"ERROR: 日期格式不对：{args.date}", file=sys.stderr)
        return 2

    col = CODE_TO_COL[args.code]
    wb = openpyxl.load_workbook(str(EXCEL_PATH))
    ws = wb[SHEET_NAME]
    row = _find_row(ws, args.date)
    created = row is None
    if created:
        row = ws.max_row + 1
        ws.cell(row, 1).value = datetime.date.fromisoformat(args.date)

    old = norm_value(ws.cell(row, col).value)
    print(f"目标：{args.date} {args.code}（第 {row} 行 / 第 {col} 列）")
    print(f"  原值：{old}")
    print(f"  新值：{args.price}")
    if args.reason:
        print(f"  原因：{args.reason}")
    if created:
        print("  ⚠️ 该日期原先没有数据行，将新建")

    if args.dry_run:
        wb.close()
        print("(--dry-run：未写入任何文件)")
        return 0

    # 1) Excel
    ws.cell(row, col).value = args.price
    atomic_save_workbook(wb, EXCEL_PATH, backup=True,
                         backup_dir=SCRIPT_DIR / "backups" / "精工")
    print(f"  ✓ Excel 已保存（备份见 backups/精工/）")

    # 2) SQLite
    n = storage.upsert_day("jinggong", args.date, {args.code: args.price},
                           source="manual_fix")
    print(f"  ✓ 库已更新 {n} 条")

    # 3) 变更留痕
    if old != args.price:
        note = f"人工修正 {args.code}：{old} → {args.price}"
        if args.reason:
            note += f"（{args.reason}）"
        n_rec = record_changes(
            [{"date_row": args.date, "code": args.code, "old": old, "new": args.price,
              "note": note}],
            source=SOURCE_MANUAL_XLSX, editor="manual_fix",
            commit=current_commit_sha(str(SCRIPT_DIR)))
        print(f"  ✓ 变更记录 {n_rec} 条")

    # 4) 重新导出
    r = subprocess.run([sys.executable, str(SCRIPT_DIR / "export_excel_to_json.py")],
                       cwd=str(SCRIPT_DIR), capture_output=True, text=True)
    if r.returncode != 0:
        print(f"  ⚠️ 导出失败：{(r.stdout + r.stderr).strip()[:300]}", file=sys.stderr)
        return 1
    print("  ✓ docs/data.json 已重新导出")
    print("\n完成。记得提交：git add docs/data.json docs/changelog.json && git commit -m \"人工修正 ...\"")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
