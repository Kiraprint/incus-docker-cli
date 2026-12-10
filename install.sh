#!/bin/sh
# Установка incus-docker: брокер на хосте + шим для агентов.
#
#   ./install.sh                      # брокер + конфиг-пример
#   ./install.sh --config ./my.json   # скопировать свой конфиг в /etc/incus-docker
#
# Шим никуда в PATH не ставится намеренно: его монтируют внутрь контейнеров
# агентов (см. README). Путь для монтирования печатается в конце.
set -eu

PREFIX="${PREFIX:-/usr/local}"
CONF_DIR="/etc/incus-docker"
SRC_CONF=""

while [ $# -gt 0 ]; do
    case "$1" in
        --config) SRC_CONF="$2"; shift 2 ;;
        -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
        *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

need_root() {
    [ "$(id -u)" = 0 ] || { echo "нужен root (sudo $0)" >&2; exit 1; }
}

need_root

command -v socat >/dev/null || echo "   ВНИМАНИЕ: нужен socat (apt install socat) — embedded DNS 127.0.0.11"

echo "== брокер"
install -m 0755 "$(dirname "$0")/incus_docker/broker.py" "$PREFIX/bin/incus-docker-broker.py"
echo "   $PREFIX/bin/incus-docker-broker.py"

echo "== шим"
mkdir -p "$PREFIX/lib/incus-docker"
install -m 0755 "$(dirname "$0")/bin/docker-shim" "$PREFIX/lib/incus-docker/docker-shim"
echo "   $PREFIX/lib/incus-docker/docker-shim"

echo "== конфиг"
mkdir -p "$CONF_DIR/hooks"
if [ -n "$SRC_CONF" ]; then
    if [ "$(realpath "$SRC_CONF")" = "$(realpath "$CONF_DIR/config.json" 2>/dev/null || echo -)" ]; then
        echo "   $CONF_DIR/config.json (уже на месте)"
    else
        install -m 0644 "$SRC_CONF" "$CONF_DIR/config.json"
        echo "   $CONF_DIR/config.json (из $SRC_CONF)"
    fi
elif [ ! -f "$CONF_DIR/config.json" ]; then
    install -m 0644 "$(dirname "$0")/config/example.json" "$CONF_DIR/config.json"
    echo "   $CONF_DIR/config.json (пример — поправь!)"
else
    echo "   $CONF_DIR/config.json уже есть — не трогаю"
fi

echo "== systemd"
install -m 0644 "$(dirname "$0")/systemd/incus-docker-broker.service" \
    /etc/systemd/system/incus-docker-broker.service
install -m 0644 "$(dirname "$0")/systemd/incus-docker-dns.service" \
    /etc/systemd/system/incus-docker-dns.service
install -m 0644 "$(dirname "$0")/systemd/incus-docker-dns.timer" \
    /etc/systemd/system/incus-docker-dns.timer
systemctl daemon-reload
systemctl enable --now incus-docker-broker.service
systemctl enable --now incus-docker-dns.timer
sleep 1
systemctl --no-pager --lines=5 status incus-docker-broker.service | head -8 || true

echo
echo "готово. Шим для монтирования в контейнер:"
echo "  $PREFIX/lib/incus-docker/docker-shim"
