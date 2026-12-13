#!/usr/bin/env bash
# Запускає ЛИШЕ Python-бекенд (WebRTC-сервер). Викликається з menu bar апа.
# Не запускає GUI — щоб уникнути рекурсії зі start.sh.
set -e
cd "$(dirname "$0")"
# helper віртуального дисплея має бути зібраний (start.sh це робить)
source .venv/bin/activate
exec python -u server.py
