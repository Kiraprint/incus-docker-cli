#!/usr/bin/env bash
# 05-lifecycle.sh — logs, падение команды контейнера, идемпотентность pull.
CASE_DESC="logs, падение команды, pull"

case_05_lifecycle() {
  run_cli run -d --name idt-logs alpine:3.20 sh -c 'echo lifecycle-marker; sleep 120'
  assert_rc 0

  # Лог появляется не мгновенно — ждём маркер.
  local i
  for i in $(seq 1 20); do
    run_cli logs idt-logs
    [[ $OUT == *lifecycle-marker* ]] && break
    sleep 0.5
  done
  assert_rc 0
  assert_out_contains "lifecycle-marker"

  # Команда упала: контейнер остаётся, но больше не working.
  run_cli run -d --name idt-crash alpine:3.20 sh -c 'exit 7'
  assert_rc 0
  for i in $(seq 1 20); do
    run_cli ps -a
    [[ $OUT == *idt-crash* ]] && break
    sleep 0.5
  done
  assert_out_contains "idt-crash"

  run_cli logs idt-crash
  assert_rc 0

  # --rm: упавший контейнер удаляется сам
  run_cli run --rm --name idt-crash-rm alpine:3.20 false
  assert_rc 1
  for i in $(seq 1 20); do
    run_cli ps -a
    [[ $OUT != *idt-crash-rm* ]] && break
    sleep 0.5
  done
  assert_out_not_contains "idt-crash-rm"

  run_cli rm -f idt-crash
  assert_rc 0

  # Повторный pull уже скачанного образа тоже успешен.
  run_cli pull alpine:3.20
  assert_rc 0
  run_cli pull alpine:3.20
  assert_rc 0
}

case_05_lifecycle
