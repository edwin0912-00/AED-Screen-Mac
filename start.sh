#!/usr/bin/env bash
# AED Screen — лайтовий запуск. Жодних сторонніх застосунків.
# Будує нативний helper віртуального дисплея + menu bar апп, ставить залежності
# й піднімає menu bar апп (він сам запускає бекенд і показує QR у панелі).
set -e
cd "$(dirname "$0")"

# 1) Нативний helper віртуального дисплея (ObjC, приватний CGVirtualDisplay API)
HELPER="virtualdisplay/aed_vd"
if [ ! -x "$HELPER" ] || [ "virtualdisplay/aed_vd.m" -nt "$HELPER" ]; then
  echo "→ Компілюю віртуальний дисплей (clang)…"
  clang -fobjc-arc -framework Foundation -framework CoreGraphics \
        -o "$HELPER" "virtualdisplay/aed_vd.m"
fi

# 2) venv + Python-залежності (для бекенду)
if [ ! -d ".venv" ]; then
  echo "→ Створюю venv…"
  python3 -m venv .venv
fi
source .venv/bin/activate
python -m pip install -q --upgrade pip
python -m pip install -q -r requirements.txt

# 3) Menu bar апп (Swift)
if [ ! -x "menubar/AEDScreenBar.app/Contents/MacOS/AEDScreenBar" ] \
   || [ "menubar/AppDelegate.swift" -nt "menubar/AEDScreenBar.app/Contents/MacOS/AEDScreenBar" ]; then
  echo "→ Збираю menu bar апп (swiftc)…"
  ( cd menubar && bash build.sh )
fi

# 4) Запуск menu bar апа (він сам підніме бекенд через run_backend.sh)
echo "→ Запускаю AED Screen у menu bar…"
open menubar/AEDScreenBar.app
echo "✓ Готово. Іконка AED — у верхній панелі (menu bar). Клікни її: QR + останній пристрій."
