#!/usr/bin/env bash
# 01-basic.sh — базовые команды: --version, --help, ps, images.
CASE_DESC="--version, --help, ps, images"

case_01_basic() {
  run_cli --version
  assert_rc 0
  # docker печатает "Docker version ...", шим — "Version: ...".
  assert_out_match '[Vv]ersion'

  run_cli --help
  assert_rc 0
  assert_out_contains "Usage"

  # «Пустой» ps: раннер уже убрал контейнеры idt-*; чужие контейнеры
  # на общем сервере видеть можно, поэтому проверяем именно свои.
  run_cli ps
  assert_rc 0
  assert_out_not_contains "idt-"

  run_cli run -d --name idt-basic alpine:3.20 sleep 120
  assert_rc 0
  # docker печатает 64-символьный id, шим — имя контейнера.
  assert_out_match '^[a-z0-9][a-z0-9_.-]{5,}$'

  run_cli ps
  assert_rc 0
  assert_out_contains "idt-basic"

  run_cli images
  assert_rc 0
  assert_out_contains "alpine"
}

case_01_basic
