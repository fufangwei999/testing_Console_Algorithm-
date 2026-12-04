#!/usr/bin/env bash
# ============================================================
# 后台守护启动（Linux / macOS）
# webapp 崩溃或被 kill 掉，5 秒后自动拉起；关掉终端也不影响
#
# 启动:
#   nohup ./start_bg.sh &                                 默认 8770，日志放 _logs/
#   nohup ./start_bg.sh 9000 &                            指定端口
#   nohup ./start_bg.sh --log /var/log/ai-console &       指定日志目录
#   nohup ./start_bg.sh 9000 --log /var/log/ai-console &  端口 + 日志目录
#
# 停止: ./stop.sh
# 日志: <日志目录>/error.log     服务日志与异常堆栈
#       <日志目录>/stdout.log    控制台输出
#       <日志目录>/watchdog.log  每次启停记录
# pid : _logs/watchdog.pid、_logs/webapp.pid（固定在项目目录，stop.sh 直接可用）
# ============================================================
set -u
cd "$(dirname "$0")" || exit 1

PORT=""
HOST="${AI_CONSOLE_HOST:-0.0.0.0}"
LOG_DIR="${AI_CONSOLE_LOG:-$PWD/_logs}"
PID_DIR="$PWD/_logs"          # pid 固定在项目内，停止脚本不用关心日志放哪
PY="${AI_CONSOLE_PYTHON:-python3}"
CFG="${DEPLOY_CONFIG:-$PWD/config.yaml}"

usage() {
    sed -n '3,16p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --log)      LOG_DIR="${2:?--log 需要一个目录}"; shift 2 ;;
        --log=*)    LOG_DIR="${1#*=}"; shift ;;
        --host)     HOST="${2:?--host 需要一个地址}"; shift 2 ;;
        --host=*)   HOST="${1#*=}"; shift ;;
        -h|--help)  usage; exit 0 ;;
        *)          PORT="$1"; shift ;;
    esac
done

PORT="${PORT:-${AI_CONSOLE_PORT:-8770}}"

mkdir -p "$LOG_DIR" "$PID_DIR" || exit 1
LOG_DIR="$(cd "$LOG_DIR" && pwd)"

port_busy() {
    command -v ss >/dev/null 2>&1 || return 1
    ss -ltn 2>/dev/null | grep -q ":$PORT "
}

if port_busy; then
    echo "[x] 端口 $PORT 已被占用，可能已经有实例在运行" >&2
    exit 1
fi

child=""
cleanup() {
    echo "[$(date '+%F %T')] 收到停止信号，结束子进程" >> "$LOG_DIR/watchdog.log"
    [ -n "$child" ] && kill "$child" 2>/dev/null
    rm -f "$PID_DIR/watchdog.pid" "$PID_DIR/webapp.pid"
    exit 0
}
trap cleanup TERM INT

echo $$ > "$PID_DIR/watchdog.pid"
echo "[$(date '+%F %T')] 守护启动 pid=$$ 端口=$PORT host=$HOST 日志=$LOG_DIR" \
    >> "$LOG_DIR/watchdog.log"
echo "[i] 守护 pid = $$"
echo "[i] 端口     = $PORT"
echo "[i] 监听     = $HOST"
echo "[i] 日志目录 = $LOG_DIR"
echo "[i] 停止用   = ./stop.sh"

fail=0
while true; do
    if port_busy; then
        echo "[$(date '+%F %T')] 端口 $PORT 被其它进程占用，停止守护" >> "$LOG_DIR/watchdog.log"
        break
    fi

    echo "[$(date '+%F %T')] 启动 webapp" >> "$LOG_DIR/watchdog.log"
    DEPLOY_CONFIG="$CFG" "$PY" -u webapp.py \
        --host "$HOST" --port "$PORT" \
        --log "$LOG_DIR/error.log" \
        >> "$LOG_DIR/stdout.log" 2>&1 &
    child=$!
    echo "$child" > "$PID_DIR/webapp.pid"
    wait "$child"
    rc=$?
    child=""
    rm -f "$PID_DIR/webapp.pid"

    fail=$((fail + 1))
    if [ "$fail" -ge 5 ]; then
        echo "[$(date '+%F %T')] 连续 $fail 次退出，停止重启，请检查 $LOG_DIR/error.log" \
            >> "$LOG_DIR/watchdog.log"
        break
    fi
    echo "[$(date '+%F %T')] webapp 退出 rc=$rc（第 $fail 次），5 秒后重启" >> "$LOG_DIR/watchdog.log"
    sleep 5
done

rm -f "$PID_DIR/watchdog.pid" "$PID_DIR/webapp.pid"
