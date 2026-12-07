#!/usr/bin/env python3
"""incus-docker broker — docker/docker-compose поверх Incus.

Зачем: дать агенту в Incus-контейнере привычный docker, не давая
docker-сокет (= root на хосте). Схема:

    агент → docker/docker-compose (шим) → 127.0.0.1:<port> (proxy) →
    брокер → incus-compose в проекте юзера

Юзер определяется по порту, на который пришло соединение, а не по параметру
запроса, поэтому подделать его нельзя.

Изоляция: у каждого юзера свой Incus-проект `user-<name>` (restricted=true,
квоты); файлы берутся только из его workspace.

Протокол: одна HTTP-команда = один JSON-ответ.
  GET  /ps                      список контейнеров
  GET  /images                  образы проекта
  GET  /logs?name=X             логи контейнера
  POST /compose/up   {file}     incus-compose up (обход raw.lxc)
  POST /compose/down {file}
  POST /compose/ps   {file}
  POST /compose/logs {file, service, tail}
  POST /run   {image, name, detach, ports, env, volumes, cmd, ...}
  POST /rm    {name}
  POST /pull  {image}
  POST /build {tag, context, dockerfile}

Настройка: /etc/incus-docker/config.json (см. config/example.json),
путь переопределяется INCUS_DOCKER_CONFIG.
"""

import json
import os
import re
import subprocess
import time
import hashlib
import sys
import threading
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG_PATH = os.environ.get("INCUS_DOCKER_CONFIG", "/etc/incus-docker/config.json")
TIMEOUT_DEFAULT = 300

# Всё, что зависит от установки, берётся отсюда (см. config/example.json).
DEFAULTS = {
    "port_base": 8000,
    "base_start": 1065536,
    "base_step": 65536,
    "project_prefix": "user-",
    "image_prefix": "",
    "workspace_root": "/srv/users",
    "pool": "default",
    "network": "agentbr0",
    "incus_compose": "/usr/local/bin/incus-compose",
    "compose_timeout": 1800,
    "project_limits": {"cpu": "4", "memory": "4GiB", "processes": "1000"},
    "users": {},
    "users_file": None,
    "hooks": {},
}

CONFIG = dict(DEFAULTS)

# Порт → пользователь. Заполняется при старте.
PORT_USER = {}


def log(msg):
    print(f"[{__import__('time').strftime('%Y-%m-%dT%H:%M:%S')}] {msg}", flush=True)


def load_config(path: str | None = None) -> dict:
    """Читает JSON-конфиг поверх DEFAULTS."""
    cfg = dict(DEFAULTS)
    p = path or CONFIG_PATH
    try:
        with open(p) as f:
            cfg.update(json.load(f) or {})
    except FileNotFoundError:
        log(f"нет {p} — работаю на значениях по умолчанию")
    except Exception as e:
        log(f"конфиг {p} не прочитан: {e}")
    return cfg


def users_map(cfg: dict) -> dict:
    """{port: user}.

    Юзеры задаются либо явно (`users: {name: {port: N}}`), либо файлом
    `<user> <idmap_base> <state>` — порт тогда считается от base.
    """
    mapping = {}
    for name, u in (cfg.get("users") or {}).items():
        if not isinstance(u, dict) or u.get("state", "active") != "active":
            continue
        port = u.get("port")
        if port is None:
            base = int(u.get("idmap_base", cfg["base_start"]))
            port = cfg["port_base"] + (base - cfg["base_start"]) // cfg["base_step"]
        mapping[int(port)] = name

    uf = cfg.get("users_file")
    if uf:
        base_start, step, port_base = cfg["base_start"], cfg["base_step"], cfg["port_base"]
        try:
            with open(uf) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split()
                    if len(parts) < 3 or parts[2] != "active":
                        continue
                    user, base = parts[0], int(parts[1])
                    mapping.setdefault(port_base + (base - base_start) // step, user)
        except FileNotFoundError:
            log(f"нет {uf}")
    return mapping


def workspace_of(user: str) -> str:
    """Каталог юзера на хосте (куда мапится контейнерный /workspace).

    Можно задать явно в `users.<name>.workspace`, иначе — root/user.
    """
    u = (CONFIG.get("users") or {}).get(user) or {}
    if isinstance(u, dict) and u.get("workspace"):
        return str(u["workspace"])
    root = CONFIG.get("workspace_root") or "/srv/users"
    return os.path.join(root, user)


def project_for(user: str) -> str:
    return CONFIG["project_prefix"] + re.sub(r"[^a-z0-9-]", "-", user.lower())


def ensure_project(user: str) -> str:
    """Проект юзера: restricted, с root-диском в профиле default."""
    proj = project_for(user)
    r = subprocess.run(["incus", "project", "list", "-f", "csv", "-c", "n"],
                       capture_output=True, text=True, timeout=30)
    exists = proj in r.stdout.split()
    if exists:
        ensure_root_disk(proj)
        return proj

    # restricted: юзер не может менять security.*, монтировать хостовое, ставить privileged
    subprocess.run([
        "incus", "project", "create", proj,
        "-c", "features.images=true",
        "-c", "features.profiles=true",
        "-c", "features.networks=false",       # сеть берём из default проекта
        "-c", "restricted=true",
        "-c", "restricted.containers=allow",
        "-c", "restricted.devices.disk=allow",
        "-c", "restricted.devices.nic=allow",
        "-c", f"limits.cpu={(CONFIG.get('project_limits') or {}).get('cpu', '4')}",
        "-c", f"limits.memory={(CONFIG.get('project_limits') or {}).get('memory', '4GiB')}",
        "-c", f"limits.processes={(CONFIG.get('project_limits') or {}).get('processes', '1000')}",
    ], capture_output=True, text=True, timeout=30)

    ensure_root_disk(proj)
    log(f"создан проект {proj}")
    return proj


def ensure_root_disk(proj: str):
    """incus admin init не запускался → default-профиль проекта пустой.

    Без root-диска инстанс не стартует:
      "Failed to get root disk: No root device could be found".
    ВАЖНО: incus-compose создаёт проект сам и профиль НЕ наполняет, поэтому
    проверяем каждый раз, а не только при создании проекта.
    """
    r = subprocess.run(["incus", "profile", "show", "default", "--project", proj],
                       capture_output=True, text=True, timeout=30)
    if "root:" in r.stdout and "pool:" in r.stdout:
        return
    subprocess.run(["incus", "profile", "device", "add", "default", "root",
                    "disk", "pool=default", "path=/", "--project", proj],
                   capture_output=True, text=True, timeout=30)
    log(f"  {proj}: добавлен root-диск в профиль default")


def sanitize_path(user: str, path: str) -> str:
    """compose-файл должен лежать в workspace юзера.

    Шим работает внутри контейнера и присылает контейнерный путь
    (/workspace/x/compose.yaml), а брокер видит хост-путь
    (/srv/users/<u>/x/compose.yaml) — мапим первый во второй.
    """
    if not path:
        return f"{workspace_of(user)}/compose.yaml"
    p = path
    if p == "/workspace" or p.startswith("/workspace/"):
        p = workspace_of(user) + p[len("/workspace"):]
    real = os.path.realpath(p)
    allowed = os.path.realpath(workspace_of(user))
    if not real.startswith(allowed + os.sep) and real != allowed:
        raise PermissionError(f"путь вне workspace: {path} -> {real}")
    return real


def fix_raw_lxc(proj: str, names=None) -> int:
    """Возвращает число инстансов, которые удалось привести в RUNNING."""
    """Обход несовместимости incus-compose с LXC 6.

    incus-compose добавляет `raw.lxc: lxc.environment.hooks = PATH=...`,
    считая что LXC >= 7. Наш LXC 6.0.4 отвергает ключ, и инстанс не стартует
    ("Failed to load config file"). Снимаем ключ и стартуем вручную.
    """
    r = subprocess.run(["incus", "list", "-f", "csv", "-c", "n", "--project", proj],
                       capture_output=True, text=True, timeout=30)
    targets = [x for x in r.stdout.split() if x]
    if names:
        # только сервисы этого compose-файла: иначе чужой работающий стек
        # маскирует ошибку запуска (running > 0 → code=0)
        targets = [x for x in targets if x in set(names)]
    for inst in targets:
        cfg = subprocess.run(["incus", "config", "show", inst, "--project", proj],
                             capture_output=True, text=True, timeout=30)
        if "lxc.environment.hooks" in cfg.stdout:
            subprocess.run(["incus", "config", "unset", inst, "raw.lxc",
                            "--project", proj], capture_output=True, timeout=30)
            log(f"  {inst}: снят raw.lxc (обход LXC 6)")
        st = subprocess.run(["incus", "list", inst, "-f", "csv", "-c", "s",
                             "--project", proj], capture_output=True, text=True, timeout=30)
        if "RUNNING" not in st.stdout:
            subprocess.run(["incus", "start", inst, "--project", proj],
                           capture_output=True, text=True, timeout=120)
    # проверяем итог
    r2 = subprocess.run(["incus", "list", "-f", "csv", "-c", "n,s", "--project", proj],
                        capture_output=True, text=True, timeout=30)
    running = 0
    for line in r2.stdout.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 2:
            continue
        if names and parts[0] not in set(names):
            continue
        if parts[-1].lower() == "running":
            running += 1
    return running


def service_name(instance_name: str) -> str:
    """web-1 → web, db-2 → db (docker compose нумерует реплики)."""
    return re.sub(r"-\d+$", "", instance_name)


def compose_plan(path: str) -> dict:
    """Разбирает compose: healthcheck, depends_on и запросы GPU по сервисам.

    Возвращает {service: {healthcheck, deps, gpu}}. Пустой dict, если PyYAML
    недоступен — тогда порядок обеспечивается только повторным стартом.
    """
    try:
        import yaml  # python3-yaml
    except ImportError:
        log("  compose: PyYAML не установлен — healthcheck-гейтинг выключен")
        return {}
    try:
        with open(path) as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        log(f"  compose: не разобрал {path}: {e}")
        return {}

    plan = {}
    for name, svc in (data.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        hc = svc.get("healthcheck") or {}
        test = hc.get("test")
        cmd = None
        if isinstance(test, list) and test:
            if test[0] == "CMD-SHELL":
                cmd = test[1] if len(test) > 1 else None
            elif test[0] == "CMD":
                cmd = " ".join(shell_quote(x) for x in test[1:]) or None
            elif test[0] == "NONE":
                cmd = None
        elif isinstance(test, str):
            cmd = test
        if hc.get("disable"):
            cmd = None

        deps = svc.get("depends_on") or {}
        if isinstance(deps, list):
            deps = {d: {"condition": "service_started"} for d in deps}
        elif isinstance(deps, dict):
            deps = {k: (v if isinstance(v, dict) else {"condition": "service_started"})
                    for k, v in deps.items()}

        gpu = 0
        deploy = svc.get("deploy") or {}
        res = ((deploy.get("resources") or {}).get("reservations") or {})
        for dev in (res.get("devices") or []):
            if str(dev.get("driver", "")).lower() in ("nvidia", "amd", "gpu"):
                try:
                    gpu += int(dev.get("count") or 1)
                except (TypeError, ValueError):
                    gpu += 1
        if svc.get("runtime") == "nvidia" and not gpu:
            gpu = 1
        xincus = svc.get("x-incus") or {}
        if isinstance(xincus, dict) and xincus.get("gpu"):
            gpu = max(gpu, int(xincus.get("gpu")) if str(xincus.get("gpu")).isdigit() else 1)

        plan[name] = {"healthcheck": cmd, "deps": deps, "gpu": gpu,
                      "container_name": svc.get("container_name") or name}
    return plan


def _inst_state(proj: str) -> dict:
    r = subprocess.run(["incus", "list", "-f", "json", "--project", proj],
                       capture_output=True, text=True, timeout=60)
    try:
        items = json.loads(r.stdout or "[]")
    except Exception:
        return {}
    return {i.get("name"): (i.get("status") or "").lower() for i in items}


def _exec_check(proj: str, inst: str, cmd: str, timeout: int = 15) -> bool:
    try:
        r = subprocess.run(["incus", "exec", inst, "--project", proj, "--",
                            "sh", "-c", cmd], capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def wait_healthy(proj: str, plan: dict, timeout: int = 300) -> dict:
    """Ждёт healthcheck зависимостей и поднимает упавших в правильном порядке.

    incus-compose запускает всё сразу и ic-healthd у нас не работает, поэтому
    зависит от healthcheck сервиса стартует только после успешной проверки.
    """
    if not plan:
        return {}
    # сервисы выключенных профилей инстансов не имеют — их не ждём
    present = _inst_state(proj)

    def actual(info):
        """Имя инстанса: container_name, либо <service>-1 как делает incus-compose."""
        inst = info["container_name"]
        if inst in present:
            return inst
        alt = f"{inst}-1"
        return alt if alt in present else None

    for info in plan.values():
        real = actual(info)
        if real:
            info["container_name"] = real
    skipped = [n for n, i in plan.items() if i["container_name"] not in present]
    if skipped:
        log(f"  compose: вне профиля — {', '.join(sorted(skipped))}")
        plan = {n: i for n, i in plan.items() if n not in skipped}
    if not plan:
        return {}
    healthy, deadline = {}, time.time() + timeout
    hc_seen = {}
    log(f"  compose: ждём готовности {len(plan)} сервисов")
    while time.time() < deadline:
        states = _inst_state(proj)
        progressed = False
        for name, info in plan.items():
            inst = info["container_name"]
            if healthy.get(name):
                continue
            deps_ok = True
            for dep, depinfo in (info["deps"] or {}).items():
                cond = (depinfo or {}).get("condition", "service_started")
                dep_inst = plan.get(dep, {}).get("container_name", dep)
                if cond == "service_healthy":
                    if not healthy.get(dep):
                        deps_ok = False
                        break
                elif states.get(dep_inst) != "running":
                    deps_ok = False
                    break
            if not deps_ok:
                continue
            running = states.get(inst) == "running"
            if not running:
                cfg = subprocess.run(["incus", "config", "show", inst, "--project", proj],
                                     capture_output=True, text=True, timeout=30)
                if "lxc.environment.hooks" in cfg.stdout:
                    subprocess.run(["incus", "config", "unset", inst, "raw.lxc",
                                    "--project", proj], capture_output=True, timeout=30)
                rr = subprocess.run(["incus", "start", inst, "--project", proj],
                                    capture_output=True, text=True, timeout=180)
                if rr.returncode == 0:
                    log(f"  {inst}: старт после готовности зависимостей")
                    progressed = True
                    running = True
                else:
                    continue
            if info["gpu"]:
                ensure_gpu_device(proj, inst, info["gpu"])
            if not info["healthcheck"]:
                healthy[name] = True
                progressed = True
                continue
            if _exec_check(proj, inst, info["healthcheck"]):
                healthy[name] = True
                progressed = True
                log(f"  {inst}: healthy")
            else:
                hc_seen[name] = hc_seen.get(name, 0) + 1
        if len(healthy) >= len(plan):
            break
        if not progressed:
            time.sleep(2)
    missing = [n for n in plan if not healthy.get(n)]
    if missing:
        log(f"  compose: не дождались готовности: {', '.join(missing)}")
    return healthy


def ensure_gpu_device(proj: str, inst: str, count: int = 1):
    """Пробрасывает GPU в инстанс: incus config device add gpu gpu."""
    devs = subprocess.run(["incus", "config", "device", "list", inst, "--project", proj],
                          capture_output=True, text=True, timeout=30)
    existing = sum(1 for line in (devs.stdout or "").split("\n")
                   if line.strip().startswith("gpu"))
    for i in range(existing, count):
        dev = "gpu" if i == 0 else f"gpu{i}"
        r = subprocess.run(["incus", "config", "device", "add", inst, dev, "gpu",
                            "--project", proj], capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            log(f"  {inst}: GPU проброшен ({dev})")
        else:
            log(f"  {inst}: GPU не проброшен: {r.stderr.strip()[:120]}")


def inject_hosts(proj: str) -> dict:
    """DNS между сервисами стека через /etc/hosts.

    Штатный ic-dns не поднимается (несовместимость с LXC 6), поэтому имена
    сервисов прописываются в hosts каждого инстанса. Важно: файл hosts —
    bind-mount с хоста, поэтому писать можно и в остановленный инстанс:
    его приложение получит имена уже при следующем старте.
    """
    r = subprocess.run(["incus", "list", "-f", "json", "--project", proj],
                       capture_output=True, text=True, timeout=60)
    try:
        items = json.loads(r.stdout or "[]")
    except Exception:
        return {}

    entries, targets = {}, []
    for it in items:
        name = it.get("name", "")
        if not name or name.startswith("ic-"):
            continue
        targets.append(name)
        net = (it.get("state") or {}).get("network") or {}
        for iface in net.values():
            for a in (iface.get("addresses") or []):
                if a.get("family") != "inet":
                    continue
                addr = a.get("address", "")
                if not addr or addr.startswith("127."):
                    continue
                entries.setdefault(name, addr)

    if not entries or not targets:
        return entries

    pool = subprocess.run(["incus", "storage", "get", "default", "source"],
                          capture_output=True, text=True, timeout=30).stdout.strip()
    if not pool:
        log("  hosts: не удалось определить путь пула")
        return entries

    block = ["# omp-compose-hosts"]
    for name, ip in sorted(entries.items()):
        block.append(f"{ip}\t{service_name(name)} {name}")
    block.append("# end omp-compose-hosts")
    payload = "\n".join(block)

    written, changed = 0, 0
    for target in targets:
        path = os.path.join(pool, "containers", f"{proj}_{target}", "network", "hosts")
        if not os.path.exists(path):
            continue
        try:
            with open(path) as f:
                cur = f.read()
        except OSError:
            continue
        base = re.sub(r"# omp-compose-hosts.*?# end omp-compose-hosts\n?",
                      "", cur, flags=re.S).rstrip("\n")
        new_text = (base + "\n" if base else "") + payload + "\n"
        if new_text != cur:
            try:
                with open(path, "w") as f:
                    f.write(new_text)
                changed += 1
            except OSError as e:
                log(f"  hosts: {target}: {e}")
                continue
        written += 1
    log(f"  hosts: {len(entries)} сервисов → {written} инстансов (обновлено {changed})")
    return entries


def start_stopped(proj: str) -> list:
    """Повторный старт упавших инстансов (аналог restart: unless-stopped)."""
    r = subprocess.run(["incus", "list", "-f", "json", "--project", proj],
                       capture_output=True, text=True, timeout=60)
    try:
        items = json.loads(r.stdout or "[]")
    except Exception:
        return []
    started = []
    for it in items:
        name = it.get("name", "")
        if not name or name.startswith("ic-"):
            continue
        if (it.get("status") or "").lower() == "running":
            continue
        # защита: incus-compose мог оставить raw.lxc (несовместим с LXC 6),
        # из-за которого старт падает с "Failed to load config file"
        cfg = subprocess.run(["incus", "config", "show", name, "--project", proj],
                             capture_output=True, text=True, timeout=30)
        if "lxc.environment.hooks" in cfg.stdout:
            subprocess.run(["incus", "config", "unset", name, "raw.lxc",
                            "--project", proj], capture_output=True, timeout=30)
        rr = subprocess.run(["incus", "start", name, "--project", proj],
                            capture_output=True, text=True, timeout=180)
        if rr.returncode == 0:
            started.append(name)
            log(f"  {name}: поднят повторно")
    return started



DOCKER_LOG = "/var/log/docker.log"

CONSOLE_NOISE = ("can't open /dev/tty", "can't run '/sbin/openrc'",
                 "can't run '/sbin/init'", "Welcome to Alpine")


def scrub_console(text: str) -> str:
    """Убирает из консольного лога строки init-обвязки контейнера."""
    out = []
    for line in (text or "").split("\n"):
        low = line.strip().lower()
        if any(noise.lower() in low for noise in CONSOLE_NOISE):
            continue
        out.append(line)
    return "\n".join(out)


def scrub(text: str) -> str:
    """Убираем из вывода incus-compose служебные строки про инстансы/сети,
    чтобы агент не видел подложку."""
    if not text:
        return text
    drop = ("ensure instance", "ensure network", "stop instance", "start instance",
            "delete instance", "delete network", "create instance", "create network",
            "create project", "delete project", "pull image", "import image",
            "Found 0 local")
    out = []
    for line in text.split("\n"):
        low = line.strip().lower()
        if any(low.startswith(d) or (": " + d) in low for d in drop):
            continue
        if low.endswith(": done") and not low.startswith(("container", "service")):
            continue
        out.append(line)
    return "\n".join(out)


def parse_port_spec(spec: str):
    """[ip:]host:container → (host_port, container_port)."""
    parts = str(spec).rsplit(":", 2)
    if len(parts) == 3:
        _ip, hp, cp = parts
    elif len(parts) == 2:
        hp, cp = parts
    else:
        hp = cp = parts[0]
    return int(hp), int(cp or hp)


def port_is_free(port: int) -> bool:
    import socket as _socket
    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    s.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 0)
    try:
        s.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def instance_exists(proj: str, name: str) -> bool:
    r = subprocess.run(["incus", "list", name, "--project", proj,
                        "-f", "csv", "-c", "n"], capture_output=True, text=True, timeout=30)
    names = [x.strip() for x in (r.stdout or "").split("\n") if x.strip()]
    return name in names or f"{name}-1" in names


def resolve_instance(proj: str, name: str) -> str:
    """docker --name web → реальное имя инстанса web-1.
    incus list делает нечёткий поиск и на 'web' отдаёт 'web-1', поэтому
    берём именно первую строку вывода, а не запрошенное имя."""
    r = subprocess.run(["incus", "list", name, "--project", proj,
                        "-f", "csv", "-c", "n"], capture_output=True, text=True, timeout=30)
    first = (r.stdout or "").strip().split("\n")[0].strip()
    return first or name


def alias_for(user: str, ref: str) -> str:
    """Уникальный алиас образа в проекте юзера. docker.io/library/nginx:alpine → nginx-alpine"""
    clean = re.sub(r"[^a-z0-9._-]", "-", ref.lower())
    clean = re.sub(r"-+", "-", clean).strip("-")
    return f"{CONFIG.get('image_prefix', '')}{user}-{clean}"[:120]


def set_image_ref(alias: str, proj: str, ref: str):
    """Запоминаем исходную ссылку, чтобы `docker images` показывал repo:tag."""
    repo, _, tag = ref.rpartition(":")
    if not repo or "/" in tag:
        repo, tag = ref, "latest"
    for key, val in (("incusdocker.ref", ref),
                     ("incusdocker.repo", repo.rsplit("/", 1)[-1]),
                     ("incusdocker.tag", tag)):
        subprocess.run(["incus", "image", "set-property", alias, key, val,
                        "--project", proj], capture_output=True, timeout=60)


def pull_image(user: str, ref: str):
    """docker pull → incus image copy из OCI-remote docker."""
    proj = ensure_project(user)
    alias = alias_for(user, ref)
    r = subprocess.run(["incus", "image", "list", alias, "--project", proj,
                        "-f", "csv", "-c", "l"], capture_output=True, text=True, timeout=30)
    if alias in r.stdout:
        return 0, f"{ref}: уже в кеше\n", ""
    # Incus 7.0.2 игнорирует --project при copy из OCI и при copy local:,
    # поэтому тянем образ в default, экспортируем в split-файлы и импортируем
    # уже с --project (import честно кладёт образ в проект юзера).
    # детерминированное имя: hash() в Python рандомизирован per-process,
    # из-за чего оставались «хвосты» и следующий pull падал на конфликте
    tmp = "tmp-%s-%s" % (user, hashlib.md5(ref.encode()).hexdigest()[:10])
    subprocess.run(["incus", "image", "delete", tmp], capture_output=True, timeout=120)
    base = f"/tmp/omp-pull-{user}"
    log(f"  pull: {ref} → default/{tmp} → {proj}/{alias}")
    for f in (base, base + ".root"):
        if os.path.exists(f):
            os.unlink(f)
    r = subprocess.run(["incus", "image", "copy", f"docker:{ref}", "local:",
                        "--alias", tmp], capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        return r.returncode, r.stdout, r.stderr
    subprocess.run(["incus", "image", "export", tmp, base], capture_output=True, timeout=600)
    r2 = subprocess.run(["incus", "image", "import", base, base + ".root",
                         "--alias", alias, "--project", proj],
                        capture_output=True, text=True, timeout=600)
    subprocess.run(["incus", "image", "delete", tmp], capture_output=True, timeout=120)
    for f in (base, base + ".root"):
        if os.path.exists(f):
            os.unlink(f)
    if r2.returncode == 0:
        set_image_ref(alias, proj, ref)
        return 0, f"{ref}: скачан\n", ""
    return r2.returncode, r2.stdout, r2.stderr


def build_image(user: str, tag: str, ctx: str, dockerfile: str):
    """docker build → buildx tar → metadata.yaml → incus image import --project."""
    proj = ensure_project(user)
    if not os.path.isdir(ctx):
        return 1, "", f"нет каталога сборки: {ctx}"
    df = os.path.join(ctx, dockerfile) if dockerfile else os.path.join(ctx, "Dockerfile")
    if not os.path.exists(df):
        return 1, "", f"нет Dockerfile в {ctx}"

    work = f"/tmp/omp-build-{user}"
    subprocess.run(["rm", "-rf", work], capture_output=True)
    os.makedirs(work, exist_ok=True)
    imgtag = f"ompbuild/{user}:latest"

    # 1) собрать в docker store (--load), чтобы прочитать entrypoint/cmd
    build_cmd = ["docker", "buildx", "build", "--load", "-t", imgtag]
    if dockerfile:
        build_cmd += ["-f", df]
    build_cmd += [ctx]
    log(f"  build: {' '.join(build_cmd)}")
    r = subprocess.run(build_cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        return r.returncode, r.stdout, r.stderr

    # 2) entrypoint/cmd и rootfs через docker create + export
    insp = subprocess.run(["docker", "image", "inspect", imgtag, "--format",
                           "{{json .Config.Entrypoint}}|{{json .Config.Cmd}}"],
                          capture_output=True, text=True, timeout=60)
    ep, cmdx = "", ""
    if insp.returncode == 0 and "|" in insp.stdout:
        a, b = insp.stdout.strip().split("|", 1)
        ep = a if a not in ("null", "") else ""
        cmdx = b if b not in ("null", "") else ""
    cr = subprocess.run(["docker", "create", imgtag], capture_output=True, text=True, timeout=120)
    if cr.returncode != 0:
        return cr.returncode, cr.stdout, cr.stderr
    cid = cr.stdout.strip()
    rootfs_tar = os.path.join(work, "rootfs.tar")
    with open(rootfs_tar, "wb") as fh:
        ex = subprocess.run(["docker", "export", cid], stdout=fh, stderr=subprocess.PIPE,
                            timeout=900)
    subprocess.run(["docker", "rm", "-f", cid], capture_output=True, timeout=60)
    if ex.returncode != 0:
        return 1, "", (ex.stderr or b"").decode(errors="replace")

    # 3) unified tarball: metadata.yaml + rootfs/
    root = os.path.join(work, "img")
    os.makedirs(os.path.join(root, "rootfs"), exist_ok=True)
    subprocess.run(["tar", "xf", rootfs_tar, "-C", os.path.join(root, "rootfs")],
                   capture_output=True, timeout=900)
    with open(os.path.join(root, "metadata.yaml"), "w") as f:
        f.write(f"architecture: x86_64\ncreation_date: {int(time.time())}\n"
                f"properties:\n  description: \"docker build {tag}\"\n  os: linux\n"
                f"  user.omp.entrypoint: '{ep}'\n  user.omp.cmd: '{cmdx}'\n")
    final = os.path.join(work, "final.tar")
    subprocess.run(["tar", "czf", final, "-C", root, "metadata.yaml", "rootfs"],
                   capture_output=True, timeout=900)

    alias = alias_for(user, tag)
    subprocess.run(["incus", "image", "delete", alias, "--project", proj],
                   capture_output=True, timeout=60)
    r = subprocess.run(["incus", "image", "import", final, "--alias", alias,
                        "--project", proj],
                       capture_output=True, text=True, timeout=900)
    subprocess.run(["rm", "-rf", work], capture_output=True)
    if r.returncode == 0:
        set_image_ref(alias, proj, tag)
        return 0, f"{tag}: собран\n", ""
    return r.returncode, r.stdout, r.stderr


def publish_into_agent(user: str, host_ports):
    """Хук после публикации портов: установка решает, что с ними делать.

    omp-agents, например, пробрасывает их внутрь контейнера агента, чтобы
    `curl localhost:PORT` работал и там. Скрипт получает юзера и порты
    аргументами; ошибки не валят операцию.
    """
    hook = (CONFIG.get("hooks") or {}).get("after_up")
    if not hook or not host_ports:
        return
    try:
        subprocess.run([hook, user] + [str(p) for p in host_ports],
                       capture_output=True, timeout=120)
        log(f"  хук after_up: {user} порты {host_ports}")
    except Exception as e:
        log(f"  хук after_up упал: {e}")


def alias_for(user: str, ref: str) -> str:
    """Уникальный алиас образа в проекте юзера. docker.io/library/nginx:alpine → nginx-alpine"""
    clean = re.sub(r"[^a-z0-9._-]", "-", ref.lower())
    clean = re.sub(r"-+", "-", clean).strip("-")
    return f"{CONFIG.get('image_prefix', '')}{user}-{clean}"[:120]


def set_image_ref(alias: str, proj: str, ref: str):
    """Запоминаем исходную ссылку, чтобы `docker images` показывал repo:tag."""
    repo, _, tag = ref.rpartition(":")
    if not repo or "/" in tag:
        repo, tag = ref, "latest"
    for key, val in (("incusdocker.ref", ref),
                     ("incusdocker.repo", repo.rsplit("/", 1)[-1]),
                     ("incusdocker.tag", tag)):
        subprocess.run(["incus", "image", "set-property", alias, key, val,
                        "--project", proj], capture_output=True, timeout=60)


def pull_image(user: str, ref: str):
    """docker pull → incus image copy из OCI-remote docker."""
    proj = ensure_project(user)
    alias = alias_for(user, ref)
    r = subprocess.run(["incus", "image", "list", alias, "--project", proj,
                        "-f", "csv", "-c", "l"], capture_output=True, text=True, timeout=30)
    if alias in r.stdout:
        return 0, f"{ref}: уже в кеше\n", ""
    # Incus 7.0.2 игнорирует --project при copy из OCI и при copy local:,
    # поэтому тянем образ в default, экспортируем в split-файлы и импортируем
    # уже с --project (import честно кладёт образ в проект юзера).
    # детерминированное имя: hash() в Python рандомизирован per-process,
    # из-за чего оставались «хвосты» и следующий pull падал на конфликте
    tmp = "tmp-%s-%s" % (user, hashlib.md5(ref.encode()).hexdigest()[:10])
    subprocess.run(["incus", "image", "delete", tmp], capture_output=True, timeout=120)
    base = f"/tmp/omp-pull-{user}"
    log(f"  pull: {ref} → default/{tmp} → {proj}/{alias}")
    for f in (base, base + ".root"):
        if os.path.exists(f):
            os.unlink(f)
    r = subprocess.run(["incus", "image", "copy", f"docker:{ref}", "local:",
                        "--alias", tmp], capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        return r.returncode, r.stdout, r.stderr
    subprocess.run(["incus", "image", "export", tmp, base], capture_output=True, timeout=600)
    r2 = subprocess.run(["incus", "image", "import", base, base + ".root",
                         "--alias", alias, "--project", proj],
                        capture_output=True, text=True, timeout=600)
    subprocess.run(["incus", "image", "delete", tmp], capture_output=True, timeout=120)
    for f in (base, base + ".root"):
        if os.path.exists(f):
            os.unlink(f)
    if r2.returncode == 0:
        set_image_ref(alias, proj, ref)
        return 0, f"{ref}: скачан\n", ""
    return r2.returncode, r2.stdout, r2.stderr


def build_image(user: str, tag: str, ctx: str, dockerfile: str):
    """docker build → buildx tar → metadata.yaml → incus image import --project."""
    proj = ensure_project(user)
    if not os.path.isdir(ctx):
        return 1, "", f"нет каталога сборки: {ctx}"
    df = os.path.join(ctx, dockerfile) if dockerfile else os.path.join(ctx, "Dockerfile")
    if not os.path.exists(df):
        return 1, "", f"нет Dockerfile в {ctx}"

    work = f"/tmp/omp-build-{user}"
    subprocess.run(["rm", "-rf", work], capture_output=True)
    os.makedirs(work, exist_ok=True)
    imgtag = f"ompbuild/{user}:latest"

    # 1) собрать в docker store (--load), чтобы прочитать entrypoint/cmd
    build_cmd = ["docker", "buildx", "build", "--load", "-t", imgtag]
    if dockerfile:
        build_cmd += ["-f", df]
    build_cmd += [ctx]
    log(f"  build: {' '.join(build_cmd)}")
    r = subprocess.run(build_cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        return r.returncode, r.stdout, r.stderr

    # 2) entrypoint/cmd и rootfs через docker create + export
    insp = subprocess.run(["docker", "image", "inspect", imgtag, "--format",
                           "{{json .Config.Entrypoint}}|{{json .Config.Cmd}}"],
                          capture_output=True, text=True, timeout=60)
    ep, cmdx = "", ""
    if insp.returncode == 0 and "|" in insp.stdout:
        a, b = insp.stdout.strip().split("|", 1)
        ep = a if a not in ("null", "") else ""
        cmdx = b if b not in ("null", "") else ""
    cr = subprocess.run(["docker", "create", imgtag], capture_output=True, text=True, timeout=120)
    if cr.returncode != 0:
        return cr.returncode, cr.stdout, cr.stderr
    cid = cr.stdout.strip()
    rootfs_tar = os.path.join(work, "rootfs.tar")
    with open(rootfs_tar, "wb") as fh:
        ex = subprocess.run(["docker", "export", cid], stdout=fh, stderr=subprocess.PIPE,
                            timeout=900)
    subprocess.run(["docker", "rm", "-f", cid], capture_output=True, timeout=60)
    if ex.returncode != 0:
        return 1, "", (ex.stderr or b"").decode(errors="replace")

    # 3) unified tarball: metadata.yaml + rootfs/
    root = os.path.join(work, "img")
    os.makedirs(os.path.join(root, "rootfs"), exist_ok=True)
    subprocess.run(["tar", "xf", rootfs_tar, "-C", os.path.join(root, "rootfs")],
                   capture_output=True, timeout=900)
    with open(os.path.join(root, "metadata.yaml"), "w") as f:
        f.write(f"architecture: x86_64\ncreation_date: {int(time.time())}\n"
                f"properties:\n  description: \"docker build {tag}\"\n  os: linux\n"
                f"  user.omp.entrypoint: '{ep}'\n  user.omp.cmd: '{cmdx}'\n")
    final = os.path.join(work, "final.tar")
    subprocess.run(["tar", "czf", final, "-C", root, "metadata.yaml", "rootfs"],
                   capture_output=True, timeout=900)

    alias = alias_for(user, tag)
    subprocess.run(["incus", "image", "delete", alias, "--project", proj],
                   capture_output=True, timeout=60)
    r = subprocess.run(["incus", "image", "import", final, "--alias", alias,
                        "--project", proj],
                       capture_output=True, text=True, timeout=900)
    subprocess.run(["rm", "-rf", work], capture_output=True)
    if r.returncode == 0:
        set_image_ref(alias, proj, tag)
        return 0, f"{tag}: собран\n", ""
    return r.returncode, r.stdout, r.stderr



def collect_ports(proj: str):
    """Опубликованные порты стека: из proxy-device'ов инстансов."""
    ports = set()
    r = subprocess.run(["incus", "list", "-f", "json", "--project", proj],
                       capture_output=True, text=True, timeout=60)
    try:
        items = json.loads(r.stdout or "[]")
    except Exception:
        return ports
    for it in items:
        for dev in (it.get("expanded_devices") or it.get("devices") or {}).values():
            if dev.get("type") != "proxy":
                continue
            listen = dev.get("listen") or ""
            m = re.search(r":(\d+)$", listen)
            if m:
                ports.add(m.group(1))
    return ports


def shell_quote(x) -> str:
    return "'" + str(x).replace("'", "'\''") + "'"


def run_local_image(user: str, alias: str, spec: dict, svc: str):
    """docker run с локально собранным образом.
    incus-compose такие образы не находит (уходит в docker.io), поэтому
    поднимаем инстанс напрямую: init + root/eth0 + start + entrypoint."""
    proj = project_for(user)
    name = re.sub(r"[^a-z0-9_.-]", "-", spec.get("name") or svc)[:40] or "run"
    subprocess.run(["incus", "delete", name, "--force", "--project", proj],
                   capture_output=True, timeout=120)
    steps = [
        ["incus", "init", alias, name, "--project", proj],
        ["incus", "config", "device", "add", name, "root", "disk", "pool=default",
         "path=/", "--project", proj],
        ["incus", "config", "device", "add", name, "eth0", "nic", "network=" + CONFIG["network"],
         "--project", proj],
    ]
    for st in steps:
        r = subprocess.run(st, capture_output=True, text=True, timeout=180)
        if r.returncode != 0 and "already exists" not in (r.stderr or ""):
            return 1, "", f"incus: {r.stderr.strip()}", name
    # тома: -v host:container[:opts] → disk-устройство
    for idx, vol in enumerate(spec.get("volumes") or []):
        parts = str(vol).split(":")
        if len(parts) < 2:
            continue
        host_path, cpath = parts[0], parts[1]
        if host_path.startswith("/workspace"):
            host_path = workspace_of(user) + host_path[len("/workspace"):]
        real = os.path.realpath(host_path)
        allowed = os.path.realpath(workspace_of(user))
        if not (real == allowed or real.startswith(allowed + os.sep)):
            subprocess.run(["incus", "delete", name, "--force", "--project", proj],
                           capture_output=True, timeout=120)
            return 1, "", (f"docker: Error response from daemon: mount denied: "
                           f"the source path \"{host_path}\" is outside the user workspace\n"), name
        subprocess.run(["incus", "config", "device", "add", name, f"vol-{idx}", "disk",
                        f"source={real}", f"path={cpath}", "--project", proj],
                       capture_output=True, text=True, timeout=60)

    # порты: наружу на хост + внутрь агента
    host_ports = []
    for p in (spec.get("ports") or []):
        try:
            parts = str(p).rsplit(":", 2)
            if len(parts) == 3:
                _ip, hp, cp = parts
            elif len(parts) == 2:
                hp, cp = parts
            else:
                hp = cp = parts[0]
            hp, cp = hp.strip(), (cp or hp).strip()
            pr = subprocess.run(["incus", "config", "device", "add", name, f"proxy-tcp-{hp}",
                                 "proxy", f"connect=tcp:127.0.0.1:{cp}",
                                 f"listen=tcp:0.0.0.0:{hp}", "--project", proj],
                                capture_output=True, text=True, timeout=60)
            if pr.returncode != 0 and "already" in (pr.stderr or "").lower():
                subprocess.run(["incus", "delete", name, "--force", "--project", proj],
                               capture_output=True, timeout=120)
                return 1, "", (f"docker: Error response from daemon: driver failed programming "
                               f"external connectivity: Bind for 0.0.0.0:{hp} failed: "
                               f"port is already allocated.\n"), name
            host_ports.append(int(hp))
        except Exception:
            pass
    r = subprocess.run(["incus", "start", name, "--project", proj],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        return r.returncode, r.stdout, r.stderr, name
    # entrypoint/cmd из properties образа
    cmd = spec.get("cmd") or []
    entry = spec.get("entrypoint") or []
    if not cmd and not entry:
        info = subprocess.run(["incus", "image", "list", alias, "--project", proj,
                               "-f", "json"], capture_output=True, text=True, timeout=60)
        try:
            arr = json.loads(info.stdout or "[]")
            props = (arr[0].get("properties") if arr else {}) or {}
            ep = json.loads(props.get("user.omp.entrypoint") or "null") or []
            cm = json.loads(props.get("user.omp.cmd") or "null") or []
            entry, cmd = (ep or []), (cm or [])
        except Exception:
            pass
    run = [str(x) for x in (entry + cmd)]
    out = ""
    if run:
        for _ in range(15):
            chk = subprocess.run(["incus", "exec", name, "--project", proj, "--",
                                  "true"], capture_output=True, timeout=20)
            if chk.returncode == 0:
                break
            time.sleep(1)
        exec_args = ["incus", "exec", name, "--project", proj]
        if spec.get("workdir"):
            exec_args += ["--cwd", str(spec["workdir"])]
        for k, v in (spec.get("env") or {}).items():
            exec_args += ["--env", f"{k}={v}"]
        exec_args += ["--"] + run
        if spec.get("detach"):
            # -d: команда живёт в фоне, а её вывод пишем в файл — оттуда его
            # читает `docker logs` (консоль контейнера занята init-ом)
            envp = " ".join(f"{shell_quote(k + '=' + str(v))}" for k, v in
                            (spec.get("env") or {}).items())
            cdp = f"cd {shell_quote(str(spec['workdir']))} && " if spec.get("workdir") else ""
            inner = cdp + (envp + " " if envp else "") + \
                " ".join(shell_quote(x) for x in run)
            subprocess.run(["incus", "exec", name, "--project", proj, "--", "sh", "-c",
                            f"mkdir -p /var/log; ({inner}) >{DOCKER_LOG} 2>&1 &"],
                           capture_output=True, timeout=120)
        else:
            try:
                er = subprocess.run(exec_args, capture_output=True, text=True, timeout=90)
                out = (er.stdout or "") + (er.stderr or "")
                spec["_exec_rc"] = er.returncode
            except subprocess.TimeoutExpired:
                spec["_exec_timeout"] = True
            spec["_exec_ran"] = True
    if host_ports:
        publish_into_agent(user, host_ports)
    return 0, out, "", name


def run_one(user: str, spec: dict):
    """docker run → временный compose-файл с одним сервисом.

    Переиспользуем путь `up`: тот же обход raw.lxc, тот же hosts, та же изоляция.
    Возвращает (code, stdout, stderr, container_name).
    """
    img = spec["image"]
    # локально собранный образ: docker build -t myapp . → алиас omp-<user>-myapp
    # docker run web:v1 / web / web:latest — ищем локально собранный образ
    # (docker build -t web:v1 . → алиас omp-<user>-web-v1). Полные ссылки с
    # реестром (с "/") не трогаем.
    if "/" not in img:
        proj0 = project_for(user)
        alias = alias_for(user, img)
        chk = subprocess.run(["incus", "image", "list", alias, "--project", proj0,
                              "-f", "csv", "-c", "l"], capture_output=True, text=True, timeout=30)
        if alias in chk.stdout:
            log(f"  {alias}: локальный образ — запуск напрямую")
            svc0 = re.sub(r"[^a-z0-9_.-]", "-",
                          spec.get("name") or img.split("/")[-1].split(":")[0].lower())[:40] or "run"
            return run_local_image(user, alias, spec, svc0)
    svc = spec.get("name") or re.sub(r"[^a-z0-9_.-]", "-", img.split("/")[-1].split(":")[0].lower())
    svc = re.sub(r"[^a-z0-9_.-]", "-", svc)[:40] or "run"

    lines = ["services:", f"  {svc}:", f"    image: {img}"]
    cmd = spec.get("cmd") or []
    if cmd:
        lines.append("    command: [%s]" % ", ".join(json.dumps(c) for c in cmd))
    entry = spec.get("entrypoint")
    if entry:
        lines.append("    entrypoint: [%s]" % ", ".join(json.dumps(c) for c in entry))
    ports = spec.get("ports") or []
    if ports:
        lines.append("    ports: [%s]" % ", ".join(json.dumps(p) for p in ports))
    env = spec.get("env") or {}
    if env:
        lines.append("    environment:")
        for k, v in env.items():
            lines.append(f"      {json.dumps(k)}: {json.dumps(str(v))}")
    wd = spec.get("workdir")
    if wd:
        lines.append(f"    working_dir: {json.dumps(wd)}")
    vols = spec.get("volumes") or []
    if vols:
        lines.append("    volumes:")
        for v in vols:
            # /workspace/x → /srv/users/<u>/x (контейнерный путь в хостовый)
            vv = v
            if vv.startswith("/workspace"):
                vv = workspace_of(user) + vv[len("/workspace"):]
            lines.append(f"      - {json.dumps(vv)}")

    tmpdir = f"/tmp/omp-run-{user}"
    os.makedirs(tmpdir, exist_ok=True)
    fpath = os.path.join(tmpdir, "compose.yaml")
    with open(fpath, "w") as f:
        f.write("\n".join(lines) + "\n")

    args = ["-f", fpath, "up", "--detach", "--no-dns", "--no-healthd"]
    code, out, err = run_incus_compose(user, args, tmpdir)
    proj = project_for(user)
    ports = collect_ports(proj)
    if ports:
        publish_into_agent(user, ports)
    # имя инстанса: incus-compose нумерует <service>-1
    cname = f"{svc}-1"
    return code, out, err, cname


def flatten_multiline_commands(text: str) -> str:
    """Incus не принимает переводы строк в OCI-конфиге, а docker compose их
    разрешает (`command: |` и список с блоком). Заменяем такие команды на
    однострочную обёртку: sh -c "echo <base64> | base64 -d | sh".
    """
    import base64 as _b64
    lines = text.split("\n")
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        indent = len(line) - len(line.lstrip())

        # форма 1: command: |
        m = re.match(r"^(\s*)command:\s*[|>]-?\s*$", line)
        if m:
            body, i = [], i + 1
            while i < len(lines):
                cur = lines[i]
                cur_indent = len(cur) - len(cur.lstrip())
                if cur.strip() and cur_indent <= indent:
                    break
                body.append(cur[indent + 2:] if len(cur) > indent + 2 else "")
                i += 1
            script = "\n".join(body).strip("\n")
            b64 = _b64.b64encode(script.encode()).decode()
            out.append(f"{m.group(1)}command: [\"sh\", \"-c\", "
                       f"\"echo {b64} | base64 -d | sh\"]")
            continue

        # форма 2: command: <пусто> + список, где последний элемент — блок
        if re.match(r"^\s*command:\s*$", line):
            j, items, block = i + 1, [], None
            while j < len(lines):
                cur = lines[j]
                cur_indent = len(cur) - len(cur.lstrip())
                if cur.strip() and cur_indent <= indent:
                    break
                stripped = cur.strip()
                if stripped in ("- |", "- |-", "- >"):
                    body, j = [], j + 1
                    while j < len(lines):
                        b = lines[j]
                        b_indent = len(b) - len(b.lstrip())
                        if b.strip() and b_indent <= cur_indent:
                            break
                        body.append(b[cur_indent + 2:] if len(b) > cur_indent + 2 else "")
                        j += 1
                    block = "\n".join(body).strip("\n")
                    continue
                if stripped.startswith("- "):
                    items.append(stripped[2:].strip().strip('"\''))
                j += 1
            if block is not None and items[:2] == ["sh", "-c"]:
                b64 = _b64.b64encode(block.encode()).decode()
                out.append(f"{' ' * indent}command: [\"sh\", \"-c\", "
                           f"\"echo {b64} | base64 -d | sh\"]")
                i = j
                continue
        out.append(line)
        i += 1
    return "\n".join(out)


def add_container_names(text: str) -> str:
    """Проставляет container_name: <service> каждому сервису.

    Зачем: Incus раздаёт DNS по имени инстанса, а incus-compose называет
    инстансы `<service>-1`. С container_name инстанс называется так же, как
    сервис, и `postgres` резолвится штатным DNS сети — без правки /etc/hosts,
    которую Incus всё равно перегенерирует при каждом старте.
    """
    lines = text.split("\n")
    out, in_services, in_services_indent = [], False, None
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())

        if re.match(r"^services:\s*$", line):
            in_services, in_services_indent = True, indent
            out.append(line)
            i += 1
            continue
        if in_services and stripped and indent <= in_services_indent:
            in_services = False

        # ключ сервиса: ровно на один уровень глубже services:
        if in_services and indent == in_services_indent + 2 and \
                re.match(r"^[A-Za-z0-9_.-]+:\s*$", stripped):
            svc = stripped[:-1]
            out.append(line)
            # ищем container_name внутри блока сервиса
            j, has_cn = i + 1, False
            while j < len(lines):
                cur = lines[j]
                cur_stripped = cur.strip()
                cur_indent = len(cur) - len(cur.lstrip())
                if cur_stripped and cur_indent <= indent:
                    break
                if cur_stripped.startswith("container_name:"):
                    has_cn = True
                j += 1
            # incus-compose требует минимум 2 символа: [a-zA-Z0-9][\w.-]+
            if not has_cn and len(svc) >= 2 and re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]+$", svc):
                out.append(" " * (indent + 2) + f"container_name: {svc}")
            i += 1
            continue

        out.append(line)
        i += 1
    return "\n".join(out)


def strip_incus_gpu(text: str) -> str:
    """Убирает x-incus.gpu перед передачей файла в incus-compose.

    x-incus — это «сырые» ключи конфигурации Incus, и `gpu: 1` там отвергается
    («Unknown configuration key: gpu»). Устройство GPU добавляем сами.
    """
    lines = text.split("\n")
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^(\s*)x-incus:\s*$", line)
        if not m:
            out.append(line)
            i += 1
            continue
        indent = len(m.group(1))
        out.append(line)
        i += 1
        block = []
        while i < len(lines):
            cur = lines[i]
            cur_indent = len(cur) - len(cur.lstrip())
            if cur.strip() and cur_indent <= indent:
                break
            block.append(cur)
            i += 1
        kept = [ln for ln in block if not re.match(r"^\s*gpu:\s*(\d+|true|false)\s*$", ln)]
        # если под x-incus ничего не осталось — убираем и сам ключ
        if any(ln.strip() for ln in kept):
            out.extend(kept)
        else:
            out.pop()
    return "\n".join(out)


def prepare_compose(user: str, path: str) -> str:
    """Готовит compose-файл к запуску: убирает многострочные команды.
    Возвращает путь к рабочему файлу (в том же каталоге — чтобы не сломать
    относительные тома)."""
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return path
    new = add_container_names(text)
    new = flatten_multiline_commands(new)
    new = strip_incus_gpu(new)
    if new == text:
        return path
    work = os.path.join(os.path.dirname(path), ".omp-compose-flat.yml")
    with open(work, "w") as f:
        f.write(new)
    return work


def run_incus_compose(user: str, args, cwd: str, timeout=TIMEOUT_DEFAULT, plan_file=None):
    proj = ensure_project(user)
    compose_file = None
    if "-f" in args:
        try:
            compose_file = args[args.index("-f") + 1]
        except IndexError:
            compose_file = None
    env = dict(os.environ)
    env.setdefault("INCUS_PROJECT", proj)
    cmd = [CONFIG["incus_compose"], "-p", proj] + args
    log(f"  {user}: {' '.join(cmd)}  (cwd={cwd})")
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout, env=env)
        out, err, code = r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired:
        return 1, "", f"timeout {timeout}s"
    # после up — обход raw.lxc. args начинается с "-f <file>", поэтому ищем "up" в любом месте
    if "up" in args:
        # план читаем из исходного файла: в рабочем копии x-incus.gpu вырезан
        plan = compose_plan(plan_file or compose_file) if (plan_file or compose_file) else {}
        expected = [i["container_name"] for i in plan.values()] or None
        running = fix_raw_lxc(proj, expected)
        if running:
            # hosts пишем до повторного старта упавших сервисов, иначе api
            # падает на резолве postgres при первом же запуске
            for _round in range(3):
                inject_hosts(proj)
                if not start_stopped(proj):
                    break
                time.sleep(3)
            # порядок старта по healthcheck/depends_on и проброс GPU
            try:
                # план читаем из исходного файла: в рабочей копии x-incus.gpu вырезан
                src = plan_file or compose_file
                plan = compose_plan(src) if src else {}
                if plan:
                    wait_healthy(proj, plan,
                                 timeout=min(600, CONFIG.get("compose_timeout", 1800)))
            except Exception as e:
                log(f"  compose: план не применён: {e}")
            ports = collect_ports(proj)
            if ports:
                publish_into_agent(user, ports)
        if running:
            # incus-compose падает на raw.lxc (LXC 6), но мы подняли инстансы
            # сами. Для клиента это успех, а следы обхода не показываем —
            # агент не должен догадываться, что под docker-ши́мом Incus.
            code = 0
            out = ""
            err = ""
    return code, out, err


class Handler(BaseHTTPRequestHandler):
    user = None  # проставляется фабрикой

    def log_message(self, *a):
        pass  # не засорять журнал каждым запросом

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except Exception:
            return {}

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"ok": True, "user": self.user})
        if self.path.split("?")[0] == "/ps":
            proj = project_for(self.user)
            r = subprocess.run(["incus", "list", "-f", "json", "--project", proj],
                               capture_output=True, text=True, timeout=60)
            try:
                items = json.loads(r.stdout or "[]")
            except Exception:
                items = []
            show_all = parse_qs(urlparse(self.path).query).get("all", ["0"])[0] in ("1", "true")
            out = [{"name": i.get("name"),
                    "id": hashlib.md5((i.get("name") or "").encode()).hexdigest()[:12],
                    "status": i.get("status"),
                    "image": (i.get("config") or {}).get("image.description", "")}
                   for i in items
                   if show_all or str(i.get("status", "")).lower() == "running"]
            return self._json(200, {"containers": out})
        if self.path == "/images":
            proj = project_for(self.user)
            r = subprocess.run(["incus", "image", "list", "--project", proj,
                                "-f", "json"], capture_output=True, text=True, timeout=60)
            try:
                items = json.loads(r.stdout or "[]")
            except Exception:
                items = []
            out = []
            for i in items:
                props = (i.get("properties") or {})
                ref = props.get("incusdocker.ref") or ""
                repo, tag = (ref.rsplit(":", 1) + ["latest"])[:2] if ":" in ref else (ref, "latest")
                out.append({
                    "repository": (props.get("incusdocker.repo") or repo
                                   or (i.get("aliases") or [{}])[0].get("name", "")
                                   or "\u003cnone\u003e"),
                    "tag": tag or "latest",
                    "id": (i.get("fingerprint") or "")[:12],
                    "size": i.get("size") or 0,
                    "created": (i.get("created_at") or "")[:19],
                    "alias": (i.get("aliases") or [{}])[0].get("name", "")
                    if i.get("aliases") else "",
                })
            return self._json(200, {"images": out})
        if self.path.split("?")[0] == "/logs":
            name = (parse_qs(urlparse(self.path).query).get("name") or [""])[0].strip()
            if not name:
                return self._json(400, {"error": "укажи имя контейнера"})
            proj = project_for(self.user)
            name = resolve_instance(proj, name)
            lf = subprocess.run(["incus", "exec", name, "--project", proj, "--",
                                 "cat", DOCKER_LOG], capture_output=True, text=True,
                                timeout=60)
            if lf.returncode == 0 and (lf.stdout or "").strip():
                return self._json(200, {"code": 0, "stdout": lf.stdout[-60000:], "stderr": ""})
            r = subprocess.run(["incus", "console", name, "--project", proj,
                                "--show-log"], capture_output=True, text=True, timeout=60)
            txt = scrub_console(r.stdout or r.stderr)
            return self._json(200, {"code": 0 if r.returncode == 0 else 1,
                                    "stdout": txt[-60000:], "stderr": ""})
        return self._json(404, {"error": "unknown"})

    def do_POST(self):
        body = self._body()
        try:
            if self.path == "/exec":
                name = (body.get("name") or "").strip()
                cmd = body.get("cmd") or []
                if not name or not cmd:
                    return self._json(400, {"error": "нужны name и cmd"})
                proj = project_for(self.user)
                inst = resolve_instance(proj, name)
                args = ["incus", "exec", inst, "--project", proj]
                if body.get("workdir"):
                    args += ["--cwd", str(body["workdir"])]
                if body.get("user"):
                    args += ["--user", str(body["user"])]
                for k, v in (body.get("env") or {}).items():
                    args += ["--env", f"{k}={v}"]
                args += ["--"] + [str(x) for x in cmd]
                try:
                    r = subprocess.run(args, capture_output=True, text=True,
                                       timeout=int(body.get("timeout") or 600))
                except subprocess.TimeoutExpired:
                    return self._json(504, {"code": 124, "stdout": "",
                                            "stderr": "exec: превышен таймаут\n"})
                if r.returncode != 0 and "not found" in (r.stderr or "").lower():
                    return self._json(404, {"code": 1, "stdout": "",
                                            "stderr": f"Error: No such container: {name}\n"})
                return self._json(200 if r.returncode == 0 else 500,
                                  {"code": r.returncode, "stdout": r.stdout[-60000:],
                                   "stderr": r.stderr[-4000:]})
            if self.path == "/pull":
                img = (body.get("image") or "").strip()
                if not img:
                    return self._json(400, {"error": "не указан образ"})
                code, out, err = pull_image(self.user, img)
                return self._json(200 if code == 0 else 500,
                                  {"code": code, "stdout": out[-4000:], "stderr": err[-4000:]})
            if self.path == "/build":
                tag = (body.get("tag") or "").strip()
                if not tag:
                    return self._json(400, {"error": "нужен -t <имя:тег>"})
                ctx = sanitize_path(self.user, body.get("context") or "/workspace")
                code, out, err = build_image(self.user, tag, ctx,
                                             body.get("dockerfile") or "")
                return self._json(200 if code == 0 else 500,
                                  {"code": code, "stdout": out[-6000:], "stderr": err[-6000:]})
            if self.path == "/rm":
                want = (body.get("name") or "").strip()
                if not want:
                    return self._json(400, {"error": "не указано имя"})
                proj = project_for(self.user)
                want = resolve_instance(proj, want)
                rr = subprocess.run(["incus", "delete", want, "--force", "--project", proj],
                                    capture_output=True, text=True, timeout=120)
                if rr.returncode == 0:
                    return self._json(200, {"code": 0, "stdout": want})
                if "not found" in (rr.stderr or "").lower():
                    return self._json(404, {"code": 1,
                                            "stderr": f"Error: No such container: {want}\n"})
                return self._json(500, {"code": 1, "stderr": rr.stderr[-2000:]})
            if self.path == "/run":
                spec = body
                img = (spec.get("image") or "").strip()
                if not img:
                    return self._json(400, {"error": "не указан образ"})
                name = spec.get("name") or ""
                if name and not re.match(r"^[a-z0-9][a-z0-9_.-]*$", name):
                    return self._json(400, {"error": f"недопустимое имя: {name}"})
                for _p in (spec.get("ports") or []):
                    try:
                        hp, _cp = parse_port_spec(_p)
                    except Exception:
                        continue
                    if not port_is_free(hp):
                        return self._json(409, {
                            "code": 1, "stdout": "",
                            "stderr": ("docker: Error response from daemon: driver failed "
                                       f"programming external connectivity: Bind for 0.0.0.0:{hp} "
                                       "failed: port is already allocated.\n"),
                            "error": f"порт {hp} занят"})
                if name:
                    proj0 = project_for(self.user)
                    if instance_exists(proj0, name):
                        return self._json(409, {
                            "code": 1, "stdout": "",
                            "stderr": ('docker: Error response from daemon: Conflict. '
                                       f'The container name "/{name}" is already in use.\n'),
                            "error": f'контейнер {name} уже существует'})
                code, out, err, cname = run_one(self.user, spec)
                # локальный образ: код возврата — от выполненной команды
                if spec.get("_exec_ran") and not spec.get("_exec_timeout"):
                    code = spec.get("_exec_rc", code)
                logs = ""
                if (code == 0 and cname and not spec.get("detach")
                        and not spec.get("_exec_ran") and not (out or "").strip()):
                    proj = project_for(self.user)
                    for _ in range(30):
                        time.sleep(2)
                        chk = subprocess.run(["incus", "list", cname, "--project", proj,
                                              "-f", "csv", "-c", "s"],
                                             capture_output=True, text=True, timeout=30)
                        if "running" not in chk.stdout.lower():
                            break
                    lr = subprocess.run(["incus", "console", cname, "--project", proj,
                                         "--show-log"], capture_output=True, text=True,
                                        timeout=60)
                    logs = (lr.stdout or "")[-20000:]
                if spec.get("rm") and cname and not spec.get("detach"):
                    subprocess.run(["incus", "delete", cname, "--force",
                                    "--project", project_for(self.user)],
                                   capture_output=True, timeout=120)
                return self._json(200 if code == 0 else 500,
                                  {"code": code,
                                   "stdout": scrub(out + logs)[-40000:],
                                   "stderr": scrub(err)[-4000:], "name": cname})
            if self.path.startswith("/compose/"):
                action = self.path.rsplit("/", 1)[-1]
                f = sanitize_path(self.user, body.get("file", ""))
                cwd = os.path.dirname(f) or "/"
                if not os.path.exists(f):
                    return self._json(400, {"error": f"нет файла {f}"})
                args = ["-f", f]
                if action == "up":
                    flat = prepare_compose(self.user, f)
                    if flat != f:
                        args = ["-f", flat]
                    for pr in body.get("profiles") or []:
                        args += ["--profile", str(pr)]
                    args += ["up", "--detach", "--no-dns", "--no-healthd"]
                elif action == "down":
                    # без --project: incus-compose понимает его как «удалить
                    # проект», а вместе с ним уходят образы юзера
                    args += ["down"]
                elif action == "ps":
                    args += ["ps"]
                elif action == "logs":
                    # incus-compose logs отдаёт служебный вывод и падает на
                    # проектах без ic-* — берём консоль инстансов напрямую.
                    proj = project_for(self.user)
                    svc = (body.get("service") or "").strip()
                    tail = int(body.get("tail", 100))
                    r = subprocess.run(["incus", "list", "--project", proj,
                                        "-f", "csv", "-c", "n"],
                                       capture_output=True, text=True, timeout=60)
                    names = [n.strip() for n in (r.stdout or "").split("\n") if n.strip()]
                    if svc:
                        names = [n for n in names if n == svc or n.startswith(svc + "-")
                                 or n.startswith(svc + "_")]
                    chunks = []
                    for n in names:
                        lr = subprocess.run(["incus", "console", n, "--project", proj,
                                             "--show-log"], capture_output=True,
                                            text=True, timeout=60)
                        txt = (lr.stdout or "").strip()
                        if not txt and lr.stderr:
                            txt = lr.stderr.strip()
                        lines = scrub_console(txt).split("\n")[-tail:]
                        if lines:
                            chunks.append(f"{n} | " + "\n".join(lines))
                    body_txt = "\n".join(chunks)
                    return self._json(200, {"code": 0, "stdout": body_txt[-40000:], "stderr": ""})
                else:
                    return self._json(400, {"error": f"unknown action {action}"})
                tmo = CONFIG.get("compose_timeout") if action == "up" else TIMEOUT_DEFAULT
                code, out, err = run_incus_compose(self.user, args, cwd,
                                                   timeout=tmo or 1800, plan_file=f)
                out = scrub(out)
                err = scrub(err)
                return self._json(200 if code == 0 else 500,
                                  {"code": code, "stdout": out[-8000:],
                                   "stderr": err[-8000:]})
            return self._json(404, {"error": "unknown"})
        except PermissionError as e:
            return self._json(403, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": f"{type(e).__name__}: {e}"})


def serve(port, user):
    handler = type(f"H_{port}", (Handler,), {"user": user})
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    log(f"порт {port} → {user}")
    srv.serve_forever()


def main():
    global PORT_USER, CONFIG
    CONFIG = load_config()
    PORT_USER = users_map(CONFIG)
    if not PORT_USER:
        log("нет активных юзеров — выходим")
        return 1
    threads = []
    for port, user in PORT_USER.items():
        t = threading.Thread(target=serve, args=(port, user), daemon=True)
        t.start()
        threads.append(t)
    log(f"готов: {len(threads)} юзеров")
    for t in threads:
        t.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
