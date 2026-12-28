#!/usr/bin/env python3
"""
全品种每日抓取脚本（25 项，仅工作日）
覆盖: ccmn(7) + SMM(7，含 ADC12日本CIF) + 亚洲金属网闻喜镁锭(1) + 中钨在线钨粉(1)
      + akshare WTI(1) + 钢铁(2) + 卓创(6) = 25 品种
交易日：由 jinggong_monitor/trading_calendar.py 统一判定，周末/法定节假日自动跳过。

LME 铝（第 27 列）：2026-09-16 起改为【次日 9:00 按「官方数据日」回填】，
见 backfill_lme_official.py。原因：LME 官方价伦敦 12:30 定价、北京 19:30-20:30
才发布，15:00 抓到的最新值必然是前一伦敦交易日的官方价；若写进当日行会造成
「表上日期 ≠ 官方数据日」的错位。故 15:00 该列留空，由次日 9:00 定时任务补进
上一个官方数据日那一行。合计全表仍为 26 品种。

用法: python3 daily_update_all.py
"""

import sys, os, json, datetime, asyncio, re, subprocess, time
from pathlib import Path
from typing import Optional

SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

try:
    import openpyxl
except ImportError:
    print("ERROR: openpyxl not installed", file=sys.stderr)
    sys.exit(1)

# ===== 常量 =====
# 2026-07-08：修正数据源为原始 Excel（共享(2).xlsx 为不完整副本）
EXCEL_PATH = SCRIPT_DIR / "2026年有色金属市场价格.xlsx"
SHEET_NAME = "日均价（2026年市场）"
TODAY = datetime.date.today().isoformat()

# ===== 交易日判定（2026-09-10 抽为公共模块）=====
# 统一由 jinggong_monitor/trading_calendar.py 提供，全项目共用一份法定节假日表，
# 避免主抓取/塑料牌号/补抓检查三处各写一份而失同步。2026-09-08 确立跳过逻辑。
from jinggong_monitor.trading_calendar import (   # noqa: E402
    is_trading_day as _is_trading_day,
    skip_reason as _skip_reason,
)

# 落盘安全层（2026-10-15 引入）：原子写（tmp + fsync + os.replace）+ 写前备份。
# 原先 wb.save() 是「先截断再重写」，中途被杀会得到一个损坏的 xlsx。
# 详见 jinggong_monitor/safe_io.py。
from jinggong_monitor.safe_io import atomic_save_workbook  # noqa: E402

# Excel 列 → (品种代码, 来源)
COL_MAP = {
    2:  ("ADC12",    "smm"),  3:  ("A380",      "smm"),
    4:  ("AlSi9Cu3", "smm"),  5:  ("A356",      "smm"),
    6:  ("A00_AL",   "ccmn"), 7:  ("CU",        "ccmn"),
    8:  ("SI_441",   "ccmn"), 9:  ("SI_3303",   "ccmn"),
    10: ("MG",       "ccmn"), 11: ("MN",        "ccmn"),
    12: ("SI_331",   "ccmn"),
    13: ("Wenxi_MG", "asianmetal"),  14: ("AM60B",     "smm"),
    15: ("AZ91D",    "smm"),
    16: ("W",        "web"),  17: ("WTI",       "wti"),
    18: ("IRON_ORE", "steel"), 19: ("COKE",     "steel"),
    # 2026-07-21 新增：卓创 6 品种 + SMM ADC12日本CIF
    20: ("SS_304",   "sci99"), 21: ("SS_409",     "sci99"),
    22: ("SS_439",   "sci99"), 23: ("SS_441",     "sci99"),
    24: ("NICKEL_IRON", "sci99"), 25: ("HIGH_CARBON_FECR", "sci99"),
    26: ("ADC12_JAPAN_CIF", "smm"),
    27: ("LME_AL",   "lme"),
}

# 延后回填的品种：15:00 不抓、单元格留空，由次日 9:00 的 backfill_lme_official.py
# 按「官方数据日」写入对应行（2026-09-16 主人定口径）。写表时单独归类，
# 不计入「缺失」告警，避免每日日志出现假失败。
DEFERRED_CODES = {"LME_AL"}

# CCMN 返回 key → 品种代码
CCMN_KEYS = {
    "A00_AL":       "A00_AL",
    "CU":           "CU",
    "SI_553_331_AVG":  "SI_441",
    "SI_3303_2202_MIN": "SI_3303",
    "SI_553_331_MAX":  "SI_331",
    "MG":           "MG",
    "MN":           "MN",
}


def get_row(ws):
    """查找或创建今天的数据行"""
    td = datetime.date.today()
    for r in range(2, ws.max_row + 1):
        v = ws.cell(r, 1).value
        if isinstance(v, datetime.datetime) and v.date() == td:
            return r
    nr = ws.max_row + 1
    ws.cell(nr, 1).value = td
    return nr


# ===== CCMN 抓取 =====
async def fetch_ccmn() -> dict:
    print("  ccmn 长江现货...", end="", flush=True)
    from jinggong_monitor.fetcher_ccmn import CcmnFetcher
    from jinggong_monitor.quote_pool import ccmn
    raw = ccmn(CcmnFetcher, CCMN_KEYS)
    result = {}
    for ccmn_key, code in CCMN_KEYS.items():
        if ccmn_key in raw and raw[ccmn_key] is not None:
            result[code] = raw[ccmn_key]
    print(f" {len(result)} 品种")
    return result


# ===== SMM 抓取 =====
async def fetch_smm() -> dict:
    print("  SMM 上海有色...", end="", flush=True)
    from jinggong_monitor.fetcher_smm import _fetch_smm_raw
    # 2026-09-17 加固：原 90s 会掐断 fetcher 内部的「cookies 失效 → 重登录」路径
    # （两页抓取约 20s + 重登录约 40s + 重抓约 20s），超时被取消后 SMM 全列归零。
    # 提到 260s，给重登录留足余量；正常路径仍只需 10-20s，不受影响。
    try:
        keys = ("ADC12", "A380", "AlSi9Cu3", "A356", "WenxiMG", "AM60B", "AZ91D", "ADC12_JAPAN_CIF")
        prices = await asyncio.wait_for(_fetch_smm_raw(keys=keys), timeout=260)
    except asyncio.TimeoutError:
        print(" 超时（260s）")
        return {}
    mapped = {}
    for k, v in prices.items():
        mapped["Wenxi_MG" if k == "WenxiMG" else k] = v
    # ADC12_JAPAN_CIF 直接透传
    if "ADC12_JAPAN_CIF" in prices:
        mapped["ADC12_JAPAN_CIF"] = prices["ADC12_JAPAN_CIF"]
    print(f" {len(mapped)} 品种")
    return mapped


# ===== 亚洲金属网闻喜镁锭 =====
async def fetch_asianmetal() -> dict:
    print("  亚洲金属网（闻喜镁锭）...", end="", flush=True)
    try:
        from jinggong_monitor.fetcher_asianmetal import fetch_async
        prices = await asyncio.wait_for(fetch_async(), timeout=120)
        if prices and "Wenxi_MG" in prices:
            print(f" {prices['Wenxi_MG']} 元/吨")
            return prices
        print(" 未获取")
        return {}
    except asyncio.TimeoutError:
        print(f" 超时（120s）")
        return {}
    except Exception as e:
        print(f" 失败: {e}")
        return {}


# ===== 钨粉 =====
def fetch_tungsten() -> dict:
    """中钨在线钨粉价格（HTTP 抓取，规避 www.chinatungsten.com 的 HTTPS/SSL 故障）

    说明：此前直接 requests.get("https://www.chinatungsten.com/price/")，但该站点
    HTTPS 证书/TLS 已损坏（SSLError: record layer failure），稳定失败。
    正确入口是 http://news.chinatungsten.com（英文门户的中文每日价栏目），由
    ChinatungstenFetcher 解析「钨粉价格 X 元/千克」。2026-07-08 实测可正常返回。
    """
    print("  中钨在线（钨粉）...", end="", flush=True)
    try:
        from jinggong_monitor.fetcher_tungsten import ChinatungstenFetcher
        res = ChinatungstenFetcher().fetch()
        if res and "W" in res:
            v = float(res["W"])
            print(f" {v} 元/千克")
            return {"W": v}
        print(" 未匹配到")
        return {}
    except Exception as e:
        print(f" 失败: {e}")
        return {}


# ===== WTI =====
def fetch_wti() -> dict:
    """获取WTI估算（CL实时价 or SC原油/7.15）"""
    print("  WTI 原油...", end="", flush=True)
    # 首选 CL（NYMEX 外盘实时），akshare 上游偶发空返回，重试 3 次
    import time as _time
    for attempt in range(1, 4):
        try:
            import akshare as ak
            df = ak.futures_foreign_commodity_realtime(symbol="CL")
            if df is not None and len(df) > 0:
                price = round(float(df.iloc[0]["最新价"]), 2)
                print(f" {price} USD (CL)")
                return {"WTI": price}
            print(f"(CL 空返回, 第{attempt}次)", end="", flush=True)
        except Exception as e:
            print(f"(CL 失败: {type(e).__name__}, 第{attempt}次)", end="", flush=True)
        if attempt < 3:
            _time.sleep(2)
    print()
    # 兜底 SC0（国内 SC 原油主力 /7.15）。注意：SC 日盘 15:00 收盘，
    # 15:00 定时任务运行时新浪当日 K 线往往尚未收录 → 空 df，勿填旧值（守铁律）
    try:
        import akshare as ak
        dt = TODAY.replace("-", "")
        df = ak.futures_main_sina(symbol="SC0", start_date=dt, end_date=dt)
        if df is None or len(df) == 0:
            print(" 失败: SC0 当日数据未收录（新浪延迟，通常收盘后数小时才有）")
            return {}
        close = float(df.iloc[-1]["收盘价"])
        price = round(close / 7.15, 2)
        print(f" {price} USD (SC/7.15)")
        return {"WTI": price}
    except Exception as e:
        print(f" 失败: {e}")
        return {}


# ===== 钢铁（铁矿石 / 冶金焦）=====
async def fetch_steel() -> dict:
    """SMM 钢铁频道：进口铁矿石卡粉65%京唐港、一级冶金焦 MT<7 全国均价

    无需登录；Playwright 渲染 + 正则提取（见 jinggong_monitor.fetcher_steel）。
    在本脚本已运行的事件循环中执行，必须走 fetch_async() 避免 asyncio.run 嵌套。
    """
    print("  钢铁（铁矿石/冶金焦）...", end="", flush=True)
    try:
        from jinggong_monitor.fetcher_steel import fetch_async
        res = await fetch_async()
        if res:
            print(f" 铁矿石={res.get('IRON_ORE')} 冶金焦={res.get('COKE')}")
            return res
        print(" 未匹配到")
        return {}
    except Exception as e:
        print(f" 失败: {e}")
        return {}


# ===== 卓创资讯（6 品种）=====
async def fetch_sci99() -> dict:
    """卓创资讯：Playwright 加载 cookie 抓取 6 个品种平均价
    依赖 cookies/sci99.json，cookie 失效时跳过（不估算，守铁律）
    """
    print("  卓创资讯（6品种）...", end="", flush=True)
    try:
        from jinggong_monitor.fetcher_sci99 import fetch_sci99_async
        holder: dict = {}
        try:
            # 2026-08-28 修复：总时限 120s→300s（6 品种各约 45s+2s 封顶），
            # 并传入 holder，超时时也保留已取部分，不再整体丢弃
            prices = await asyncio.wait_for(fetch_sci99_async(holder=holder), timeout=300)
        except asyncio.TimeoutError:
            prices = holder
            print(f" 超时（300s）保留部分 {len(prices)} 项", end="", flush=True)
        if prices:
            names = {"SS_304": "304", "SS_409": "409", "SS_439": "439",
                     "SS_441": "441", "NICKEL_IRON": "镍铁", "HIGH_CARBON_FECR": "铬铁"}
            summary = " ".join(f"{names.get(k,k)}={v}" for k,v in sorted(prices.items()))
            print(f" {summary}")
            return prices
        print(" 无结果（cookie 可能过期）")
        return {}
    except asyncio.TimeoutError:
        print(f" 超时（300s）")
        return {}
    except Exception as e:
        print(f" 失败: {e}")
        import traceback; traceback.print_exc()
        return {}


# ===== 写 Excel =====
def write_excel(all_prices: dict) -> int:
    from changelog import record_changes, SOURCE_AUTO_CRON, norm_value, current_commit_sha
    wb = openpyxl.load_workbook(EXCEL_PATH)
    ws = wb[SHEET_NAME]
    row = get_row(ws)
    written, skipped, deferred = [], [], []
    diffs = []

    # 日期行标识（用于变更记录）
    dv = ws.cell(row, 1).value
    if isinstance(dv, datetime.datetime):
        date_str = dv.strftime("%Y-%m-%d")
    elif isinstance(dv, str):
        date_str = dv.strip()
    else:
        date_str = TODAY

    for col, (code, src) in COL_MAP.items():
        old_val = norm_value(ws.cell(row, col).value)
        if code in all_prices and all_prices[code] is not None:
            new_val = float(all_prices[code])
            ws.cell(row, col).value = new_val
            written.append(code)
            if old_val != new_val:
                diffs.append({"date_row": date_str, "code": code, "old": old_val, "new": new_val})
        else:
            # 延后回填的品种（如 LME_AL）不算「缺失」，避免每日假告警
            (deferred if code in DEFERRED_CODES else skipped).append(code)
    # 阶段 1（2026-11-29）：主流程直写 SQLite（读侧权威）。
    # 先写库再写 Excel：即使 Excel 保存失败/文件损坏，当日数据仍在库中，导出不受影响。
    # 库故障只告警、不阻断——Excel 落盘与后续导出仍走原有路径。
    try:
        from jinggong_monitor import storage
        day_prices = {code: float(all_prices[code])
                      for code, _src in COL_MAP.values()
                      if code in all_prices and all_prices[code] is not None}
        n_db = storage.upsert_day("jinggong", date_str, day_prices, source="auto_cron")
        print(f"  DB: 写入 {n_db} 项 -> data/market.db")
    except Exception as e:
        print(f"  ⚠️ DB 写入失败（{type(e).__name__}: {e}），Excel 仍照常落盘")

    # 原子保存 + 写前备份（备份落 backups/精工/，同一自然日一份）。
    # 注意：原先只有 9:00 的 LME 任务会备份主表，15:00 主流程是「无备份覆盖」，
    # 导致一天只有一个备份时点；此处补齐。
    atomic_save_workbook(
        wb, EXCEL_PATH,
        backup=True, backup_dir=SCRIPT_DIR / "backups" / "精工",
    )
    active_total = len(COL_MAP) - len(DEFERRED_CODES)
    print(f"  行 {row}: 写入 {len(written)}/{active_total} 项")
    if deferred:
        print(f"  延后: {', '.join(deferred)}（次日 9:00 按官方数据日回填）")
    if skipped:
        print(f"  缺: {', '.join(skipped)}")

    # 变更留痕（自动抓取覆盖）
    if diffs:
        sha = current_commit_sha(str(SCRIPT_DIR))
        n = record_changes(diffs, source=SOURCE_AUTO_CRON, editor="—", commit=sha)
        print(f"  📝 变更留痕 {n} 条（auto_cron）")
    return row


# ===== 导出 + Push =====
def run_git(args, timeout=60, retries=3):
    """带超时与重试的 git 调用，规避沙箱网络 github.com 偶发挂起。"""
    last = None
    for i in range(retries):
        try:
            r = subprocess.run(["git"] + args, cwd=str(SCRIPT_DIR),
                               capture_output=True, text=True, timeout=timeout)
            if r.returncode == 0:
                return r
            msg = (r.stdout + r.stderr).lower()
            if any(k in msg for k in ("timed out", "timeout", "could not resolve",
                                      "connection", "403", "502", "503", "non-fast-forward")):
                print(f"  git {' '.join(args)} 可重试({msg.strip()[:100]}) 重试 {i+1}/{retries}")
                time.sleep(3); last = r; continue
            return r
        except subprocess.TimeoutExpired:
            print(f"  git {' '.join(args)} 超时({timeout}s) 重试 {i+1}/{retries}")
            last = None; time.sleep(3)
    return last


def export_and_push(row: int, push: bool = True):
    print("  导出 data.json...")
    subprocess.run([sys.executable, str(SCRIPT_DIR / "export_excel_to_json.py")],
        cwd=str(SCRIPT_DIR), capture_output=True, text=True)
    if not push:
        # 由编排器 daily_all.py 统一提交推送（合并定时任务后 push 由 5 次收敛为 1 次）
        print("  (--no-push：跳过提交推送，交由编排器统一处理)")
        return True
    # 2026-09-11 修正：changelog.json 由 write_excel 写入，此前未纳入 git add，
    # 导致自动抓取的变更留痕永远上不了线上 changelog 页（09-08 / 09-10 / 09-11 连续三次踩坑，
    # 每次都要人工补提交）。此处与 data.json 一并提交。
    r = run_git(["add", "docs/data.json", "docs/changelog.json"])
    if r.returncode != 0:
        print(f"  ⚠️ git add: {(r.stdout + r.stderr).strip()}")
        return False
    r = run_git(["commit", "-m", f"全品种更新 {TODAY} row={row}"])
    if r.returncode != 0 and "nothing to commit" not in (r.stdout + r.stderr).lower():
        print(f"  ⚠️ git commit: {(r.stdout + r.stderr).strip()}")
        return False
    r = run_git(["push"], timeout=90, retries=4)
    if r is None or (r.returncode != 0 and "nothing to commit" not in (r.stdout + r.stderr).lower()):
        print(f"  ⚠️ git push 失败: {((r.stdout + r.stderr).strip() if r else 'timeout')}")
        return False
    # 2026-09-11 加固：push 可能"静默失败"（commit 成功、网络抖动导致推送未达），
    # 表观现象是本地领先远端 1 个提交而线上仍停在前一日。此处显式核验。
    v = run_git(["rev-list", "--left-right", "--count", "HEAD...origin/main"],
                timeout=30, retries=2)
    if v is not None and v.returncode == 0:
        counts = v.stdout.split()
        if counts[:2] != ["0", "0"]:
            print(f"  ⚠️ 推送后本地/远端不一致（{v.stdout.strip()}），需手动补推")
            return False
    print("  ✅ 推送成功")
    return True


async def main(push: bool = True):
    # ===== 周末及法定节假日跳过（2026-09-08 确立）=====
    # 所有数据源周末/法定节假日均休市（LME/SMM/长江现货/卓创等），不应抓取。
    # 此前因定时任务未过滤周末，导致 Excel 写入 34 个周末行（部分含错误数据）。
    # 现强制跳过：周六(5)/周日(6) 及 中国法定节假日（HOLIDAYS_2026）。
    today_d = datetime.date.today()
    if not _is_trading_day(today_d):
        wd_name = _skip_reason(today_d)
        print(f"\n⏸️  今日为{wd_name}（{TODAY}），市场休市，跳过抓取。")
        print(f"  如需补录，请于下一工作日手动运行。\n")
        return

    print(f"\n{'='*50}")
    print(f"  全品种抓取 · {TODAY}")
    print(f"{'='*50}\n")

    # 第一步: git pull + 同步在线编辑到 Excel
    print("[0/4] 同步在线编辑...")
    try:
        run_git(["pull"], timeout=60, retries=2)
        print("  git pull 完成")
        # 将 data.json 中的在线编辑回写到 Excel
        from sync_from_web import sync_to_excel
        sync_to_excel()
    except Exception as e:
        print(f"  ⚠️ 同步失败: {e}（继续执行）")

    all_prices = {}
    failed_sources: list[str] = []

    # ===== 单源容错（2026-09-18 加固）=====
    # 背景：ccmn.cn 全站 500 时 fetch_ccmn() 抛 FetchError 未被捕获，导致整轮
    # 中止、其余 18 项全部未写入（09-18 实测）。单源故障不应拖垮全表。
    # 原则不变：抓不到就留空，绝不编造、绝不沿用前值 —— 此处只保证「其余源照常」。
    async def _safe_async(label, coro):
        try:
            return await coro or {}
        except Exception as e:
            failed_sources.append(label)
            print(f"  ⚠️ {label} 抓取失败，相关列留空（守铁律，不编造）: {type(e).__name__}: {e}")
            return {}

    def _safe_sync(label, fn):
        try:
            return fn() or {}
        except Exception as e:
            failed_sources.append(label)
            print(f"  ⚠️ {label} 抓取失败，相关列留空（守铁律，不编造）: {type(e).__name__}: {e}")
            return {}

    all_prices.update(await _safe_async("ccmn(7)", fetch_ccmn()))
    print()
    all_prices.update(await _safe_async("SMM(8)", fetch_smm()))
    print()
    # 亚洲金属网闻喜镁锭覆盖 SMM 的 Wenxi_MG（项目要求主源为亚洲金属网）
    all_prices.update(await _safe_async("asianmetal(闻喜镁锭)", fetch_asianmetal()))
    print()
    all_prices.update(_safe_sync("中钨在线(钨粉)", fetch_tungsten))
    all_prices.update(_safe_sync("akshare(WTI)", fetch_wti))
    all_prices.update(await _safe_async("钢铁(2)", fetch_steel()))
    all_prices.update(await _safe_async("卓创(6)", fetch_sci99()))
    print()
    if failed_sources:
        print(f"  ⚠️ 本轮失败源: {', '.join(failed_sources)}（LME_AL 另按设计延后）")
    if not all_prices:
        print("\n  ❌ 全部数据源均失败，不写表、不发布（避免写入空行）。")
        return
    # ===== LME 铝：2026-09-16 起不在 15:00 抓取 =====
    # 该源为 day-delayed 官方价（伦敦 12:30 定价、北京 19:30-20:30 发布），15:00
    # 只能拿到前一伦敦交易日值，写入当日行会造成日期错位。现改为次日 9:00 由
    # backfill_lme_official.py 按「官方数据日」回填 → 此处第 27 列留空。
    print("  LME（铝）... 延后：15:00 不抓，次日 9:00 按官方数据日回填（backfill_lme_official.py）")

    print(f"[写表] ", end="")
    row = write_excel(all_prices)

    print(f"[发布] ", end="")
    export_and_push(row, push=push)

    # ===== 「直接写 JSON」影子比对（2026-10-16 新增）=====
    # 目的：持续验证「抓取结果不经 Excel、直接写 data.json」是否与现有
    # 「Excel → export_excel_to_json.py」链路逐日逐品种等价，为后续废弃 Excel 中转铺路。
    # 届时两项长期成本同时消失：①「新增品种须在 5 处手工同步」（前端漏改静默失效）；
    # ②「在线编辑必须回写 Excel，否则下次导出被覆盖」。
    # 纯只读：只读 docs/data.json、只往 output/ 追加一行报告；异常一律吞掉，不阻断主流程。
    print("[影子] ", end="")
    try:
        from jinggong_monitor.direct_json import shadow_compare
        shadow_compare(
            all_prices, TODAY, COL_MAP,
            SCRIPT_DIR / "docs" / "data.json",
            SCRIPT_DIR / "output" / "direct_json_shadow.jsonl",
        )
    except Exception as _e:  # noqa: BLE001  比对失败绝不影响抓取与发布
        print(f"⚠️ 影子比对跳过（不影响主流程）: {type(_e).__name__}: {_e}")

    # ===== 异地备份（2026-10-15 新增）=====
    # 主表与 sources/ 下客户原始表均被 .gitignore 的 *.xlsx 排除，只存在于本机，
    # 磁盘故障即全部丢失。此处同步到私有镜像仓库 jinggong-commodity-backup。
    # 距上次备份满 7 天才实际执行（不自建定时任务）；失败只告警、不影响主流程。
    print(f"[备份] ", end="")
    try:
        from sync_excel_mirror import sync as _mirror_sync
        _mirror_ok, _mirror_msg = _mirror_sync()
        print(("✓ " if _mirror_ok else "⚠️ ") + _mirror_msg)
    except Exception as _e:  # noqa: BLE001  备份失败绝不阻断抓取与发布
        print(f"⚠️ 异地备份异常（不影响主流程）: {type(_e).__name__}: {_e}")

    active_total = len(COL_MAP) - len(DEFERRED_CODES)
    print(f"\n  已更新 {len(all_prices)}/{active_total} 品种（LME_AL 另由次日 9:00 回填）")
    if failed_sources:
        print(f"  ⚠️ 失败源（留空待补抓）: {', '.join(failed_sources)}")
    print(f"  看板: https://lekelin2046.github.io/jinggong-commodity-monitor/\n")


if __name__ == "__main__":
    import argparse
    _ap = argparse.ArgumentParser(description="精工全品种每日抓取（25 项）")
    _ap.add_argument("--no-push", action="store_true",
                     help="只写表与导出 data.json，不提交推送（供 daily_all.py 编排器统一推送）")
    _args = _ap.parse_args()
    asyncio.run(main(push=not _args.no_push))
