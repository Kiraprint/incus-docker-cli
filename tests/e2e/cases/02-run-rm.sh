#!/usr/bin/env bash
# 02-run-rm.sh — run --rm, run -d --name и удаление контейнеров.
CASE_DESC="run --rm, run -d --name, rm"

case_02_run_rm() {
  run_cli run --rm --name idt-rm-hello alpine:3.20 echo hi
  assert_rc 0
  assert_out_eq "hi"

  # --rm удаляет контейнер сразу после выхода
  local i
  for i in $(seq 1 10); do
    run_cli ps -a
    [[ $OUT != *idt-rm-hello* ]] && break
    sleep 0.5
  done
  assert_out_not_contains "idt-rm-hello"

  run_cli run --rm alpine:3.20 true
  assert_rc 0
  assert_out_empty

  run_cli run --rm alpine:3.20 false
  assert_rc 1

  run_cli run -d --name idt-rm alpine:3.20 sleep 120
  assert_rc 0
  assert_out_match '^[a-z0-9][a-z0-9_.-]{5,}$'

  # то же имя повторно — конфликт
  run_cli run -d --name idt-rm alpine:3.20 sleep 120
  assert_rc_nonzero

  run_cli rm -f idt-rm
  assert_rc 0
  assert_out_contains "idt-rm"

  for i in $(seq 1 10); do
    run_cli ps -a
    [[ $OUT != *idt-rm* ]] && break
    sleep 0.5
  done
  assert_out_not_contains "idt-rm"

  # удаление несуществующего контейнера — ошибка
  run_cli rm idt-rm
  assert_rc_nonzero
}

case_02_run_rm
