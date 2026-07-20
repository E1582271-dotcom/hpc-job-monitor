#!/bin/bash
# ──────────────────────────────────────────────────────────────────────────────
#  setup_amgr_keychain.command
#  一次性设置：把 NUS 密码存入 macOS 钥匙串，之后 GPU 额度自动刷新，无需手动登录。
#
#  双击此文件，或在终端运行：bash scripts/setup_amgr_keychain.command
# ──────────────────────────────────────────────────────────────────────────────
set -euo pipefail

KEYCHAIN_SERVICE="vanda-amgr"
SSH_HOST="vanda"

echo ""
echo "╔══════════════════════════════════════╗"
echo "║  Vanda GPU 额度自动登录 — 一次性设置  ║"
echo "╚══════════════════════════════════════╝"
echo ""
echo "此脚本将把 NUS 密码存入 macOS 钥匙串（Keychain）。"
echo "密码加密保存，不会以明文出现在任何文件里。"
echo ""

# ── 1. 提示输入密码 ──────────────────────────────────────────────────────────
printf "请输入 NUS 密码（与 NUS 学生系统 / NUS Email 相同）："
read -rs NUS_PASSWORD
echo ""   # newline after hidden input

if [ -z "$NUS_PASSWORD" ]; then
    echo "✗ 密码不能为空，已取消。"
    exit 1
fi

# ── 2. 存入 macOS Keychain ───────────────────────────────────────────────────
security add-generic-password \
    -s "$KEYCHAIN_SERVICE" \
    -a "$SSH_HOST" \
    -w "$NUS_PASSWORD" \
    -U   # -U = update if already exists
echo "✓ 密码已存入钥匙串（服务名：${KEYCHAIN_SERVICE}，账户：${SSH_HOST}）"

# ── 3. 立即在 Vanda 上做一次登录，验证密码正确 ───────────────────────────────
echo ""
echo "正在测试：SSH 连接 + amgr login …"

RESULT=$(ssh \
    -o BatchMode=yes \
    -o ConnectTimeout=8 \
    -o ServerAliveInterval=5 \
    -o ServerAliveCountMax=1 \
    "$SSH_HOST" \
    "amgr login -p $(printf '%q' "$NUS_PASSWORD") 2>&1 || true")

if echo "$RESULT" | grep -qi "error\|invalid\|fail\|incorrect"; then
    echo ""
    echo "✗ 登录失败，密码可能不正确。请检查后重新运行此脚本。"
    echo "  amgr 输出：$RESULT"
    # 清除刚才存的密码
    security delete-generic-password -s "$KEYCHAIN_SERVICE" -a "$SSH_HOST" 2>/dev/null || true
    exit 1
fi

echo "✓ amgr login 成功，token 已更新"

# ── 4. 验证余额查询 ───────────────────────────────────────────────────────────
BALANCE=$(ssh \
    -o BatchMode=yes \
    -o ConnectTimeout=8 \
    -o ServerAliveInterval=5 \
    -o ServerAliveCountMax=1 \
    "$SSH_HOST" \
    "amgr checkbalance user -n \$USER 2>&1")

echo ""
echo "当前 GPU 额度信息："
echo "$BALANCE"

# ── 5. 完成 ──────────────────────────────────────────────────────────────────
echo ""
echo "════════════════════════════════════════"
echo " 设置完成！"
echo " 以后无需手动 amgr login，监控会自动处理。"
echo " 下次打开 index.html 即可看到 GPU 额度余额。"
echo "════════════════════════════════════════"
echo ""
