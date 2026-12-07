#!/usr/bin/env bash
# 04-ports.sh — публикация порта, HTTP-ответ и конфликт портов.
CASE_DESC="публикация порта и HTTP-ответ"

case_04_ports() {
  local port=${IDT_TEST_PORT:-18080}

  run_cli run -d --name idt-http -p "127.0.0.1:$port:80" nginx:alpine
  assert_rc 0
  assert_out_match '^[a-z0-9][a-z0-9_.-]{5,}$'

  run_cli ps
  assert_rc 0
  assert_out_contains "idt-http"

  if ! command -v curl >/dev/null 2>&1; then
    skip "curl не установлен — HTTP-проверка пропущена"
  else
    local i body=""
    RC=0
    OUT=""
    ERR=""
    for i in $(seq 1 30); do
      if body=$(curl -fsS --max-time 2 "http://127.0.0.1:$port/" 2>/dev/null); then
        break
      fi
      sleep 0.5
    done
    if [[ $body == *"Welcome to nginx"* ]]; then
      _ok
    else
      _fail "nginx не ответил на http://127.0.0.1:$port/ за 15 с"
    fi
  fi

  # тот же хост-порт вторым контейнером — конфликт
  run_cli run -d --name idt-http2 -p "127.0.0.1:$port:80" nginx:alpine
  assert_rc_nonzero
}

case_04_ports
