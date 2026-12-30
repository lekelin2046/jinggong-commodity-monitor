#!/usr/bin/env python3
"""工作日 09:00 亚洲金属网专项任务。

目的
----
1. 早晨主动登录亚洲金属网并落盘 cookies。此刻账号通常不在线，一次登录即可
   稳住，15:05 主流程直接复用登录态，不必在盘中重登（盘中重登易触发站点
   短信验证，是 12-29 稀土与镁锭留空的直接原因）。
2. 顺手抓一次最新报价，**只回填上一交易日仍为空的格子**：只填空、不覆盖
   已有值、不改日期标注。上一交易日数据完整时不动任何文件。
3. 有改动才导出 JSON、提交、推送（推送失败自动重试并弹通知）。

铁律
----
抓不到就留空，绝不编造、绝不估算、绝不沿用前值。
"""
import asyncio
import datetime
import json
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

import openpyxl

from changelog import SOURCE_AUTO_CRON, current_commit_sha, norm_value, record_changes
from git_helper import publish_to_github
from jinggong_monitor.fetcher_asianmetal import fetch_async, fetch_rare_earth_sync
from jinggong_monitor.safe_io import atomic_write_json

EXCEL_PATH = SCRIPT_DIR / "2026年有色金属市场价格.xlsx"
SHEET_NAME = "日均价（2026年市场）"
WENXI_COL = 13  # 1-based：亚洲金属网闻喜镁锭
FINEST_BOARD = SCRIPT_DIR / "docs/finest/data.json"
RARE_CODES = ("PRND", "DYFE", "TB")


def _target_date() -> str:
    """上一交易日：Excel 里今天之前最近的一行日期。"""
    today = datetime.date.today()
    wb = openpyxl.load_workbook(EXCEL_PATH, read_only=True)
    ws = wb[SHEET_NAME]
    latest = None
    for row in ws.iter_rows(min_row=2, max_col=1, values_only=True):
        v = row[0]
        if isinstance(v, (datetime.datetime, datetime.date)):
            d = v.strftime("%Y-%m-%d")
            if d < today.isoformat() and (latest is None or d > latest):
                latest = d
    wb.close()
    return latest


def _fill_excel(target: str, wenxi: float) -> list:
    """只填空的闻喜镁锭格子，返回变更明细。"""
    wb = openpyxl.load_workbook(EXCEL_PATH)
    ws = wb[SHEET_NAME]
    diffs = []
    for r in range(2, ws.max_row + 1):
        v = ws.cell(r, 1).value
        if not isinstance(v, (datetime.datetime, datetime.date)):
            continue
        if v.strftime("%Y-%m-%d") != target:
            continue
        old = norm_value(ws.cell(r, WENXI_COL).value)
        if old is None:
            ws.cell(r, WENXI_COL).value = wenxi
            diffs.append({"date_row": target, "code": "Wenxi_MG", "old": old, "new": wenxi})
        break
    if diffs:
        wb.save(EXCEL_PATH)
    wb.close()
    return diffs


def _fill_finest(target: str, rare: dict) -> dict:
    """只填上一交易日仍为空的稀土格子。"""
    doc = json.loads(FINEST_BOARD.read_text(encoding="utf-8"))
    row = doc.get("data", {}).get(target)
    if row is None:
        return {}
    filled = {}
    for code in RARE_CODES:
        if row.get(code) is None and rare.get(code) is not None:
            row[code] = rare[code]
            filled[code] = rare[code]
    gaps = doc.get("gap_status", {}).get(target, {})
    for code in filled:
        gaps.pop(code, None)
    if gaps == {}:
        doc.get("gap_status", {}).pop(target, None)
    if filled:
        atomic_write_json(FINEST_BOARD, doc, sort_keys=True, backup=True,
                          backup_dir=SCRIPT_DIR / "backups/蜂巢")
    return filled


def main() -> int:
    target = _target_date()
    if not target:
        print(">>> 未找到上一交易日行，跳过。")
        return 0
    print(f">>> 目标日期（上一交易日）：{target}")

    print(">>> 登录并抓取亚洲金属网闻喜镁锭 ...")
    wenxi_raw = asyncio.run(fetch_async()).get("Wenxi_MG")
    print(f">>> 闻喜镁锭：{wenxi_raw if wenxi_raw is not None else '未获取'}")

    print(">>> 抓取稀土三品种 ...")
    rare = fetch_rare_earth_sync() or {}
    print(f">>> 稀土：{rare if rare else '未获取'}")

    excel_diffs = _fill_excel(target, float(wenxi_raw)) if wenxi_raw else []
    finest_diffs = _fill_finest(target, rare)
    print(f">>> Excel 回填：{excel_diffs or '无缺口'}")
    print(f">>> 蜂巢稀土回填：{finest_diffs or '无缺口'}")

    if not excel_diffs and not finest_diffs:
        print(">>> 上一交易日数据已完整，本次仅刷新登录态，不写文件。")
        return 0

    files = []
    if excel_diffs:
        record_changes(excel_diffs, source=SOURCE_AUTO_CRON, editor="—",
                       commit=current_commit_sha(str(SCRIPT_DIR)))
        subprocess.run([sys.executable, str(SCRIPT_DIR / "export_excel_to_json.py")],
                       cwd=str(SCRIPT_DIR), check=False)
        files += ["2026年有色金属市场价格.xlsx", "docs/data.json", "docs/changelog.json"]
    if finest_diffs:
        files.append("docs/finest/data.json")

    ok = publish_to_github(files, f"am_morning: 回填 {target} 亚洲金属网缺口")
    print(">>> 发布结果：", "成功" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
