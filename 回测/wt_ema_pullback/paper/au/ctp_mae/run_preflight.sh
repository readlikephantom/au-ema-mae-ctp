#!/usr/bin/env bash
set -euo pipefail

CTP_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT="$(cd "$CTP_DIR/../../../../.." && pwd)"
WT="$PROJECT/wondertrader-local"
WTPY="$WT/dist/wtpy"
CONTAINER_SCRIPT=/project/回测/wt_ema_pullback/paper/au/ctp_mae/preflight.py

docker_args=(
  --rm --pull=never --platform linux/amd64
  -v "$CTP_DIR/preflight.py:$CONTAINER_SCRIPT:ro"
  -v "$WTPY/wtpy:/project/wondertrader-local/dist/wtpy/wtpy:ro"
  -v "$WTPY/tools/ks2wtpy/references:/project/wondertrader-local/dist/wtpy/tools/ks2wtpy/references:ro"
  -v "$WTPY/demos/hft_fut/logcfg.yaml:/project/wondertrader-local/dist/wtpy/demos/hft_fut/logcfg.yaml:ro"
  -v "$WT/pyroot/usr/bin/python3.10:/usr/bin/python3.10:ro"
  -v "$WT/pyroot/usr/lib/python3.10:/usr/lib/python3.10:ro"
  -v "$WT/pyroot/lib/x86_64-linux-gnu:/opt/wt-libs:ro"
  -v "$WT/.venv:/home/wondertrader/.venv:ro"
  -e LD_LIBRARY_PATH=/opt/wt-libs
  -e PYTHONDONTWRITEBYTECODE=1
  -e TZ=Asia/Shanghai
)

# Independent, pinned CTP binding for targeted queries and the strategy.
broker_dir_args=(
  -v "$CTP_DIR/broker_orders.py:/project/回测/wt_ema_pullback/paper/au/ctp_mae/broker_orders.py:ro"
  -v "$CTP_DIR/../ctp/vendor/openctp-6.3.15.7:/opt/openctp:ro"
  -v "$CTP_DIR/../ctp/vendor/locale:/opt/ctp-locale:ro"
  -e PYTHONPATH=/opt/openctp -e LOCPATH=/opt/ctp-locale
)
case "${1:-}" in
  orders|verify-auto|orders-local)
    [[ -d "$CTP_DIR/../ctp/vendor/locale/zh_CN.GB18030" ]]
    docker_args+=("${broker_dir_args[@]}")
    CONTAINER_SCRIPT="$(dirname "$CONTAINER_SCRIPT")/broker_orders.py"
    if [[ "$1" != "orders-local" ]]; then
      [[ $# -eq 2 && -f "$2" ]]
      docker_args+=(-i --network=bridge -v "$2:/input/ctp.local.json:ro")
      probe_args=(--query)
      if [[ "$1" == "verify-auto" ]]; then
        probe_args=(--verify-auto)
      fi
    else
      docker_args+=(--network=none)
      probe_args=(--local)
    fi
    ;;
  local)
    [[ $# -eq 1 ]]
    docker_args+=(--network=none)
    probe_args=(--local)
    ;;
  strategy|test)
    if [[ "$1" == "test" ]]; then
      [[ $# -eq 1 ]]
      docker_args+=(--network=none)
      probe_args=(-v)
    else
      [[ $# -eq 4 && -f "$2" && -f "$3/plan.json" ]]
      [[ "$4" == "check" || "$4" == "interactive" || "$4" == "observe" ]]
      [[ ! -e "$3/events.jsonl" && ! -e "$3/summary.json" ]]
      if [[ "$4" != "check" ]]; then
        [[ -t 0 && -t 1 ]]
        docker_args+=(-it)
      fi
      docker_args+=(--network=bridge --name wt-au-ema-simnow
        -v "$2:/input/ctp.local.json:ro" -v "$3:/results")
      probe_args=("$4")
    fi
    entry_dir="$(dirname "$CONTAINER_SCRIPT")"
    CONTAINER_SCRIPT="$entry_dir/strategy_ctp.py"
    docker_args+=(
      "${broker_dir_args[@]}"
      -v "$CTP_DIR/strategy_ctp.py:$CONTAINER_SCRIPT:ro"
      -v "$CTP_DIR/risk_manager.py:$entry_dir/risk_manager.py:ro"
      -v "$CTP_DIR/recovery.py:$entry_dir/recovery.py:ro"
      -v "$CTP_DIR/../feed.py:$entry_dir/../feed.py:ro"
      -v "$CTP_DIR/mae.py:$entry_dir/mae.py:ro"
      -v "$CTP_DIR/../../../strategy.py:$entry_dir/../../../strategy.py:ro"
    )
    if [[ "$1" == "test" ]]; then
      CONTAINER_SCRIPT="$entry_dir/test_mae.py"
      docker_args+=(-v "$CTP_DIR/test_mae.py:$CONTAINER_SCRIPT:ro"
                    -v "$CTP_DIR/risk_limits.json:$entry_dir/risk_limits.json:ro")
    fi
    ;;
  connect)
    [[ $# -eq 3 || $# -eq 4 ]]
    local_config="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"
    [[ -f "$local_config" ]]
    umask 077
    mkdir -p "$(dirname "$3")"
    report_dir="$(cd "$(dirname "$3")" && pwd)"
    report_name="$(basename "$3")"
    if [[ -e "$report_dir/$report_name" ]]; then
      printf '%s\n' 'Choose a new report filename to preserve the previous probe.' >&2
      exit 1
    fi
    docker_args+=(
      --network=bridge
      "${broker_dir_args[@]}"
      -v "$local_config:/input/ctp.local.json:ro"
      -v "$report_dir:/results"
    )
    probe_args=(--config /input/ctp.local.json --report "/results/$report_name" --timeout "${4:-40}")
    ;;
  *)
    printf '%s\n' 'Usage: run_preflight.sh local | connect CONFIG REPORT [TIMEOUT_SECONDS]' >&2
    exit 2
    ;;
esac

exec docker run "${docker_args[@]}" ubuntu:22.04 /home/wondertrader/.venv/bin/python "$CONTAINER_SCRIPT" "${probe_args[@]}"
