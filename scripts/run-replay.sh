#!/bin/bash
# Запуск replay по расписанию: отметка в журнале и уведомление в Telegram при сбое.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UV="${UV:-$HOME/.local/bin/uv}"
cd "$ROOT" || exit 1
echo "=== $(date -u '+%Y-%m-%d %H:%M:%S UTC') автоматический запуск replay"
"$UV" run prime replay --telegram
code=$?
echo "=== код завершения: $code"
if [ "$code" -ne 0 ]; then
  bash "$ROOT/scripts/notify-failure.sh" "$code"
fi
exit "$code"
