#!/bin/bash
# -*- coding: utf-8 -*-
# publish_traesite.sh — 把 docs/ 发布到 Traesite 静态站点（精工大宗价格看板）
#
# 用途
# ----
# 每日抓取流程（daily_all.py）跑完并推 GitHub 之后，再调用本脚本把同一份
# docs/ 发布到 Traesite，形成「双通道」：GitHub Pages 保持不动作为兜底，
# Traesite 作为对外分享入口。
#
# 退出码
# ------
#   0  发布成功
#   1  发布失败（已写日志 + 系统通知）
#   2  跳过：未配置环境变量或 Trae 登录令牌已过期（不算错误，不通知）
#
# 环境变量
# --------
# 部署命令依赖 Trae 运行时上下文。从 Trae 会话里调用时变量天然存在；
# 从 launchd / 终端调用时，需要 $HOME/.trae-deploy.env 提供：
#   TRAE_PROJECT_ID / TRAE_CHAT_SESSION_ID / TRAE_JWT_TOKEN_PATH
#   TRAE_LANE / TRAE_REGION / TRAE_BRAND_NAME
# 其中 TRAE_JWT_TOKEN_PATH 指向 Trae 客户端维护的登录令牌文件（约 7 天轮换），
# 令牌过期后本脚本会主动跳过，不会影响抓取和 GitHub 推送。
#
# 用法
# ----
#   ./publish_traesite.sh              # 正常发布
#   ./publish_traesite.sh --dry-run    # 只检查环境与文件，不真正上传

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SITE_ID="${TRAESITE_SITE_ID:-37m82848p1stvrqhg7i}"
APP_TAGS="123,134,234"          # 生产力工具 / 商业电商 / 金融
LOG_DIR="$ROOT/logs"
LOG_FILE="$LOG_DIR/traesite_publish.log"
ENV_FILE="$HOME/.trae-deploy.env"
MAX_ATTEMPTS=2                  # 平台审核偶发 invalid connection，重试一次
DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1

mkdir -p "$LOG_DIR"

log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG_FILE"
}

notify() {
    # macOS 系统通知（launchd 下也可用）
    /usr/bin/osascript -e "display notification \"$1\" with title \"看板发布失败\" sound name \"Basso\"" \
        >/dev/null 2>&1 || true
}

# ---------- 1. 补齐 Trae 运行时变量 ----------
if [[ ( -z "${TRAE_PROJECT_ID:-}" || -z "${TRAE_JWT_TOKEN_PATH:-}" ) && -f "$ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    set -a; . "$ENV_FILE"; set +a
fi

# 门禁相关变量必须始终生效（无论是否已在 Trae 会话内），否则会静默退回明文发布
if [[ -f "$ENV_FILE" ]]; then
    eval "$(grep -E '^export TRAE_(GATE_ENABLED|GATE_BOARDS|TOKEN_[A-Z]+)=' "$ENV_FILE")"
fi

if [[ -z "${TRAE_PROJECT_ID:-}" || -z "${TRAE_JWT_TOKEN_PATH:-}" ]]; then
    log "跳过：未找到 TRAE_PROJECT_ID / TRAE_JWT_TOKEN_PATH（需 ${ENV_FILE}）"
    exit 2
fi

# ---------- 2. 令牌有效期检查 ----------
token_state="$(python3 - "$TRAE_JWT_TOKEN_PATH" <<'PY'
import base64, json, sys, time
try:
    raw = open(sys.argv[1], "rb").read()
except Exception:
    print("missing"); raise SystemExit(0)
tokens = []
try:
    doc = json.loads(raw)
    stack = [doc]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for v in cur.values():
                if isinstance(v, str) and v.count(".") == 2:
                    tokens.append(v)
                else:
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
except Exception:
    s = raw.decode("utf-8", "ignore").strip()
    if s.count(".") == 2:
        tokens.append(s)
for t in tokens:
    try:
        payload = t.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        if exp:
            left = int(exp - time.time())
            print("ok" if left > 86400 else ("expiring:%dh" % (left // 3600) if left > 0 else "expired"))
            raise SystemExit(0)
    except SystemExit:
        raise
    except Exception:
        pass
print("unknown")
PY
)"

case "$token_state" in
    ok) ;;
    expiring:*)
        log "警告：Trae 令牌即将过期（剩余 ${token_state#expiring:}），本次仍尝试发布" ;;
    expired|missing)
        log "跳过：Trae 登录令牌${token_state/expired/已过期}（打开一次 Trae 即可续期）"
        exit 2 ;;
    *)
        log "警告：无法解析 Trae 令牌有效期，继续尝试" ;;
esac

# ---------- 3. 定位部署 CLI ----------
CLI="$(ls -d "$HOME"/.trae-cn/plugins/trae-remote-official/deployment/*/skills/deployment/scripts/trae-deploy 2>/dev/null \
       | sort -V | tail -1)"
if [[ ! -x "$CLI" && ! -f "$CLI" ]]; then
    log "失败：未找到 trae-deploy CLI（部署插件可能未安装）"
    notify "未找到部署插件 CLI"
    exit 1
fi

# ---------- 4. 准备静态源 ----------
TMPROOT="${TMPDIR:-/tmp}"
SRC_DIR="$(mktemp -d "${TMPROOT%/}/trae-deploy.XXXXXX")"
cleanup() { rm -rf "$SRC_DIR"; }
trap cleanup EXIT

PY_BIN="$ROOT/.venv/bin/python"
[[ -x "$PY_BIN" ]] || PY_BIN="/Users/siqi/.workbuddy/binaries/python/envs/jinggong/bin/python"

if [[ "${TRAE_GATE_ENABLED:-0}" == "1" ]]; then
    # 加密发布：看板数据加密为 data.enc + 注入解锁门禁；仓库 docs/ 仍为明文，GitHub Pages 不受影响
    log "加密模式：看板 ${TRAE_GATE_BOARDS:-jinggong}"
    if ! "$PY_BIN" "$ROOT/tools/traesite_gate.py" \
            --docs "$ROOT/docs" --out "$SRC_DIR/public" \
            --boards "${TRAE_GATE_BOARDS:-jinggong}" >>"$LOG_FILE" 2>&1; then
        log "失败：加密构建出错（详见 $LOG_FILE）"
        notify "加密构建失败，本次未发布"
        exit 1
    fi
else
    mkdir -p "$SRC_DIR/public"
    if ! rsync -a \
            --exclude='.DS_Store' --exclude='._*' \
            --exclude='.nojekyll' --exclude='*.bak-*' \
            --exclude='editor.html' \
            "$ROOT/docs/" "$SRC_DIR/public/"; then
        log "失败：复制 docs/ 出错"
        notify "复制 docs/ 失败"
        exit 1
    fi
fi

file_count=$(find "$SRC_DIR/public" -type f | wc -l | tr -d ' ')
total_bytes=$(find "$SRC_DIR/public" -type f -exec stat -f%z {} + | awk '{s+=$1} END {print s+0}')
if [[ ! -s "$SRC_DIR/public/index.html" ]]; then
    log "失败：public/index.html 缺失或为空"
    notify "docs/index.html 缺失"
    exit 1
fi
log "待发布：${file_count} 个文件，${total_bytes} 字节"

printf '{}' > "$SRC_DIR/execution-config.json"

if [[ "$DRY_RUN" == "1" ]]; then
    log "dry-run：环境与文件检查通过，未上传"
    exit 0
fi

# ---------- 5. 创建部署并等待终态 ----------
attempt=0
deployment_id=""
while (( attempt < MAX_ATTEMPTS )); do
    attempt=$((attempt + 1))
    log "第 ${attempt}/${MAX_ATTEMPTS} 次发布…"

    create_out="$(sh "$CLI" deployments create \
        --site-id "$SITE_ID" \
        --title "精工大宗价格看板 $(date '+%Y-%m-%d') 每日更新" \
        --description "源: $ROOT/docs/；每日定时抓取后的看板数据发布；含精工总看板与曼德/泛亚/塑料/橡胶子看板。" \
        --type static-web \
        --source-dir "$SRC_DIR" \
        --execution-config "$SRC_DIR/execution-config.json" \
        --app-tags "$APP_TAGS" 2>>"$LOG_FILE")"

    deployment_id="$(printf '%s' "$create_out" | python3 -c 'import json,sys;print((json.load(sys.stdin).get("data") or {}).get("deployment_id",""))' 2>/dev/null)"
    if [[ -z "$deployment_id" ]]; then
        log "创建失败：$(printf '%s' "$create_out" | tail -c 300)"
        continue
    fi

    wait_out="$(sh "$CLI" deployments wait --deployment-id "$deployment_id" --timeout-seconds 300 2>>"$LOG_FILE")"
    if printf '%s' "$wait_out" | grep -q '"status":9'; then
        log "发布成功：deployment_id=${deployment_id}"
        exit 0
    fi
    log "部署未成功（${deployment_id}）：$(printf '%s' "$wait_out" | tail -c 300)"
done

log "发布失败：已重试 ${MAX_ATTEMPTS} 次"
notify "当日看板未发布成功，详见 logs/traesite_publish.log"
exit 1
