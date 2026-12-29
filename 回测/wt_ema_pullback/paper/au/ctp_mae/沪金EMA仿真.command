#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
python=../../../../../wtpy-local-venv/bin/python
status=0
if [[ $# == 0 ]]; then
  mode=(--manual)
else
  mode=("$@")
fi
"$python" -B launch_strategy.py "${mode[@]}" || status=$?
if [[ $# == 0 && -t 0 ]]; then
  read -r -p "按回车关闭窗口。" _ || true
fi
exit "$status"
