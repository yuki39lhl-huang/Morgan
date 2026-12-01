#!/bin/bash
# 启动缺少的 Morgan 服务。--restart 可重启本机已核验的服务。
set -u

KJ_PATH="$(readlink -f -- "${BASH_SOURCE[0]}")" || exit 1
ROOT_DIR="${KJ_PATH%/*}"
SCRIPT_DIR="$ROOT_DIR/workspace/scripts"
LOG_DIR="$ROOT_DIR/logs"
RUN_DIR="$LOG_DIR/run"
SYSTEM_NODE=/usr/bin/node
OPENCLAW_ENTRY=/usr/bin/openclaw
GATEWAY_PORT="${OPENCLAW_GATEWAY_PORT:-18789}"
DASHBOARD_PORT=18652
CLASH_PORT=7890
CLASH_PROXY_URL="http://127.0.0.1:$CLASH_PORT"
MONITOR_PID_FILE=/tmp/crypto_monitor.pid
GATEWAY_PID_FILE=/tmp/openclaw_gateway.pid
MONITOR_LOCK="$LOG_DIR/trading/monitor.instance.lock"
DIRECT_ENV=(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY)
MORGAN_ENV=(env -u all_proxy -u ALL_PROXY
    "http_proxy=$CLASH_PROXY_URL" "https_proxy=$CLASH_PROXY_URL"
    "HTTP_PROXY=$CLASH_PROXY_URL" "HTTPS_PROXY=$CLASH_PROXY_URL"
    no_proxy=localhost,127.0.0.1,::1 NO_PROXY=localhost,127.0.0.1,::1)
FAILURES=()
SERVICE_PID=
SERVICE_STARTED=false

fail() {
    printf '失败 · %s\n' "$*" >&2
    FAILURES+=("$*")
}

matches_service() {
    local service=$1 pid=$2 cwd
    local -a args=()
    [[ "$pid" =~ ^[1-9][0-9]*$ && -O "/proc/$pid" ]] || return 1
    mapfile -d '' -t args < "/proc/$pid/cmdline" 2>/dev/null || return 1
    (( ${#args[@]} )) || return 1
    case "$service" in
        mihomo)
            [[ "${args[0]}" == "$SCRIPT_DIR/mihomo" && "${args[4]:-}" == "$SCRIPT_DIR/clash-config.yaml" ]]
            ;;
        gateway)
            [[ "${args[0]}" == openclaw-gateway || (
                "${args[0]}" == "$SYSTEM_NODE" && "${args[1]:-}" == "$OPENCLAW_ENTRY"
                && "${args[2]:-}" == gateway ) ]]
            ;;
        *.py)
            [[ "${args[0]##*/}" =~ ^python3([.][0-9]+)?$ ]] || return 1
            case "$service" in
                jin10_collector.py|news_entry_shadow.py|news_digest.py|mainnet_rsi_shadow.py|mainnet_account_reader.py)
                    [[ "${args[2]:-}" == --watch ]] || return 1 ;;
            esac
            [[ "${args[1]:-}" == "$SCRIPT_DIR/$service" ]] && return 0
            [[ "${args[1]:-}" == "$service" || "${args[1]:-}" == "./$service" ]] || return 1
            cwd=$(readlink -f -- "/proc/$pid/cwd") || return 1
            [[ "$cwd" == "$SCRIPT_DIR" ]]
            ;;
    esac
}

gateway_process_start() {
    local pid=$1 stat
    local -a fields=()
    [[ "$pid" =~ ^[1-9][0-9]*$ && -O "/proc/$pid" ]] || return 1
    { IFS= read -r stat < "/proc/$pid/stat"; } 2>/dev/null || return 1
    read -r -a fields <<< "${stat##*) }"
    [[ ${fields[0]:-} != Z && ${fields[19]:-} =~ ^[0-9]+$ ]] || return 1
    printf '%s\n' "${fields[19]}"
}

tracked_gateway_pid() {
    local pid started
    { read -r pid started < "$GATEWAY_PID_FILE"; } 2>/dev/null || return 1
    [[ -n "$started" && "$(gateway_process_start "$pid")" == "$started" ]] || return 1
    printf '%s\n' "$pid"
}

service_pids() {
    local service=$1 pid tracked= pattern="$1"
    if [[ "$service" == gateway ]]; then
        pattern='openclaw-gateway|/usr/bin/openclaw gateway'
        # OpenClaw uses the generic process title "openclaw" while loading plugins.
        if tracked=$(tracked_gateway_pid); then printf '%s\n' "$tracked"; fi
    fi
    while IFS= read -r pid; do
        if [[ "$pid" != "$tracked" ]] && matches_service "$service" "$pid"; then
            printf '%s\n' "$pid"
        fi
    done < <(pgrep -f -- "$pattern")
}

stop_service() {
    local service=$1 pid tracked
    local -a pids=()
    mapfile -t pids < <(service_pids "$service")
    (( ${#pids[@]} )) || return 0
    if [[ "$service" == gateway ]]; then
        tracked=$(tracked_gateway_pid) || return 1
        [[ "${#pids[@]}" -eq 1 && "${pids[0]}" == "$tracked" ]] || return 1
    fi
    for pid in "${pids[@]}"; do
        if [[ "$service" == gateway ]]; then
            [[ "$(tracked_gateway_pid)" == "$pid" ]] && kill -TERM "$pid" || return 1
        elif matches_service "$service" "$pid"; then
            kill -TERM "$pid" || return 1
        fi
    done
    local attempt
    for ((attempt=0; attempt<10; attempt++)); do
        [[ -z "$(service_pids "$service")" ]] && return 0
        sleep 1
    done
    return 1
}

ensure_service() {
    local service=$1 output=$2
    local -a pids=()
    shift 2
    SERVICE_PID=
    SERVICE_STARTED=false
    mapfile -t pids < <(service_pids "$service")
    if (( ${#pids[@]} > 1 )); then
        fail "$service 存在多个实例（${pids[*]}）"
        return 1
    fi
    if (( ${#pids[@]} == 1 )); then
        SERVICE_PID=${pids[0]}
        printf '运行中 · %s（PID %s）\n' "$service" "$SERVICE_PID"
        return 0
    fi
    if [[ "$service" == *.py && ! -f "$SCRIPT_DIR/$service" ]]; then
        fail "$service 文件缺失"
        return 1
    fi
    # 后台服务不继承 kj 的启动锁。
    nohup "$@" >> "$output" 2>&1 </dev/null 9>&- &
    SERVICE_PID=$!
    SERVICE_STARTED=true
    sleep 1
    if ! kill -0 "$SERVICE_PID" 2>/dev/null; then
        mapfile -t pids < <(service_pids "$service")
        if (( ${#pids[@]} != 1 )); then
            fail "$service 启动后退出，日志 $output"
            return 1
        fi
        SERVICE_PID=${pids[0]}
        SERVICE_STARTED=false
    fi
    printf '已拉起 · %s（PID %s）\n' "$service" "$SERVICE_PID"
}

python_service() {
    local service=$1 output=$2
    shift 2
    ensure_service "$service" "$output" "${MORGAN_ENV[@]}" python3 "$SCRIPT_DIR/$service" "$@"
}

wait_for() {
    local attempts=$1
    shift
    local i
    for ((i=0; i<attempts; i++)); do
        "$@" && return 0
        sleep 1
    done
    return 1
}

tcp_open() {
    timeout 1 bash -c 'exec 3<>"/dev/tcp/127.0.0.1/$1"' -- "$1" 2>/dev/null
}

http_200() {
    [[ "$(curl --noproxy '*' --silent --max-time 2 --output /dev/null --write-out '%{http_code}' "$1")" == 200 ]]
}

validate_gateway() {
    [[ -x "$SYSTEM_NODE" && -f "$OPENCLAW_ENTRY" ]] &&
        python3 "$SCRIPT_DIR/render_gateway_config.py" --check > "$RUN_DIR/gateway-config.log" 2>&1
}

monitor_has_lock() {
    local status
    [[ -f "$MONITOR_LOCK" ]] || return 1
    flock -n -E 75 "$MONITOR_LOCK" true 2>/dev/null
    status=$?
    [[ "$status" -eq 75 ]]
}

gateway_ready() {
    curl --noproxy '*' --silent --fail --max-time 2 "http://127.0.0.1:$GATEWAY_PORT/readyz" |
        grep -qE '"ready"[[:space:]]*:[[:space:]]*true' &&
        [[ -n "$(service_pids gateway)" ]]
}

start_gateway() {
    local retry_on_stale_lock=${1:-true} started attempt log_offset=0 lock_pid
    local gateway_log="$RUN_DIR/gateway.log"
    if [[ -z "$(service_pids gateway)" ]]; then
        if tcp_open "$GATEWAY_PORT"; then
            fail "Gateway 端口 $GATEWAY_PORT 已有监听，日志 $RUN_DIR/gateway.log"
            return
        fi
        if ! validate_gateway ||
           ! python3 "$SCRIPT_DIR/render_gateway_config.py" >> "$RUN_DIR/gateway-config.log" 2>&1; then
            fail "Gateway 配置检查或渲染失败，日志 $RUN_DIR/gateway-config.log"
            return
        fi
    fi
    if [[ -f "$gateway_log" ]]; then
        log_offset=$(stat -c %s -- "$gateway_log") || log_offset=0
    fi
    if ensure_service gateway "$gateway_log" "${DIRECT_ENV[@]}" 'NO_PROXY=*' 'no_proxy=*' \
        setsid "$SYSTEM_NODE" "$OPENCLAW_ENTRY" gateway --port "$GATEWAY_PORT"; then
        if [[ "$SERVICE_STARTED" == true ]]; then
            if ! started=$(gateway_process_start "$SERVICE_PID"); then
                fail "Gateway 进程已退出，日志 $RUN_DIR/gateway.log"
                return
            fi
            if ! printf '%s %s\n' "$SERVICE_PID" "$started" > "$GATEWAY_PID_FILE"; then
                fail "无法写入 Gateway PID 文件 $GATEWAY_PID_FILE"
                return
            fi
        fi
        for ((attempt=0; attempt<240; attempt++)); do
            if gateway_ready; then
                printf '就绪 · Gateway（/readyz）\n'
                return
            fi
            if [[ -z "$(service_pids gateway)" ]]; then
                if [[ "$retry_on_stale_lock" == true && "$SERVICE_STARTED" == true ]]; then
                    lock_pid=$(tail -c "+$((log_offset + 1))" "$gateway_log" |
                        sed -nE 's/.*Gateway failed to start: gateway already running \(pid ([1-9][0-9]*)\); lock timeout.*/\1/p' |
                        tail -n 1)
                    if [[ -n "$lock_pid" && ! -e "/proc/$lock_pid" ]] &&
                       ! kill -0 "$lock_pid" 2>/dev/null && ! tcp_open "$GATEWAY_PORT"; then
                        printf '重试 · Gateway 上次启动报告的锁 PID %s 已退出\n' "$lock_pid"
                        start_gateway false
                        return
                    fi
                fi
                fail "Gateway 进程已退出，日志 $gateway_log"
                return
            fi
            sleep 1
        done
        if http_200 "http://127.0.0.1:$GATEWAY_PORT/healthz"; then
            fail "Gateway 已响应，消息渠道尚未就绪，日志 $RUN_DIR/gateway.log"
        else
            fail "Gateway 进程仍在，HTTP 探针超时，日志 $RUN_DIR/gateway.log"
        fi
    fi
}

main() {
    local restart=false gateway_only=false service command clash_available=true
    if [[ "${1:-}" == --help && $# -eq 1 ]]; then
        printf '用法：%s [--restart | --gateway-only]\n默认只补启动缺少的服务。\n' "$0"
        return 0
    elif [[ "${1:-}" == --restart && $# -eq 1 ]]; then
        restart=true
    elif [[ "${1:-}" == --gateway-only && $# -eq 1 ]]; then
        gateway_only=true
    elif (( $# )); then
        printf '未知参数，请用 --help 查看用法。\n' >&2
        return 2
    fi
    if [[ ! "$GATEWAY_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || (( GATEWAY_PORT > 65535 )); then
        printf '无效的 Gateway 端口。\n' >&2
        return 2
    fi
    for command in flock pgrep python3 curl timeout nohup setsid; do
        command -v "$command" >/dev/null || { printf '缺少命令 %s\n' "$command" >&2; return 1; }
    done
    mkdir -p "$RUN_DIR" "$LOG_DIR"/{trading,watchdog,news,clash,alerts,gateway,dashboard}/archive || return 1
    exec 9>"$RUN_DIR/kj.lock" || return 1
    if ! flock -n 9; then
        printf 'kj.sh 已在执行。\n' >&2
        return 1
    fi
    cd "$SCRIPT_DIR" || return 1
    export NODE_COMPILE_CACHE=/var/tmp/openclaw-compile-cache OPENCLAW_NO_RESPAWN=1
    mkdir -p "$NODE_COMPILE_CACHE" /tmp/openclaw || return 1

    if [[ "$gateway_only" == true ]]; then
        start_gateway
        (( ${#FAILURES[@]} == 0 ))
        return
    fi

    if [[ "$restart" == true ]]; then
        if [[ ! -s "$SCRIPT_DIR/mihomo" || ! -s "$SCRIPT_DIR/clash-config.yaml" ]]; then
            printf 'Clash 程序或配置缺失，服务未停止。\n' >&2
            return 1
        fi
        if ! validate_gateway; then
            printf 'Gateway 预检失败，服务未停止。日志 %s/gateway-config.log\n' "$RUN_DIR" >&2
            return 1
        fi
        stop_service mihomo || fail "Clash 未能停止"
    fi

    local refresh_nodes=false
    if [[ ! -s "$SCRIPT_DIR/mihomo" || ! -s "$SCRIPT_DIR/clash-config.yaml" ]] ||
       ! { [[ -x "$SCRIPT_DIR/mihomo" ]] || chmod +x -- "$SCRIPT_DIR/mihomo"; }; then
        clash_available=false
        fail "Clash 程序或配置不可用"
    elif [[ -z "$(service_pids mihomo)" ]]; then
        refresh_nodes=true
        if [[ ! -s "$SCRIPT_DIR/sub-nodes.yaml" ]]; then
            timeout 30 python3 "$SCRIPT_DIR/update_clash_nodes.py" >> "$RUN_DIR/clash-nodes.log" 2>&1
            refresh_nodes=false
        fi
        local clash_log="$LOG_DIR/clash/clash.log" size=0
        if [[ -f "$clash_log" ]]; then size=$(stat -c %s -- "$clash_log" 2>/dev/null || printf 0); fi
        if (( size > 5242880 )); then
            mv -- "$clash_log" "$LOG_DIR/clash/archive/clash_$(date '+%Y-%m-%d_%H-%M-%S').log"
        fi
    fi
    if [[ "$clash_available" == true ]] &&
        ensure_service mihomo "$LOG_DIR/clash/clash.log" "${DIRECT_ENV[@]}" \
        "$SCRIPT_DIR/mihomo" -d "$SCRIPT_DIR" -f "$SCRIPT_DIR/clash-config.yaml" &&
        wait_for 12 tcp_open "$CLASH_PORT"; then
        if [[ "$restart" == true ]]; then
            # 先停看门狗，避免它在交易监控交接期间补拉旧实例。
            if stop_service crypto_monitor_watchdog.py; then
                stop_service crypto_signal_monitor.py || fail "交易监控未能停止"
            else
                fail "看门狗未能停止，保留当前交易监控"
            fi
        fi
        if python_service crypto_signal_monitor.py "$RUN_DIR/monitor-startup.log"; then
            printf '%s\n' "$SERVICE_PID" > "$MONITOR_PID_FILE"
            wait_for 15 monitor_has_lock || fail "交易监控单实例锁未确认，日志 $RUN_DIR/monitor-startup.log"
        fi
        python_service crypto_monitor_watchdog.py "$RUN_DIR/watchdog-startup.log"
        if [[ "$refresh_nodes" == true && -n "$(find "$SCRIPT_DIR/sub-nodes.yaml" -mmin +1440 -print 2>/dev/null)" ]]; then
            # 更新订阅有超时，放在监控恢复之后。
            nohup timeout 30 python3 "$SCRIPT_DIR/update_clash_nodes.py" >> "$RUN_DIR/clash-nodes.log" 2>&1 </dev/null 9>&- &
        fi
        # 每次执行至多一次公开探测，避免在币安限流时反复请求。
        if [[ "$(curl --noproxy '' --proxy "$CLASH_PROXY_URL" --silent --max-time 5 \
            --output /dev/null --write-out '%{http_code}' https://testnet.binancefuture.com/fapi/v1/ping)" != 200 ]]; then
            fail "Clash 已监听，但币安测试网探测未返回 HTTP 200"
        fi
        if [[ "$restart" == true ]]; then
            for service in news_entry_shadow.py jin10_collector.py news_digest.py news_fetcher_daemon.py mainnet_rsi_shadow.py mainnet_account_reader.py \
                reminder_scheduler.py weekly_scheduler.py; do
                stop_service "$service" || fail "$service 未能停止"
            done
        fi
        python_service news_fetcher_daemon.py "$RUN_DIR/news-fetcher-startup.log"
        if python_service jin10_collector.py "$LOG_DIR/news/jin10_collector.log" --watch; then
            printf '%s\n' "$SERVICE_PID" > "$LOG_DIR/news/jin10_collector.pid"
        fi
        if python_service news_entry_shadow.py "$LOG_DIR/news/news_entry_shadow.log" --watch; then
            printf '%s\n' "$SERVICE_PID" > "$LOG_DIR/news/news_entry_shadow.pid"
        fi
        if python_service news_digest.py "$LOG_DIR/dashboard/news_digest.log" --watch; then
            printf '%s\n' "$SERVICE_PID" > "$LOG_DIR/dashboard/news_digest.pid"
        fi
        python_service mainnet_rsi_shadow.py "$RUN_DIR/mainnet-rsi-shadow.log" --watch
        python_service mainnet_account_reader.py "$RUN_DIR/mainnet-account.log" --watch
        python_service reminder_scheduler.py "$RUN_DIR/reminder-startup.log"
        python_service weekly_scheduler.py "$RUN_DIR/weekly-startup.log"
    else
        fail "Clash 未就绪，依赖代理的服务等待下次启动"
    fi

    if [[ "$restart" == true ]]; then
        stop_service trading_dashboard.py || fail "交易看板未能停止"
    fi
    if python_service trading_dashboard.py "$LOG_DIR/dashboard/dashboard.log"; then
        if wait_for 10 http_200 "http://127.0.0.1:$DASHBOARD_PORT/"; then
            printf '%s\n' "$SERVICE_PID" > "$LOG_DIR/dashboard/dashboard.pid"
            printf '就绪 · 交易看板（127.0.0.1:%s）\n' "$DASHBOARD_PORT"
        else
            fail "看板 HTTP 未就绪，日志 $LOG_DIR/dashboard/dashboard.log"
        fi
    fi
    if [[ "$restart" == true ]]; then
        stop_service gateway || fail "Gateway 未能停止，保留现有进程"
    fi
    start_gateway

    if (( ${#FAILURES[@]} )); then
        printf '启动检查结束，%s 个问题。日志目录 %s\n' "${#FAILURES[@]}" "$LOG_DIR" >&2
        return 1
    fi
    printf '启动检查通过。日志目录 %s\n' "$LOG_DIR"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
