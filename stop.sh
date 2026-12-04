#!/usr/bin/env bash
# ============================================================
# 停止 start_bg.sh 起的守护进程和 webapp
#
# 用法: ./stop.sh
#
# 先给守护发 TERM（它会自己带走子进程），等 5 秒还没退再强杀；
# 最后按 webapp.pid 兜底，避免守护被 kill -9 后留下孤儿进程。
# ============================================================
set -u
cd "$(dirname "$0")" || exit 1

PID_DIR="$PWD/_logs"
WD_PID="$PID_DIR/watchdog.pid"
APP_PID="$PID_DIR/webapp.pid"

alive() {
    [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null
}

stopped=0

# ---- 1. 守护进程 ----
if [ -f "$WD_PID" ]; then
    pid="$(cat "$WD_PID" 2>/dev/null || true)"
    if alive "$pid"; then
        echo "[i] 停止守护进程 $pid ..."
        kill "$pid" 2>/dev/null || true
        for _ in $(seq 1 20); do
            alive "$pid" || break
            sleep 0.25
        done
        if alive "$pid"; then
            echo "[!] 5 秒未退出，强制结束"
            kill -9 "$pid" 2>/dev/null || true
        fi
        stopped=1
        echo "[i] 守护已停止"
    else
        echo "[i] 守护进程不在运行（残留 pid=$pid）"
    fi
    rm -f "$WD_PID"
else
    echo "[i] 没找到 $WD_PID，可能没在运行"
fi

# ---- 2. webapp 兜底（守护被强杀时子进程会变孤儿）----
if [ -f "$APP_PID" ]; then
    pid="$(cat "$APP_PID" 2>/dev/null || true)"
    if alive "$pid"; then
        echo "[i] 结束残留的 webapp $pid"
        kill "$pid" 2>/dev/null || true
        sleep 1
        alive "$pid" && kill -9 "$pid" 2>/dev/null || true
        stopped=1
    fi
    rm -f "$APP_PID"
fi

# ---- 3. 按命令行兜底（pid 文件丢了或被覆盖的情况）----
if command -v pgrep >/dev/null 2>&1; then
    for pat in "webapp.py --host .*--port" "start_bg\.sh"; do
        pids="$(pgrep -f "$pat" 2>/dev/null || true)"
        [ -n "$pids" ] || continue
        echo "[i] 清理残留进程（$pat）: $pids"
        # shellcheck disable=SC2086
        kill $pids 2>/dev/null || true
        sleep 1
        # shellcheck disable=SC2086
        kill -9 $pids 2>/dev/null || true
        stopped=1
    done
fi

if [ "$stopped" -eq 1 ]; then
    echo "[i] 已停止"
else
    echo "[i] 当前没有在运行的服务"
fi
