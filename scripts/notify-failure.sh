#!/bin/bash
# Сообщение о неудачном запуске в чат из PRIME_TELEGRAM_CHAT_ID. Токен в вывод не попадает.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
TOKEN=$(grep '^PRIME_TELEGRAM_BOT_TOKEN=' .env | cut -d= -f2-)
CHAT=$(grep '^PRIME_TELEGRAM_CHAT_ID=' .env | cut -d= -f2-)
TEXT="⚠️ ПРАЙМ: автоматический запуск replay завершился с ошибкой (код ${1:-?}) в $(date -u '+%Y-%m-%d %H:%M UTC'). Подробности на сервере: logs/prime.log и logs/cron.log."
curl -s --max-time 15 "https://api.telegram.org/bot$TOKEN/sendMessage" \
  --data-urlencode "chat_id=$CHAT" --data-urlencode "text=$TEXT" > /dev/null \
  && echo "=== уведомление о сбое отправлено" || echo "=== уведомление о сбое НЕ отправлено"
