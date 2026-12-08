# incus-docker-cli

Привычный `docker` и `docker compose` поверх [Incus](https://linuxcontainers.org/incus/).

Задача — дать агенту (или человеку) в Incus-контейнере нормальный контейнерный
воркфлоу, **не выдавая ему docker-сокет**, то есть не отдавая root на хосте.

```
агент ── docker/docker-compose ──▶ 127.0.0.1:2375
                                      │ (Incus proxy-устройство)
                                      ▼
                              брокер на хосте (этот репозиторий)
                                      │
                                      ▼
                        incus-compose / incus в проекте юзера
```

Юзер определяется **по порту**, на который пришло соединение, а не по параметру
запроса — подделать его изнутри контейнера нельзя.

## Что поддерживается

| Команда | Статус |
|---|---|
| `docker ps`, `images`, `logs`, `version`, `--version`, `--help` | ✅ |
| `docker run [-d] [--rm] [--name] [-p] [-e] [-v] [-w] [--entrypoint] IMAGE [CMD]` | ✅ |
| `docker rm [-f]` | ✅ |
| `docker exec [-e K=V] [-w DIR] [-u USER] [-d] NAME CMD` | ✅ |
| `docker pull`, `docker build -t` | ✅ |
| `docker compose up`, `down`, `ps`, `logs` | ✅ |
| DNS между сервисами стека (`curl http://web/`) | ✅ |
| `push`, `login`, `inspect`, `start`, `stop`, `restart` | ❌ говорит прямо |

## Требования

- Incus **7.0.2+** (проверено на 7.0.2 и 7.7), incus-compose 1.4.2
- `python3-yaml` на хосте (для разбора healthcheck/depends_on)
- Хук портов (опционально) — скрипт, который получает юзера и опубликованные порты

Про `raw.lxc`: incus-compose добавляет `lxc.environment.hooks` в `raw.lxc`,
только если сервер не умеет это сам (Incus < 7.6). На 7.7 ключ не появляется
вовсе, а на 7.0.2 брокер его снимает и поднимает инстансы вручную.
Код обхода оставлен как совместимость и на новых версиях просто не срабатывает.

## Установка

```bash
sudo ./install.sh                       # брокер + пример конфига
sudo ./install.sh --config my.json      # сразу со своим конфигом
```

Шим (`/usr/local/lib/incus-docker/docker-shim`) в PATH хоста не ставится
намеренно: его монтируют внутрь контейнеров как `docker` и `docker-compose`.

## Конфигурация

`/etc/incus-docker/config.json` (путь переопределяется `INCUS_DOCKER_CONFIG`),
см. [config/example.json](config/example.json).

| Ключ | Смысл |
|---|---|
| `port_base`, `base_start`, `base_step` | как из `idmap_base` выводится порт брокера |
| `users` | явный список: `{имя: {port, workspace, idmap_base}}` |
| `users_file` | либо файл `<user> <idmap_base> <state>` |
| `project_prefix` | имя Incus-проекта: `user-<name>` |
| `workspace_root` | каталог юзера на хосте (контейнерный `/workspace`) |
| `pool`, `network` | диск и сеть для инстансов |
| `image_prefix` | префикс алиасов образов |
| `hooks.after_up` | скрипт `(user, ports...)` после публикации портов |

Хук `after_up` — точка расширения: например, пробросить опубликованные порты
внутрь контейнера агента, чтобы `curl localhost:PORT` работал и там.

## Чем это отличается от настоящего Docker

Осознанные расхождения (тесты их фиксируют):

- **Идентификаторы.** `docker run -d` печатает имя/короткий id инстанса, а не
  64-символьный digest — сетка `ps` и `images` тоже своя.
- **Сборка.** `docker build` использует `buildx` + `docker export` на хосте;
  кеш слоёв общий с хостовым Docker, но не с registry.
- **Образы живут в проекте юзера** (Incus-образ), а не в общем хранилище
  Docker. `docker pull` тянет OCI в проект, `docker images` показывает
  repo:tag из исходной ссылки.
- **`-v` мапится** из контейнерного `/workspace/...` в хостовый каталог юзера.
- **Многострочные `command`** из compose Incus не принимает в OCI-конфиге
  («OCI configuration values cannot contain line breaks»), поэтому брокер
  оборачивает их в `sh -c "echo <base64> | base64 -d | sh"`.
- **`exec` не поддерживается**: это фактически root в чужом контейнере.
  Для отладки стека есть `compose logs`.

## Здоровье сервисов и профили

`depends_on: condition: service_healthy` соблюдается: брокер сам разбирает
`healthcheck` (формы `CMD-SHELL` и `CMD`) и не запускает зависимый сервис,
пока проверка зависимости не пройдёт. Сайдкар `ic-healthd` при этом не нужен.

Сервисы выключенных профилей не ждутся: `--profile` пробрасывается в
incus-compose, а в плане готовности остаются только созданные инстансы.

## GPU

Проброс — обычное устройство Incus, брокер добавляет его сам, если сервис
объявляет потребность в GPU одним из способов:

```yaml
services:
  ml:
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia       # или amd
              count: 1
              capabilities: [gpu]
```

```yaml
services:
  ml:
    x-incus:
      gpu: 1                       # 1 = одно устройство
```

Внутри инстанса появляются `/dev/dri/card0` и `/dev/dri/renderD128`
(на NVIDIA — `/dev/nvidia*`); для ROCm нужен ещё `/dev/kfd` — его пробрасывает
тот же device `gpu`, если драйвер на хосте его создал.

## Проверено на реальном проекте

12-сервисный стек (Postgres, Qdrant, Redis, FastAPI-api, UI, ML-воркеры,
три собственных образа) поднимается одной командой изнутри агентского
контейнера, без правок в compose-файлах:

```bash
docker compose -f infra/docker-compose.yml up -d   # 7/7 сервисов Running
docker ps
docker logs api                                    # миграции Alembic прошли
curl localhost:8090                                # UI → 200
```

Что для этого понадобилось (всё уже в брокере):

- `container_name: <service>` вписывается автоматически — иначе инстансы
  называются `<service>-1` и DNS сети Incus не отвечает на имя сервиса;
- упавшие на старте сервисы поднимаются повторно после того, как поднялись
  зависимости (эмуляция `restart: unless-stopped` + `depends_on`);
- `raw.lxc` от incus-compose снимается перед стартом.

Чего пока нет: `depends_on: condition: service_healthy` не ждёт healthcheck
(сайдкар ic-healthd несовместим с LXC 6), поэтому порядок обеспечивается
повторным стартом.

## Результаты

Дифференциальный прогон на Debian 13 + Incus 7.0.2 (7 групп, 67 проверок):

| CLI | Результат |
|---|---|
| настоящий `docker` 29.x | 69/69 ok |
| `docker-shim` поверх Incus | 67/67 ok |

Плюс 29 юнит-тестов, 32 контрактных и 27 интеграционных (HTTP-слой
поднимается по-настоящему, Incus замокан) — `make test`.

## Тесты

```bash
# быстрые, без Incus и сети
python3 -m unittest discover -s tests/unit -v       # логика брокера
python3 -m unittest discover -s tests/contract -v   # что шим отправляет

# дифференциальные, нужен хост с Docker + Incus
sudo ./tests/e2e/run.sh --cli docker        # эталон
sudo ./tests/e2e/run.sh --cli /usr/local/lib/incus-docker/docker-shim  # шим
```

E2E-харнесс прогоняет одни и те же сценарии настоящим Docker и шимом и
сравнивает поведение: коды возврата, наличие контейнеров, ответы по портам,
DNS между сервисами. Шим обязан вести себя так же, кроме перечисленных выше
расхождений.

## Безопасность

- Docker-сокет не выдаётся; каждая операция идёт через брокер.
- У юзера свой Incus-проект (`restricted=true`) со своими квотами.
- Пути проверяются: брокер принимает только файлы внутри workspace юзера.
- Юзер определяется по порту сокета; параметры запроса его не задают.

## Лицензия

MIT
