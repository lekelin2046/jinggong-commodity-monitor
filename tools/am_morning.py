#!/usr/bin/env python3
"""工作日 09:00 亚洲金属网专项任务。

目的
----
1. 早晨主动登录亚洲金属网并落盘 cookies。此刻账号通常不在线，一次登录即可
   稳住，15:05 主流程直接复用登录态，不必在盘中重登（盘中重登易触发站点
   短信验证，是 12-29 稀土与镁锭留空的直接原因）。
2. 顺手抓一次最新报价，**只回填上一交易日仍为空的格子**：只填空、不覆盖
   已有值、不改日期标注。报价日期与目标日不符一律不填（价格与日期取自
   同一行／同一篇文章），上一交易日数据完整时不动任何文件。
3. 有改动才导出 JSON、提交、推送（推送失败自动重试并弹通知）。

铁律
----
抓不到就留空，绝不编造、绝不估算、绝不沿用前值。
"""
import asyncio
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

import openpyxl
from playwright.async_api import async_playwright

from changelog import SOURCE_AUTO_CRON, current_commit_sha, norm_value, record_changes
from git_helper import publish_to_github
from jinggong_monitor import fetcher_asianmetal as am
from jinggong_monitor.safe_io import atomic_write_json

EXCEL_PATH = SCRIPT_DIR / "2026年有色金属市场价格.xlsx"
SHEET_NAME = "日均价（2026年市场）"
WENXI_COL = 13  # 1-based：亚洲金属网闻喜镁锭
FINEST_BOARD = SCRIPT_DIR / "docs/finest/data.json"
RARE_CODES = ("PRND", "DYFE", "TB")


def _pick_rare_earth_with_date(code: str, rows: list):
    """取稀土价与**同一行**的更新时间。价格与日期必须同行，避免张冠李戴。"""
    _url, name, spec_kw, unit, (lo, hi) = am.RARE_EARTH_TARGETS[code]
    for cells in rows:
        head = " ".join(cells[:2])
        if name not in head:
            continue
        if not any(spec_kw in c for c in cells):
            continue
        if unit not in cells:
            continue
        for c in cells:
            m = am._RANGE_RE.fullmatch(c.strip())
            if not m:
                continue
            low = float(m.group(1).replace(",", ""))
            high = float(m.group(2).replace(",", ""))
            if lo <= low <= high <= hi:
                date = next((x.strip() for x in cells
                             if re.fullmatch(r"\d{4}-\d{2}-\d{2}", x.strip())), None)
                return round((low + high) / 2, 2), date
        return None, None
    return None, None


async def _find_magnesium_article(page):
    """找最新一篇镁锭分区域价格文章，返回 (href, 发布日期)。"""
    await page.goto(am.NEWS_LIST_URL, timeout=60000, wait_until="domcontentloaded")
    await page.wait_for_timeout(3000)
    for link in await page.query_selector_all("a"):
        try:
            text = (await link.inner_text()).strip()
            href = await link.get_attribute("href")
            if not href or "/news/" not in href:
                continue
            if "99.95" in text or "镁合金" in text or "镁粉" in text or "镁阳极" in text:
                continue
            if "镁锭" not in text or "价格" not in text or "分区域" not in text:
                continue
            m = re.search(r"\[(\d{4}-\d{2}-\d{2})", text)
            date = m.group(1) if m else None
            return (href if href.startswith("http") else am.BASE_URL + href), date
        except Exception:
            continue
    return None, None


async def _fetch_am() -> dict:
    """登录后抓镁锭与稀土，返回 {code: (值, 报价日期)}。"""
    out = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context()
        await am._load_cookies(ctx)
        page = await ctx.new_page()

        # 镁锭
        url, date = await _find_magnesium_article(page)
        if url:
            await page.goto(url, timeout=60000, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            if "index.shtml" in page.url or "login" in page.url.lower():
                if await am._login_in_popup(page):
                    await page.goto(url, timeout=60000, wait_until="domcontentloaded")
                    await page.wait_for_timeout(3000)
            price = await am._extract_from_html(page)
            if price:
                out["Wenxi_MG"] = (price, date)
            else:
                # 留证便于事后判断是登录失效、风控拦截还是页面改版
                shot_dir = SCRIPT_DIR / "screenshots" / datetime.date.today().isoformat()
                shot_dir.mkdir(parents=True, exist_ok=True)
                shot = shot_dir / f"am_morning_magnesium_{datetime.datetime.now():%H%M%S}.png"
                try:
                    await page.screenshot(path=str(shot), full_page=True, timeout=15000)
                    print(f">>> 镁锭文章未取到价格（不做 OCR 兜底），截图留证 {shot}")
                except Exception:
                    print(">>> 镁锭文章未取到价格（不做 OCR 兜底），截图失败")
        else:
            print(">>> 未找到镁锭分区域文章")

        # 稀土
        for code in RARE_CODES:
            try:
                rows = await am._page_table_rows(page, am.RARE_EARTH_TARGETS[code][0])
            except Exception as exc:  # noqa: BLE001
                print(f">>> {code} 页访问失败: {type(exc).__name__}: {exc}")
                continue
            if "登录查看" in " ".join(" ".join(r) for r in rows):
                if await am._login_in_popup(page):
                    rows = await am._page_table_rows(page, am.RARE_EARTH_TARGETS[code][0])
            value, date = _pick_rare_earth_with_date(code, rows)
            if value is not None:
                out[code] = (value, date)

        await am._save_cookies(ctx)
        await browser.close()
    print(f">>> 抓取结果（值, 报价日期）：{out}")
    return out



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

    raw = asyncio.run(_fetch_am())

    # 日期不符一律不填：9 点站点可能已挂出新一天报价，填进昨日就是伪标
    accepted = {}
    for code, (value, date) in raw.items():
        if date == target:
            accepted[code] = value
        else:
            print(f">>> {code} 报价日期 {date} ≠ 目标 {target}，不填")
    wenxi = accepted.get("Wenxi_MG")
    rare = {c: accepted[c] for c in RARE_CODES if c in accepted}

    excel_diffs = _fill_excel(target, float(wenxi)) if wenxi else []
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
