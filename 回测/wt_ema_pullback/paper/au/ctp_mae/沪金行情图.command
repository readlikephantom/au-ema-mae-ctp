#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
exec ../../../../../wtpy-local-venv/bin/python -B chart_server.py
