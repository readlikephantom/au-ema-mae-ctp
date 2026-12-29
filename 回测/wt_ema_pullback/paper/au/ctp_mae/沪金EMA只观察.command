#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
status=0
./沪金EMA仿真.command --observe || status=$?
if [[ -t 0 ]]; then
  read -r -p "按回车关闭窗口。" _ || true
fi
exit "$status"
