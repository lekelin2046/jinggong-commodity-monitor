#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""为 Traesite 发布构建加密产物。

只影响「发布到 Traesite 的那份副本」：把指定看板的 data.json 加密为 data.enc，
删掉临时目录里的明文，并在页面 <head> 注入解锁门禁脚本。
仓库里的 docs/ 保持明文不动，GitHub Pages 继续直接可看。

用法：
    python tools/traesite_gate.py --docs docs --out /tmp/xxx
    python tools/traesite_gate.py --docs docs --out /tmp/xxx --boards jinggong

令牌来源：环境变量（通常由 ~/.trae-deploy.env 提供）
    TRAE_TOKEN_JINGGONG=...
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ITERATIONS = 310_000

# 每个看板：页面文件、令牌环境变量、需要加密的数据文件（页面里的文件名 -> 密文路径，相对页面目录）
BOARDS = {
    "jinggong": {
        "page": "jinggong/index.html",
        "token_env": "TRAE_TOKEN_JINGGONG",
        "files": [{"name": "data.json", "src": "data.json", "enc": "../data.enc", "match": "/data.json"}],
    },
    "mand": {
        "page": "mand/index.html",
        "token_env": "TRAE_TOKEN_MAND",
        "files": [
            {"name": "data.json", "src": "mand/data.json", "enc": "data.enc", "match": "/mand/data.json"},
            {"name": "yoy_base.json", "src": "mand/yoy_base.json", "enc": "yoy_base.enc", "match": "/mand/yoy_base.json"},
        ],
    },
    "finest": {
        "page": "finest/index.html",
        "token_env": "TRAE_TOKEN_FINEST",
        "files": [{"name": "data.json", "src": "finest/data.json", "enc": "data.enc", "match": "/finest/data.json"}],
    },
    "plastic": {
        "page": "plastic/index.html",
        "token_env": "TRAE_TOKEN_PLASTIC",
        "files": [{"name": "data.json", "src": "plastic/data.json", "enc": "data.enc", "match": "/plastic/data.json"}],
    },
    "rubber": {
        "page": "rubber/index.html",
        "token_env": "TRAE_TOKEN_RUBBER",
        # 橡胶页没有自己的数据文件，读的是 ../plastic/data.json；用橡胶令牌单独加密一份副本
        "files": [
            {"name": "plastic/data.json", "src": "plastic/data.json", "enc": "plastic-data.enc", "match": "/plastic/data.json"},
        ],
    },
}
IGNORE = shutil.ignore_patterns(
    ".DS_Store", "._*", "*.bak-*", ".nojekyll",
    # 编辑器只能对着明文 data.json 工作；Traesite 副本里该文件已被删除，
    # 页面上加载为空，此时保存会把整份数据覆盖成空。故不发布该文件。
    "editor.html",
)

# 变更记录含 3000+ 条带具体价格的 old/new，必须与看板同等级加密。
# 页面在根目录、用精工令牌解锁，不属于任何单一看板。
CHANGELOG = {
    "page": "changelog.html",
    "token_env": "TRAE_TOKEN_JINGGONG",
    "src": "changelog.json",
    "enc": "changelog.enc",
    "match": "/changelog.json",
}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def encrypt(plain: bytes, token: str) -> dict:
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITERATIONS).derive(
        token.encode()
    )
    ct = AESGCM(key).encrypt(iv, plain, None)
    return {
        "v": 1,
        "kdf": "PBKDF2-SHA256",
        "iter": ITERATIONS,
        "salt": b64(salt),
        "iv": b64(iv),
        "ct": b64(ct),
    }


GATE_JS = r"""
(function () {
  var CFG = __CFG__;
  var LS = "bd_tok_" + CFG.board;

  // 发布副本里需要隐藏的入口（例如 editor.html 不随 Traesite 发布）
  if (CFG.hide) {
    var st = document.createElement("style");
    st.textContent = CFG.hide.join(",") + "{display:none!important}";
    (document.head || document.documentElement).appendChild(st);
  }

  function b64ToBytes(s) {
    var b = atob(s), u = new Uint8Array(b.length);
    for (var i = 0; i < b.length; i++) u[i] = b.charCodeAt(i);
    return u;
  }
  function textOf(buf) { return new TextDecoder("utf-8").decode(buf); }

  async function derive(token, salt, iter) {
    var base = await crypto.subtle.importKey(
      "raw", new TextEncoder().encode(token), "PBKDF2", false, ["deriveKey"]);
    return crypto.subtle.deriveKey(
      { name: "PBKDF2", salt: salt, iterations: iter, hash: "SHA-256" },
      base, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
  }

  async function decryptUrl(url, token) {
    var r = await fetch(url, { cache: "no-store" });
    if (!r.ok) throw new Error("cipher-missing");
    var box = await r.json();
    var key = await derive(token, b64ToBytes(box.salt), box.iter);
    var plain = await crypto.subtle.decrypt(
      { name: "AES-GCM", iv: b64ToBytes(box.iv) }, key, b64ToBytes(box.ct));
    return textOf(plain);
  }

  function mount(el) {
    if (document.body) document.body.appendChild(el);
    else document.addEventListener("DOMContentLoaded", function () { document.body.appendChild(el); });
  }

  function showGate(msg) {
    var old = document.getElementById("bd-gate");
    if (old) { if (msg) old.querySelector(".bd-msg").textContent = msg; return; }
    var d = document.createElement("div");
    d.id = "bd-gate";
    d.style.cssText = "position:fixed;inset:0;z-index:99999;display:flex;align-items:center;justify-content:center;background:rgba(15,23,42,.55);backdrop-filter:blur(3px)";
    d.innerHTML =
      '<div style="width:320px;max-width:88vw;background:#fff;border-radius:14px;padding:26px 22px;box-shadow:0 12px 40px rgba(0,0,0,.25);font-family:-apple-system,PingFang SC,sans-serif">' +
      '<div style="font-size:16px;font-weight:600;color:#1e293b;margin-bottom:6px">该看板需要访问令牌</div>' +
      '<div style="font-size:12px;color:#64748b;margin-bottom:16px">输入令牌后可正常查看，本浏览器会记住</div>' +
      '<input id="bd-gate-in" type="password" placeholder="请输入访问令牌" autocomplete="off" ' +
      'style="width:100%;padding:10px 12px;border:1px solid #cbd5e1;border-radius:8px;font-size:14px;outline:none">' +
      '<button id="bd-gate-btn" style="width:100%;margin-top:12px;padding:10px;border:0;border-radius:8px;background:#2563eb;color:#fff;font-size:14px;cursor:pointer">解锁</button>' +
      '<div class="bd-msg" style="margin-top:10px;font-size:12px;color:#dc2626;min-height:16px"></div>' +
      "</div>";
    mount(d);
    var input = d.querySelector("#bd-gate-in");
    var btn = d.querySelector("#bd-gate-btn");
    var msgEl = d.querySelector(".bd-msg");
    async function submit() {
      var tok = input.value.trim();
      if (!tok) return;
      btn.disabled = true;
      msgEl.textContent = "校验中…";
      try {
        await decryptUrl(new URL(CFG.probe, document.baseURI).href, tok);
        localStorage.setItem(LS, tok);
        location.reload();
      } catch (e) {
        msgEl.textContent = "令牌无效，请重新输入";
        btn.disabled = false;
      }
    }
    btn.addEventListener("click", submit);
    input.addEventListener("keydown", function (e) { if (e.key === "Enter") submit(); });
  }

  var origFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    try {
      var url = new URL(typeof input === "string" ? input : input.url, document.baseURI);
      var path = url.pathname;
      var hit = null;
      for (var i = 0; i < CFG.map.length; i++) {
        var key = CFG.map[i][0];
        if (path.length >= key.length && path.slice(-key.length) === key) { hit = CFG.map[i]; break; }
      }
      if (hit) {
        var token = localStorage.getItem(LS);
        var locked = function () {
          return new Response('{"locked":true}', { status: 403, headers: { "Content-Type": "application/json" } });
        };
        if (!token) {
          if (CFG.prompt) showGate("");
          return Promise.resolve(locked());
        }
        return decryptUrl(new URL(hit[1], document.baseURI).href, token).then(function (text) {
          return new Response(text, { status: 200, headers: { "Content-Type": "application/json" } });
        }).catch(function () {
          localStorage.removeItem(LS);
          if (CFG.prompt) showGate("令牌已失效，请重新输入");
          return locked();
        });
      }
    } catch (e) { /* 交给原始 fetch */ }
    return origFetch(input, init);
  };
})();
"""

def inject(html: str, cfg: dict) -> str:
    snippet = "<script>" + GATE_JS.replace("__CFG__", json.dumps(cfg, ensure_ascii=False)) + "</script>"
    idx = html.find("<head>")
    if idx < 0:
        return snippet + html
    return html[: idx + len("<head>")] + snippet + html[idx + len("<head>") :]


def build(docs: Path, out: Path, boards: list[str]) -> dict:
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(docs, out, ignore=IGNORE)

    summary = {"boards": [], "files": []}

    # 总入口：锁定选中看板的所有数据请求（不弹窗，卡片显示「需令牌查看」）
    portal_map = sorted(
        ([f["match"], ""] for b in boards for f in BOARDS[b]["files"]),
        key=lambda x: -len(x[0]),
    )
    portal = out / "index.html"
    if portal.exists() and portal_map:
        cfg = {"board": "_portal", "prompt": False, "probe": "", "map": portal_map}
        portal.write_text(inject(portal.read_text(encoding="utf-8"), cfg), encoding="utf-8")

    pending_delete: set[Path] = set()

    for board in boards:
        spec = BOARDS[board]
        token = os.environ.get(spec["token_env"], "").strip()
        if not token:
            raise SystemExit(f"缺少环境变量 {spec['token_env']}，无法加密 {board}")

        page = out / spec["page"]
        if not page.exists():
            raise SystemExit(f"页面不存在：{spec['page']}")

        mapping = []
        for f in spec["files"]:
            src = docs / f["src"]
            if not src.exists():
                raise SystemExit(f"数据文件不存在：{src}")
            enc_path = page.parent / f["enc"]
            enc_path.parent.mkdir(parents=True, exist_ok=True)
            box = encrypt(src.read_bytes(), token)
            enc_path.write_text(json.dumps(box, separators=(",", ":")), encoding="utf-8")
            mapping.append([f["match"], f["enc"]])
            pending_delete.add(out / f["src"])
            summary["files"].append(os.path.relpath(enc_path.resolve(), out.resolve()))

        mapping.sort(key=lambda x: -len(x[0]))
        cfg = {
            "board": board,
            "prompt": True,
            "probe": mapping[0][1],
            "map": mapping,
        }
        if board == "jinggong":
            # 精工页有「编辑数据」按钮，指向未随 Traesite 发布的 editor.html
            cfg["hide"] = ['a[href*="editor.html"]']
        page.write_text(inject(page.read_text(encoding="utf-8"), cfg), encoding="utf-8")
        summary["boards"].append(board)

    # 变更记录：根目录页面 + 精工令牌，避免明文泄露全部历史价格
    chg_page = out / CHANGELOG["page"]
    chg_src = docs / CHANGELOG["src"]
    if chg_page.exists() and chg_src.exists():
        token = os.environ.get(CHANGELOG["token_env"], "").strip()
        if not token:
            raise SystemExit(f"缺少环境变量 {CHANGELOG['token_env']}，无法加密 {CHANGELOG['src']}")
        box = encrypt(chg_src.read_bytes(), token)
        (out / CHANGELOG["enc"]).write_text(
            json.dumps(box, separators=(",", ":")), encoding="utf-8"
        )
        cfg = {
            "board": "changelog",
            "prompt": True,
            "probe": CHANGELOG["enc"],
            "map": [[CHANGELOG["match"], CHANGELOG["enc"]]],
        }
        chg_page.write_text(inject(chg_page.read_text(encoding="utf-8"), cfg), encoding="utf-8")
        pending_delete.add(out / CHANGELOG["src"])
        summary["files"].append(CHANGELOG["enc"])

    # 最后统一删掉发布副本里的明文数据（从 docs 读，避免被前一个看板提前删掉）
    for p in pending_delete:
        if p.exists():
            p.unlink()

    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--docs", default="docs")
    ap.add_argument("--out", required=True)
    ap.add_argument("--boards", default="jinggong")
    args = ap.parse_args()

    boards = [b.strip() for b in args.boards.split(",") if b.strip()]
    unknown = [b for b in boards if b not in BOARDS]
    if unknown:
        print(f"未知看板：{unknown}", file=sys.stderr)
        return 2

    summary = build(Path(args.docs), Path(args.out), boards)
    print("加密看板：" + ", ".join(summary["boards"]))
    print("密文文件：" + ", ".join(summary["files"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
