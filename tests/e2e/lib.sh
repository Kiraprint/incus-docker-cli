#!/usr/bin/env bash
# lib.sh — общие хелперы дифференциальных e2e-тестов docker-шима.
#
# Тест не должен знать, кто скрывается под $CLI: настоящий docker или
# docker-shim поверх Incus. Поэтому сравниваем не «сырой» вывод (у docker
# 64-символьный id и свои колонки, у шима — имя), а нормализованные
# признаки: код возврата, подстроки и regex.

# Каталог tests/e2e и рабочие каталоги прогона. Всё — внутри репозитория:
# брокер шима принимает compose-файлы только из workspace пользователя.
E2E_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
E2E_WORK_DIR="${E2E_WORK_DIR:-$E2E_DIR/.work}"
COMPOSE_DIR="$E2E_WORK_DIR/compose"

# Счётчики по контракту: pass, fail, skip.
pass=0
fail=0
skip=0

# Состояние последнего run_cli.
RC=0
OUT=""
ERR=""
LAST_CMD=""

# trim <строка> — убрать пробелы и пустые строки по краям.
trim() {
  local s=${1-}
  s=${s#"${s%%[![:space:]]*}"}
  s=${s%"${s##*[![:space:]]}"}
  printf '%s' "$s"
}

_ok() { pass=$((pass + 1)); }

_show() { # $1=заголовок, $2=текст; печатает непустое с отступом
  [[ -n $2 ]] || return 0
  printf '          %s:\n' "$1"
  printf '%s\n' "$2" | head -n 12 | sed 's/^/            /'
}

_fail() { # $1=сообщение
  fail=$((fail + 1))
  printf '    FAIL: %s\n' "$1"
  [[ -n $LAST_CMD ]] && printf '          команда: %s\n' "$LAST_CMD"
  printf '          rc=%s\n' "$RC"
  _show stdout "$OUT"
  _show stderr "$ERR"
}

# run_cli <args...> — запустить $CLI, не прерывая тест при ненулевом коде.
# stdout → $OUT, stderr → $ERR, код → $RC. stdin закрыт: интерактивные
# команды (login) не должны ждать ввода.
run_cli() {
  LAST_CMD=$CLI
  local a outf errf
  for a in "$@"; do LAST_CMD+=" $(printf '%q' "$a")"; done

  outf=$(mktemp) || { RC=127; OUT=""; ERR="mktemp: не удалось создать файл"; return 0; }
  errf=$(mktemp) || { rm -f "$outf"; RC=127; OUT=""; ERR="mktemp: не удалось создать файл"; return 0; }

  RC=0
  "$CLI" "$@" >"$outf" 2>"$errf" </dev/null || RC=$?
  OUT=$(cat "$outf")
  ERR=$(cat "$errf")
  rm -f "$outf" "$errf"
}

assert_rc() { # $1=ожидаемый код возврата
  if [[ $RC == "$1" ]]; then _ok; else _fail "ожидался rc=$1, получен rc=$RC"; fi
}

assert_rc_nonzero() {
  if [[ $RC != 0 ]]; then _ok; else _fail "ожидался ненулевой rc, получен 0"; fi
}

assert_out_eq() { # $1=ожидаемый stdout (после trim)
  local want got
  want=$(trim "$1")
  got=$(trim "$OUT")
  if [[ $got == "$want" ]]; then
    _ok
  else
    _fail "stdout не совпал с ожидаемым (ждали: '$want', получили: '$got')"
  fi
}

assert_out_match() { # $1=regex
  if [[ $OUT =~ $1 ]]; then _ok; else _fail "stdout не соответствует regex: $1"; fi
}

assert_out_contains() { # $1=подстрока
  if [[ $OUT == *"$1"* ]]; then _ok; else _fail "stdout не содержит '$1'"; fi
}

assert_out_not_contains() { # $1=подстрока
  if [[ $OUT != *"$1"* ]]; then _ok; else _fail "stdout не должен содержать '$1'"; fi
}

assert_err_match() { # $1=regex
  if [[ $ERR =~ $1 ]]; then _ok; else _fail "stderr не соответствует regex: $1"; fi
}

assert_out_empty() {
  if [[ -z "$(trim "$OUT")" ]]; then _ok; else _fail "stdout должен быть пустым"; fi
}

# skip <причина> — пометить проверку пропущенной.
skip() {
  skip=$((skip + 1))
  printf '    skip: %s\n' "${1:-без причины}"
}

# expect_unsupported <args...> — шим должен явно отказать: rc!=0 и
# «поддерж»/«unknown» в stderr. Для настоящего docker — skip.
expect_unsupported() {
  if [[ ${EXPECT_UNSUPPORTED:-0} != 1 ]]; then
    skip "не поддерживается только шимом: $*"
    return 0
  fi
  run_cli "$@"
  local low=${ERR,,}
  if [[ $RC != 0 && ( $low == *поддерж* || $low == *unknown* ) ]]; then
    _ok
  else
    _fail "ожидался явный отказ (rc!=0 и «поддерж»/«unknown» в stderr)"
  fi
}

# summary — итоговая сводка; rc=1, если были падения.
summary() {
  local total=$((pass + fail + skip))
  printf '\nитого %d: ok %d, fail %d, skip %d\n' "$total" "$pass" "$fail" "$skip"
  [[ $fail -eq 0 ]]
}
