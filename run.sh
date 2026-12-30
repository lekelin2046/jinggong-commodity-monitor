#!/bin/bash
# run.sh — 定时任务统一入口（launchd 的 com.jinggong.daily / com.jinggong.tungsten 调用本脚本）
#
# 用法
# ----
#   bash run.sh daily              # 17:00 主流程：五板块抓取 → 统一推送 → 发布 Traesite
#   bash run.sh daily --check      # 补差模式：只补当日不完整的板块
#   bash run.sh daily --dry-run    # 只列出步骤，不实跑（验证用）
#   bash run.sh check              # 等价于 daily --check
#   bash run.sh tungsten           # 21:00 钨粉：取官方报价表图存证并打印，不写表
#   bash run.sh am                 # 09:00 亚洲金属网：登录保鲜 + 上一交易日缺口回填
#
# 背景
# ----
# 2026-11-28：原 run.sh 已不存在（launchd 每个工作日 17:00 都报 No such file），
# 且 _legacy/run.sh 属旧的 fill_and_verify.py 时代，与现行 daily_all.py 编排不匹配。
# 本脚本按现行架构重写：只做「调起 daily_all.py / 钨粉存证」两件事，
# 抓取、校验、推送、发布全部由 daily_all.py 自己负责。

set -uo pipefail

VENV_PYTHON="/Users/siqi/.workbuddy/binaries/python/envs/jinggong/bin/python3"
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 国内大宗商品站点直连，避免系统代理干扰
export NO_PROXY="51bxg.com,sci99.com,chinatungsten.com,steelcn.cn,zgw.com,ccmn.cn,cnfeol.com,ctia.com.cn,100ppi.com,mysteel.com,cls.cn,smm.cn,qqthj.com,asianmetal.cn,www.asianmetal.cn,user.smm.cn,hq.smm.cn,${NO_PROXY:-}"
export no_proxy="$NO_PROXY"

# 子进程环境：NODE_OPTIONS 残留会导致 Playwright 启动失败
unset NODE_OPTIONS

cd "$PROJECT_DIR" || exit 1
export PYTHONPATH="$PROJECT_DIR"

if [[ ! -x "$VENV_PYTHON" ]]; then
    echo "[run.sh] 找不到虚拟环境 Python: $VENV_PYTHON" >&2
    exit 1
fi

SUBCMD="${1:-daily}"
shift || true

case "$SUBCMD" in
    daily)
        export JINGGONG_RUN_MODE=daily
        exec "$VENV_PYTHON" daily_all.py "$@"
        ;;
    check)
        export JINGGONG_RUN_MODE=daily
        exec "$VENV_PYTHON" daily_all.py --check "$@"
        ;;
    tungsten)
        # 官方报价表图片存证 + 打印图内数值；写入需人工视觉确认后执行
        # refetch_tungsten_fill.py --date <日期> --price <价格>
        exec "$VENV_PYTHON" refetch_tungsten_fill.py --date "$(date +%F)" --dry
        ;;
    am)
        # 09:00 亚洲金属网：先用账号登录并落盘 cookies（此时账号通常不在线），
        # 再只回填上一交易日仍为空的镁锭/稀土格子
        exec "$VENV_PYTHON" tools/am_morning.py
        ;;
    *)
        echo "未知子命令: $SUBCMD" >&2
        echo "用法: bash run.sh [daily|check|tungsten|am]" >&2
        exit 1
        ;;
esac
