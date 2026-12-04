#!/usr/bin/env bash
# ============================================================
# tunnel.sh —— 反向 SSH 隧道：把本机控制台发布到公网主机
# 适用：路由器无法做端口转发 / 运营商 CGNAT / 不想暴露本机 IP
#
# 用法:
#   ./tunnel.sh nvidia@1.2.3.4                  # 公网主机:8770 -> 本机:8770
#   ./tunnel.sh nvidia@1.2.3.4 18770 8770       # 公网主机:18770 -> 本机:8770
#   ./tunnel.sh nvidia@1.2.3.4 18770 8770 nginx # 服务端只绑 127.0.0.1，交 nginx 反代
#
# 两种模式:
#   direct（默认）: ssh -R 0.0.0.0:PORT
#       要求公网主机的 sshd 配置 GatewayPorts yes（或 clientspecified）
#   nginx        : ssh -R PORT:127.0.0.1:PORT
#       公网主机上再用 nginx 转发:
#           location / { proxy_pass http://127.0.0.1:18770; }
#
# 其他参数:
#   --once        断开后不自动重连（默认 5 秒重试，最长 30 秒退避）
#   --key PATH    指定私钥文件
#   -h | --help   显示帮助
#
# 先用 start_web 把控制台跑起来，再执行本脚本，并保持会话不退出。
# 公网访问地址: http://<公网主机>:<remote_port>/
#
# 常驻（systemd，示例）:
#   sudo tee /etc/systemd/system/aitunnel.service >/dev/null <<'EOF'
#   [Unit]
#   Description=AI console reverse tunnel
#   After=network-online.target
#   [Service]
#   User=nvidia
#   ExecStart=/home/nvidia/Documents/传输测试工具/tunnel.sh nvidia@1.2.3.4 18770 8770
#   Restart=always
#   RestartSec=5
#   [Install]
#   WantedBy=multi-user.target
#   EOF
#   sudo systemctl enable --now aitunnel
# ============================================================
set -uo pipefail

RPORT=8770
LPORT=8770
MODE="direct"
ONCE=0
KEY=""
declare -a POS=()

usage() {
  sed -n '3,30p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --once)    ONCE=1; shift ;;
    --key)     KEY="${2:-}"; [ -n "$KEY" ] || { echo "[x] --key 需要路径" >&2; exit 1; }; shift 2 ;;
    -*)        echo "[x] 未知参数: $1（--help 查看用法）" >&2; exit 1 ;;
    *)         POS+=("$1"); shift ;;
  esac
done

TARGET="${POS[0]:-}"
[ -n "${POS[1]:-}" ] && RPORT="${POS[1]}"
[ -n "${POS[2]:-}" ] && LPORT="${POS[2]}"
[ -n "${POS[3]:-}" ] && MODE="${POS[3]}"

if [ -z "$TARGET" ]; then
  echo "[x] 缺少公网主机，例如: ./tunnel.sh nvidia@1.2.3.4 18770 8770" >&2
  usage
  exit 1
fi
case "$TARGET" in
  *@*) : ;;
  *) echo "[x] 主机要带用户名，例如 nvidia@1.2.3.4（当前: $TARGET）" >&2; exit 1 ;;
esac
case "$RPORT$LPORT" in
  *[!0-9]*) echo "[x] 端口必须是数字（remote=$RPORT local=$LPORT）" >&2; exit 1 ;;
esac
case "$MODE" in
  direct|nginx) : ;;
  *) echo "[x] 第三/四参数只能直接写端口，模式只支持 direct / nginx（当前: $MODE）" >&2; exit 1 ;;
esac

command -v ssh >/dev/null 2>&1 || { echo "[x] 没装 ssh 客户端: sudo apt install openssh-client" >&2; exit 1; }
if [ -n "$KEY" ] && [ ! -f "$KEY" ]; then
  echo "[x] 私钥不存在: $KEY" >&2
  exit 1
fi

# 本机端口没在听时只是提示，不拦（可能控制台还没启动）
if command -v ss >/dev/null 2>&1 && ! ss -ltn 2>/dev/null | grep -q ":${LPORT} "; then
  echo "[!] 本机 ${LPORT} 端口当前没有监听，先启动控制台再用隧道更稳"
fi

SSH_OPTS=(
  -N -T
  -o ExitOnForwardFailure=yes
  -o ServerAliveInterval=30
  -o ServerAliveCountMax=3
  -o TCPKeepAlive=yes
)
[ -n "$KEY" ] && SSH_OPTS+=(-i "$KEY")

if [ "$MODE" = "nginx" ]; then
  FORWARD="${RPORT}:127.0.0.1:${LPORT}"
  echo "[i] 模式: nginx（公网主机只绑 127.0.0.1，需 nginx proxy_pass http://127.0.0.1:${RPORT}）"
else
  FORWARD="0.0.0.0:${RPORT}:127.0.0.1:${LPORT}"
  echo "[i] 模式: direct（公网主机 sshd 需 GatewayPorts yes）"
fi

trap 'echo; echo "[i] 已停止"; exit 0' INT TERM

n=0
while :; do
  n=$((n + 1))
  echo "[i] 第 ${n} 次连接: ${TARGET} :${RPORT} <- 127.0.0.1:${LPORT}"
  ssh "${SSH_OPTS[@]}" -R "$FORWARD" "$TARGET"
  rc=$?

  if [ "$ONCE" = "1" ]; then
    echo "[i] 隧道结束 (rc=$rc)"
    exit "$rc"
  fi

  if [ "$rc" -eq 0 ]; then
    echo "[!] 隧道被正常关闭，5 秒后重连..."
    sleep 5
  else
    wait_s=$((n * 5))
    [ "$wait_s" -gt 30 ] && wait_s=30
    echo "[!] 隧道断开 (rc=$rc)，${wait_s} 秒后重连（Ctrl-C 退出）"
    if [ "$n" -eq 3 ]; then
      echo "    一直失败多半是：公网主机没开 GatewayPorts → 改用 nginx 模式；"
      echo "    或 SSH 免密/私钥不对 → 先手工执行 ssh ${TARGET} 确认能登录。"
    fi
    sleep "$wait_s"
  fi
done
