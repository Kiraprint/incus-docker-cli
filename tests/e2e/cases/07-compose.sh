#!/usr/bin/env bash
# 07-compose.sh — compose up/ps/logs/down, DNS между сервисами и
# идемпотентность повторного up.
CASE_DESC="compose up/ps/logs/down и DNS между сервисами"

case_07_compose() {
  if ! mkdir -p "$COMPOSE_DIR"; then
    skip "не удалось создать $COMPOSE_DIR"
    return 0
  fi

  # Файл создаётся во время прогона: каталог лежит внутри workspace,
  # иначе брокер шима откажется его читать.
  cat >"$COMPOSE_DIR/docker-compose.yml" <<'YAML'
services:
  idt-web:
    image: nginx:alpine
  idt-client:
    image: alpine:3.20
    command:
      - sh
      - -c
      - |
        i=0
        until getent hosts idt-web >/dev/null 2>&1 || wget -qO- http://idt-web/ >/dev/null 2>&1; do
          i=$((i + 1))
          if [ "$i" -ge 30 ]; then
            echo DNS_FAIL
            exit 1
          fi
          sleep 2
        done
        echo DNS_OK
YAML

  pushd "$COMPOSE_DIR" >/dev/null || {
    skip "не удалось перейти в $COMPOSE_DIR"
    return 0
  }

  run_cli compose up -d
  assert_rc 0

  run_cli compose ps
  assert_rc 0
  assert_out_contains "web"

  # DNS по имени сервиса: idt-client резолвит idt-web и пишет результат в лог.
  local i
  for i in $(seq 1 30); do
    run_cli compose logs idt-client
    [[ $OUT == *DNS_OK* ]] && break
    sleep 2
  done
  assert_out_contains "DNS_OK"

  # Повторный up на поднятом стеке не должен падать.
  run_cli compose up -d
  assert_rc 0

  run_cli compose down
  assert_rc 0

  popd >/dev/null
}

case_07_compose
