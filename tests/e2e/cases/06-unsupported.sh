#!/usr/bin/env bash
# 06-unsupported.sh — команды, которых у шима нет.
# Для настоящего docker проверяем, что они работают или падают по-своему;
# для шима ожидаем явный отказ через expect_unsupported.
CASE_DESC="exec работает, push/login/inspect/start/stop/restart — нет"

case_06_unsupported() {
  if [[ ${EXPECT_UNSUPPORTED:-0} == 1 ]]; then
    # exec поддержан: проверяем по-настоящему
    run_cli run -d --name idt-unsup alpine:3.20 sleep 120
    assert_rc 0
    run_cli exec idt-unsup echo EXEC_E2E
    assert_rc 0
    assert_out_contains "EXEC_E2E"
    run_cli exec idt-unsup sh -c 'exit 7'
    assert_rc 7
    run_cli rm -f idt-unsup
    assert_rc 0

    expect_unsupported push 127.0.0.1:1/idt-nothing:test
    expect_unsupported login 127.0.0.1:1
    expect_unsupported inspect idt-unsup
    expect_unsupported start idt-unsup
    expect_unsupported stop idt-unsup
    expect_unsupported restart idt-unsup
    return 0
  fi

  # Настоящий docker: команды должны работать на живом контейнере.
  run_cli run -d --name idt-unsup alpine:3.20 sleep 120
  assert_rc 0

  run_cli exec idt-unsup true
  assert_rc 0

  run_cli inspect idt-unsup
  assert_rc 0
  assert_out_contains "idt-unsup"

  run_cli stop idt-unsup
  assert_rc 0

  run_cli start idt-unsup
  assert_rc 0

  run_cli restart idt-unsup
  assert_rc 0

  # Без реестра и без TTY эти команды обязаны падать.
  run_cli push 127.0.0.1:1/idt-nothing:test
  assert_rc_nonzero

  run_cli login 127.0.0.1:1
  assert_rc_nonzero
}

case_06_unsupported
