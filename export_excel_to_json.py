#!/usr/bin/env python3
"""
导出 data.json 供看板 HTML 动态加载。

阶段 1（2026-11-29）：数据源由 Excel 改为 SQLite
------------------------------------------------
默认路径：Excel → 对齐进库（data/market.db）→ 从库导出 docs/data.json。
Excel 仍是人工回写的入口（以 Excel 为准），但不再直接参与 JSON 生成，
因此 Excel 损坏/缺失时仍能从库导出，看板不会空白。

回退：`python3 export_excel_to_json.py --from-excel` 走旧的「直接解析 Excel」路径，
用于库故障时应急；库异常时也会自动回退。

用法: python3 export_excel_to_json.py [--from-excel] [excel_path]
默认: 2026年有色金属市场价格.xlsx
"""

import sys
import os
import json
import datetime
from pathlib import Path

try:
    import openpyxl
except ImportError:
    print("ERROR: openpyxl not installed. Run: pip install openpyxl", file=sys.stderr)
    sys.exit(1)

# ===== 配置 =====
SCRIPT_DIR = Path(__file__).parent

# 落盘安全层（2026-10-15 引入）：原子写 + 写前备份
sys.path.insert(0, str(SCRIPT_DIR / "jinggong_monitor"))
from safe_io import atomic_write_json  # noqa: E402
from jinggong_monitor import storage  # noqa: E402

# 数据源：2026年有色金属市场价格.xlsx（主人指定的唯一数据源）
DEFAULT_EXCEL = SCRIPT_DIR / "2026年有色金属市场价格.xlsx"
OUTPUT_JSON = SCRIPT_DIR / "docs" / "data.json"
SHEET_NAME = "日均价（2026年市场）"

# Excel 列 -> 品种代码映射 (1-indexed)
COLUMN_MAP = {
    2:  "ADC12",
    3:  "A380",
    4:  "AlSi9Cu3",
    5:  "A356",
    6:  "A00_AL",
    7:  "CU",
    8:  "SI_441",
    9:  "SI_3303",
    10: "MG",
    11: "MN",
    12: "SI_331",
    13: "Wenxi_MG",
    14: "AM60B",
    15: "AZ91D",
    16: "W",
    17: "WTI",
    18: "IRON_ORE",
    19: "COKE",
    # 2026-07-21 新增
    20: "SS_304",
    21: "SS_409",
    22: "SS_439",
    23: "SS_441",
    24: "NICKEL_IRON",
    25: "HIGH_CARBON_FECR",
    26: "ADC12_JAPAN_CIF",
    27: "LME_AL",
}


def parse_value(val):
    """将 Excel 单元格值转为数字或 None"""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if s in ("", "——", "-", "—"):
        return None
    # 尝试去掉逗号
    s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def export(excel_path: str, output_path: str):
    wb = openpyxl.load_workbook(excel_path, data_only=True)
    if SHEET_NAME not in wb.sheetnames:
        print(f"ERROR: Sheet '{SHEET_NAME}' not found. Available: {wb.sheetnames}", file=sys.stderr)
        sys.exit(1)

    ws = wb[SHEET_NAME]
    data = {}
    row_count = 0
    latest_date = None

    # 同一日期可能出现多行（如线上编辑回写/异常追加产生的稀疏重复行），
    # 仅保留填充品种数最多的那一行，避免稀疏行覆盖完整行（2026-09-08 事故根因）。
    best_fill = {}

    for r in range(2, ws.max_row + 1):
        date_val = ws.cell(r, 1).value
        if date_val is None:
            continue
        # 接受 datetime 和字符串两种日期格式（fill_and_verify.py 写字符串，历史行是 datetime）
        if isinstance(date_val, datetime.datetime):
            if date_val.year != 2026:
                continue
            date_str = date_val.strftime("%Y-%m-%d")
        elif isinstance(date_val, str):
            s = date_val.strip()
            if not s or s.startswith("备注"):
                continue
            # 尝试多种格式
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

        day_data = {}
        has_any = False

        for col, code in COLUMN_MAP.items():
            val = parse_value(ws.cell(r, col).value)
            if val is not None:
                day_data[code] = val
                has_any = True

        if has_any:
            # 去重：仅当填充数更多时才覆盖（保留最完整行）
            if date_str not in best_fill or len(day_data) > best_fill[date_str]:
                best_fill[date_str] = len(day_data)
                data[date_str] = day_data
                if latest_date is None or date_str > latest_date:
                    latest_date = date_str

    row_count = len(data)

    # 构建输出对象
    output = {
        "last_updated": latest_date or datetime.date.today().isoformat(),
        "total_days": row_count,
        "varieties": list(COLUMN_MAP.values()),
        "data": data,
    }

    # 原子写 + 写前备份（备份落 backups/精工/，同一自然日一份）
    from jinggong_monitor.quote_status import keep_history
    keep_history(output_path, output)
    atomic_write_json(output_path, output, indent=2,
                      backup=True,
                      backup_dir=SCRIPT_DIR / "backups" / "精工")

    print(f"OK: {row_count} days exported")
    print(f"  Source: {excel_path}")
    print(f"  Output: {output_path}")
    print(f"  Latest: {latest_date}")
    print(f"  Size: {os.path.getsize(output_path)} bytes")


def export_from_db(output_path: str, excel_path: Path = DEFAULT_EXCEL) -> bool:
    """Excel（若在）→ 对齐进库 → 从库导出 JSON。返回 True 表示走了库。"""
    excel = Path(excel_path)
    sync_note = "Excel 不存在，直接从库导出"
    if excel.exists():
        try:
            st = storage.sync_jinggong_from_excel(excel)
            if st["added"] or st["updated"]:
                sync_note = f"库已对齐 Excel（+{st['added']} ~{st['updated']}）"
            else:
                sync_note = "库与 Excel 一致"
            if st["only_in_db"]:
                sync_note += f"；⚠️ 库内有 {st['only_in_db']} 项 Excel 没有（已保留）"
        except Exception as e:  # Excel 读不了不应阻断导出
            sync_note = f"⚠️ 对齐 Excel 失败（{type(e).__name__}: {e}），按库内现有数据导出"

    doc = storage.build_jinggong_doc()
    if not doc["data"]:
        print("ERROR: 库内精工数据为空，回退 Excel 解析", file=sys.stderr)
        return False

    from jinggong_monitor.quote_status import keep_history
    keep_history(output_path, doc)
    atomic_write_json(output_path, doc, indent=2,
                      backup=True, backup_dir=SCRIPT_DIR / "backups" / "精工")
    print(f"OK: {doc['total_days']} days exported (source: SQLite)")
    print(f"  Sync: {sync_note}")
    print(f"  Output: {output_path}")
    print(f"  Latest: {doc['last_updated']}")
    print(f"  Size: {os.path.getsize(output_path)} bytes")
    return True


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    excel_path = args[0] if args else str(DEFAULT_EXCEL)

    if "--from-excel" not in sys.argv:
        try:
            if export_from_db(str(OUTPUT_JSON), Path(excel_path)):
                raise SystemExit(0)
        except SystemExit:
            raise
        except Exception as e:
            print(f"⚠️ 从库导出失败（{type(e).__name__}: {e}），回退 Excel 解析", file=sys.stderr)

    if not os.path.exists(excel_path):
        print(f"ERROR: File not found: {excel_path}", file=sys.stderr)
        sys.exit(1)
    export(excel_path, str(OUTPUT_JSON))
