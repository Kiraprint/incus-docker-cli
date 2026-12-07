#!/usr/bin/env bash
# run.sh — дифференциальный e2e-раннер.
#
# Одна и та же команда уходит в $CLI: настоящий docker или docker-shim
# поверх Incus. Кейсы из cases/*.sh сравнивают нормализованные признаки.
set -u

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

usage() {
  cat <<'EOF'
Дифференциальные e2e-тесты: команда выполняется настоящим docker и
docker-шимом поверх Incus, результаты сравниваются.

Использование:
  ./run.sh --cli <docker|путь-к-shim> [--case <имя>] [--keep]

Параметры:
  --cli <путь>   CLI под тестом (обязательно): docker или путь к shim
  --case <имя>   прогнать один кейс, например 01-basic
  --keep         не удалять тестовые контейнеры после прогона
  -h, --help     показать эту справку

Переменные окружения:
  EXPECT_UNSUPPORTED=1  CLI — шим: в кейсе 06 ожидаем явное
                        «не поддерживается» вместо работы команды
  IDT_TEST_PORT         порт для кейса 04 (по умолчанию 18080)

Кейсы: cases/*.sh — 01-basic, 02-run-rm, 03-run-flags, 04-ports,
05-lifecycle, 06-unsupported, 07-compose.
EOF
}

CLI=""
CASE_NAME=""
KEEP=0

while (($#)); do
  case $1 in
    --cli)
      [[ $# -ge 2 ]] || { echo "run.sh: --cli требует значение" >&2; exit 2; }
      CLI=$2
      shift 2
      ;;
    --cli=*)
      CLI=${1#*=}
      shift
      ;;
    --case)
      [[ $# -ge 2 ]] || { echo "run.sh: --case требует значение" >&2; exit 2; }
      CASE_NAME=$2
      shift 2
      ;;
    --case=*)
      CASE_NAME=${1#*=}
      shift
      ;;
    --keep)
      KEEP=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "run.sh: неизвестный аргумент: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z $CLI ]]; then
  echo "run.sh: нужен --cli <docker|путь-к-shim>" >&2
  usage >&2
  exit 2
fi

if [[ $CLI == */* ]]; then
  [[ -x $CLI ]] || { echo "run.sh: $CLI не найден или не исполняется" >&2; exit 2; }
else
  command -v "$CLI" >/dev/null 2>&1 || { echo "run.sh: команда '$CLI' не найдена" >&2; exit 2; }
fi

case $CLI in
  *shim*) EXPECT_UNSUPPORTED=1 ;;
esac
EXPECT_UNSUPPORTED=${EXPECT_UNSUPPORTED:-0}
export CLI EXPECT_UNSUPPORTED

# Набор кейсов: все или один по имени.
files=()
if [[ -n $CASE_NAME ]]; then
  name=${CASE_NAME##*/}
  name=${name%.sh}
  file="$SCRIPT_DIR/cases/$name.sh"
  if [[ ! -f $file ]]; then
    echo "run.sh: нет кейса '$CASE_NAME'" >&2
    echo "доступные кейсы:" >&2
    for f in "$SCRIPT_DIR"/cases/*.sh; do
      [[ -f $f ]] && echo "  $(basename "$f" .sh)" >&2
    done
    exit 2
  fi
  files=("$file")
else
  for f in "$SCRIPT_DIR"/cases/*.sh; do
    [[ -f $f ]] && files+=("$f")
  done
  if ((${#files[@]} == 0)); then
    echo "run.sh: в cases/ нет кейсов" >&2
    exit 2
  fi
fi

# Убрать контейнеры с префиксом idt- и погасить compose-стек.
# Вывод подавляем: это служебная уборка, а не проверка.
cleanup_cli() {
  local names n f cf=""
  # Имена приходят колонкой или построчно; берём токены, начинающиеся с idt-.
  names=$("$CLI" ps -a 2>/dev/null \
    | grep -oE '(^|[[:space:]])idt-[A-Za-z0-9_.-]+' \
    | sed 's/^[[:space:]]*//' | sort -u || true)
  if [[ -n $names ]]; then
    while IFS= read -r n; do
      "$CLI" rm -f "$n" >/dev/null 2>&1 || true
    done <<<"$names"
  fi
  for f in compose.yaml compose.yml docker-compose.yml docker-compose.yaml; do
    if [[ -f "$COMPOSE_DIR/$f" ]]; then
      cf=$f
      break
    fi
  done
  if [[ -n $cf ]]; then
    (cd "$COMPOSE_DIR" && "$CLI" compose down >/dev/null 2>&1) || true
  fi
}

printf 'CLI: %s\n' "$CLI"
if [[ $EXPECT_UNSUPPORTED == 1 ]]; then
  printf 'режим: шим (неподдерживаемые команды ожидаемы)\n'
else
  printf 'режим: полный CLI\n'
fi
printf '\n'

for f in "${files[@]}"; do
  cleanup_cli
  before_pass=$pass
  before_fail=$fail
  before_skip=$skip
  CASE_DESC=""
  # shellcheck disable=SC1090
  source "$f"

  name=$(basename "$f" .sh)
  dpass=$((pass - before_pass))
  dfail=$((fail - before_fail))

  status=ok
  if ((dfail > 0)); then
    status=FAIL
  elif ((dpass == 0)); then
    status=skip
  fi
  printf '%-4s %s: %s\n' "$status" "$name" "${CASE_DESC:-нет описания}"
done

if ((KEEP == 0)); then
  cleanup_cli
  rm -rf -- "$E2E_WORK_DIR"
fi

summary
exit $?
