#!/usr/bin/env bash
# 03-run-flags.sh — флаги run: -e, -w, -v, --entrypoint и комбинации.
CASE_DESC="-e, -w, -v, --entrypoint"

case_03_run_flags() {
  run_cli run --rm -e FOO=bar alpine:3.20 sh -c 'echo "$FOO"'
  assert_rc 0
  assert_out_eq "bar"

  run_cli run --rm -e A=1 -e B=2 alpine:3.20 sh -c 'echo "$A$B"'
  assert_rc 0
  assert_out_eq "12"

  run_cli run --rm -w /tmp alpine:3.20 pwd
  assert_rc 0
  assert_out_eq "/tmp"

  # Каталог для bind mount — внутри репозитория (workspace пользователя).
  local vol="$E2E_WORK_DIR/volume"
  if ! mkdir -p "$vol" || ! printf 'hello-from-idt\n' >"$vol/hello.txt"; then
    skip "не удалось подготовить $vol"
    return 0
  fi
  run_cli run --rm -v "$vol:/mnt" alpine:3.20 cat /mnt/hello.txt
  assert_rc 0
  assert_out_eq "hello-from-idt"

  run_cli run --rm --entrypoint /bin/echo alpine:3.20 hi
  assert_rc 0
  assert_out_eq "hi"

  run_cli run --rm -e A=1 -w /tmp --entrypoint /bin/sh alpine:3.20 -c 'echo "$A:$(pwd)"'
  assert_rc 0
  assert_out_eq "1:/tmp"
}

case_03_run_flags
