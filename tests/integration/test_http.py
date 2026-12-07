"""Интеграционные тесты HTTP-слоя брокера.

Поднимаем настоящий ThreadingHTTPServer на свободном порту, а вызовы
incus/incus-compose подменяем заглушкой. Цель — ловить 500 из-за ошибок
в обработчиках (такие ошибки не видит ни один юнит-тест).

Запуск: python3 -m unittest discover -s tests/integration -v
"""
import json
import os
import socket
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from incus_docker import broker  # noqa: E402

INSTANCES = [
    {"name": "web-1", "status": "Running", "config": {"image.description": "nginx"},
     "state": {"network": {"eth0": {"addresses": [
         {"family": "inet", "address": "10.10.10.5", "scope": "global"}]}}}},
    {"name": "db-1", "status": "Stopped", "config": {"image.description": "alpine"},
     "state": {"network": {}}},
]
IMAGES = [{
    "fingerprint": "abcdef0123456789",
    "size": 3_700_000,
    "created_at": "2026-12-01T10:00:00Z",
    "aliases": [{"name": "omp-kir-alpine-3.20"}],
    "properties": {"incusdocker.ref": "alpine:3.20",
                   "incusdocker.repo": "alpine",
                   "incusdocker.tag": "3.20"},
}]


class FakeProc:
    def __init__(self, out="", rc=0, err=""):
        self.stdout = out
        self.stderr = err
        self.returncode = rc


CALLS = []
POOL = ""


def fake_run(args, **kw):
    a = [str(x) for x in args]
    CALLS.append(a)
    if "cat" in a and "docker.log" in " ".join(a):
        if "db-1" in a:
            return FakeProc("", rc=1)   # у db-1 лог-файла нет
        return FakeProc("lifecycle-marker\n")
    if "exec" in a and "true" not in a:
        return FakeProc("", rc=3)
    joined = " ".join(a)
    csv = "-f" in a and "csv" in a
    if "image" in a and "list" in a:
        return FakeProc(json.dumps(IMAGES))
    if "incus" in a and "list" in a:
        # конкретное имя: incus list <name> возвращает только его
        for inst in INSTANCES:
            if inst["name"] in a and csv:
                return FakeProc(inst["name"] + "\n")
        if csv and any(x in ("n,s", "s", "n,status", "name,status") for x in a):
            return FakeProc("web-1,Running\ndb-1,Stopped\n")
        if csv and "all" not in a and a[-1] in ("n", "name"):
            return FakeProc("\n".join(i["name"] for i in INSTANCES) + "\n")
        if csv:
            return FakeProc("\n".join(i["name"] for i in INSTANCES) + "\n")
        return FakeProc(json.dumps(INSTANCES))
    if "storage" in a and "get" in a:
        return FakeProc(POOL)
    if "console" in a:
        return FakeProc("nginx started\nlistening on 80\n")
    if "incus-compose" in joined or "incus-compose" in a[0]:
        return FakeProc("ensure instance web-1: done\nContainer web-1 Started\n")
    return FakeProc("")


class ServerCase(unittest.TestCase):
    """Один сервер на класс: быстрее и достаточно."""

    @classmethod
    def setUpClass(cls):
        cls._saved_cfg = dict(broker.CONFIG)
        cls._saved_run = broker.subprocess.run
        cls.tmp = os.path.join(os.path.dirname(__file__), "ws")
        os.makedirs(os.path.join(cls.tmp, "kir"), exist_ok=True)

        broker.CONFIG = dict(broker.DEFAULTS)
        broker.CONFIG.update({"workspace_root": cls.tmp, "image_prefix": "omp-"})
        global POOL
        POOL = os.path.join(cls.tmp, "pool")
        for inst in ("web-1", "db-1"):
            d = os.path.join(POOL, "containers", f"user-kir_{inst}", "network")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "hosts"), "w") as f:
                f.write("127.0.0.1\tlocalhost\n")
        broker.subprocess.run = fake_run

        cls.sock = socket.socket()
        cls.sock.bind(("127.0.0.1", 0))
        cls.port = cls.sock.getsockname()[1]
        cls.sock.close()

        from http.server import ThreadingHTTPServer
        handler = type("H_TEST", (broker.Handler,), {"user": "kir"})
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", cls.port), handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        broker.CONFIG = cls._saved_cfg
        broker.subprocess.run = cls._saved_run

    def get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=20) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def post(self, path, payload):
        data = json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")


class TestHealth(ServerCase):
    def test_health(self):
        code, body = self.get("/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["user"], "kir")


class TestPs(ServerCase):
    def test_ps_shows_only_running(self):
        code, body = self.get("/ps")
        self.assertEqual(code, 200)
        names = [c["name"] for c in body["containers"]]
        self.assertEqual(names, ["web-1"])

    def test_ps_all(self):
        code, body = self.get("/ps?all=1")
        self.assertEqual(code, 200)
        self.assertEqual(len(body["containers"]), 2)

    def test_ps_has_id(self):
        code, body = self.get("/ps")
        self.assertRegex(body["containers"][0]["id"], r"^[0-9a-f]{12}$")


class TestImages(ServerCase):
    def test_images(self):
        code, body = self.get("/images")
        self.assertEqual(code, 200)
        img = body["images"][0]
        self.assertEqual(img["repository"], "alpine")
        self.assertEqual(img["tag"], "3.20")
        self.assertEqual(img["id"], "abcdef012345")


class TestLogs(ServerCase):
    def test_logs_from_logfile(self):
        code, body = self.get("/logs?name=web-1")
        self.assertEqual(code, 200)
        self.assertIn("lifecycle-marker", body["stdout"])

    def test_logs_console_fallback(self):
        # у db-1 нет файла лога → показываем консоль, без шума init
        code, body = self.get("/logs?name=db-1")
        self.assertEqual(code, 200)
        self.assertIn("nginx started", body["stdout"])

    def test_logs_prefers_container_logfile(self):
        code, body = self.get("/logs?name=web-1")
        self.assertEqual(body["stdout"].strip(), "lifecycle-marker")

    def test_logs_without_name(self):
        code, _ = self.get("/logs")
        self.assertEqual(code, 400)


class TestErrors(ServerCase):
    def test_unknown_path(self):
        code, _ = self.get("/nope")
        self.assertEqual(code, 404)

    def test_pull_without_image(self):
        code, _ = self.post("/pull", {})
        self.assertEqual(code, 400)

    def test_run_without_image(self):
        code, _ = self.post("/run", {})
        self.assertEqual(code, 400)

    def test_build_without_tag(self):
        code, _ = self.post("/build", {"context": "/workspace"})
        self.assertEqual(code, 400)

    def test_compose_outside_workspace_rejected(self):
        code, body = self.post("/compose/up", {"file": "/etc/passwd"})
        self.assertEqual(code, 403)
        self.assertIn("workspace", body.get("error", ""))

    def test_compose_missing_file(self):
        code, _ = self.post("/compose/up", {"file": "/workspace/none.yaml"})
        self.assertEqual(code, 400)

    def test_bad_json_body_does_not_crash(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("POST", "/pull", body="{ not json",
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        self.assertIn(resp.status, (400, 500))
        conn.close()


class TestLocalImageRun(ServerCase):
    """docker run с локально собранным образом (алиас есть в проекте)."""

    def setUp(self):
        CALLS.clear()

    def test_exit_code_propagated(self):
        code, body = self.post("/run", {"image": "alpine:3.20", "name": "loc1",
                                        "cmd": ["false"], "detach": False})
        self.assertEqual(code, 500)          # docker run вернул бы 1
        self.assertEqual(body["code"], 3)    # код от команды, не от инкуса

    def test_no_console_noise_in_stdout(self):
        code, body = self.post("/run", {"image": "alpine:3.20", "name": "loc2",
                                        "cmd": ["echo", "hi"], "detach": False})
        self.assertNotIn("openrc", body["stdout"])
        self.assertNotIn("/dev/tty", body["stdout"])

    def test_env_passed_to_command(self):
        CALLS.clear()
        self.post("/run", {"image": "alpine:3.20", "name": "loc5", "detach": False,
                           "env": {"FOO": "bar"}, "cmd": ["sh", "-c", "echo $FOO"]})
        joined = " ".join(" ".join(c) for c in CALLS)
        self.assertIn("FOO=bar", joined)

    def test_volume_becomes_disk_device(self):
        os.makedirs(os.path.join(self.tmp, "kir", "vol"), exist_ok=True)
        self.post("/run", {"image": "alpine:3.20", "name": "loc3", "detach": True,
                           "volumes": [os.path.join(self.tmp, "kir", "vol") + ":/mnt"]})
        joined = [" ".join(c) for c in CALLS]
        self.assertTrue(any("vol-0" in j and "device" in j for j in joined),
                        f"том не смонтирован: {joined}")

    def test_volume_outside_workspace_rejected(self):
        code, body = self.post("/run", {"image": "alpine:3.20", "name": "loc4",
                                        "detach": True, "volumes": ["/etc:/host-etc"]})
        self.assertEqual(code, 500)
        self.assertIn("outside the user workspace", body["stderr"])


class TestPorts(ServerCase):
    def test_busy_port_rejected(self):
        import socket
        srv = socket.socket()
        srv.bind(("0.0.0.0", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            code, body = self.post("/run", {"image": "alpine:3.20", "name": "pp1",
                                            "detach": True, "ports": [f"{port}:80"]})
            self.assertEqual(code, 409)
            self.assertIn("already allocated", body["stderr"])
        finally:
            srv.close()

    def test_free_port_allowed(self):
        import socket
        s = socket.socket()
        s.bind(("0.0.0.0", 0))
        port = s.getsockname()[1]
        s.close()
        code, body = self.post("/run", {"image": "alpine:3.20", "name": "pp2",
                                        "detach": True, "ports": [f"{port}:80"]})
        self.assertNotEqual(code, 409, body)


class TestExec(ServerCase):
    def test_exec_runs_command(self):
        code, body = self.post("/exec", {"name": "web-1", "cmd": ["true"]})
        self.assertEqual(code, 200)
        self.assertEqual(body["code"], 0)

    def test_exec_without_cmd(self):
        code, _ = self.post("/exec", {"name": "web-1"})
        self.assertEqual(code, 400)

    def test_exec_missing_container(self):
        class R:
            returncode = 1
            stdout = ""
            stderr = 'Error: Instance "nope" not found'
        saved = broker.subprocess.run
        broker.subprocess.run = lambda *a, **k: R()
        try:
            code, body = self.post("/exec", {"name": "nope", "cmd": ["ls"]})
            self.assertEqual(code, 404)
            self.assertIn("No such container", body["stderr"])
        finally:
            broker.subprocess.run = saved


class TestRunConflicts(ServerCase):
    def test_duplicate_name_rejected(self):
        # web-1 есть в фейковом списке инстансов
        code, body = self.post("/run", {"image": "alpine:3.20", "name": "web"})
        self.assertEqual(code, 409)
        self.assertIn("already in use", body["stderr"])


class TestHostsAndRestart(ServerCase):
    """DNS стека: entries пишутся и в остановленные инстансы, а упавшие
    поднимаются повторно — иначе api падает на резолве postgres."""

    def _hosts(self, inst):
        with open(os.path.join(POOL, "containers", f"user-kir_{inst}",
                               "network", "hosts")) as f:
            return f.read()

    def test_compose_up_writes_hosts_everywhere(self):
        path = os.path.join(self.tmp, "kir", "compose.yaml")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("services: {}\n")
        CALLS.clear()
        self.post("/compose/up", {"file": "/workspace/compose.yaml"})
        for inst in ("web-1", "db-1"):
            text = self._hosts(inst)
            self.assertIn("# omp-compose-hosts", text, inst)
            self.assertIn("10.10.10.5", text, inst)
            self.assertIn("web", text, inst)

    def test_stopped_instance_restarted(self):
        path = os.path.join(self.tmp, "kir", "compose.yaml")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("services: {}\n")
        CALLS.clear()
        self.post("/compose/up", {"file": "/workspace/compose.yaml"})
        joined = [" ".join(c) for c in CALLS]
        self.assertTrue(any(c.startswith("incus start db-1") for c in joined),
                        f"db-1 не поднят: {joined}")


class TestHealthGating(ServerCase):
    """api не должен стартовать, пока postgres не прошёл healthcheck."""

    def test_dependent_waits_for_healthy(self):
        calls = []
        state = {"postgres": "running", "api": "stopped"}
        checks = {"postgres": 0}

        def fake_state(proj):
            return dict(state)

        def fake_check(proj, inst, cmd, timeout=15):
            calls.append(f"check:{inst}")
            if inst == "postgres":
                checks["postgres"] += 1
                return checks["postgres"] >= 2      # первый раз не готов
            return True

        def fake_run(args, **kw):
            a = [str(x) for x in args]
            calls.append(" ".join(a))
            if a[:2] == ["incus", "start"]:
                state[a[2]] = "running"
            return FakeProc("")

        saved = (broker._inst_state, broker._exec_check, broker.subprocess.run)
        broker._inst_state = fake_state
        broker._exec_check = fake_check
        broker.subprocess.run = fake_run
        try:
            plan = {
                "postgres": {"healthcheck": "pg_isready", "deps": {}, "gpu": 0,
                             "container_name": "postgres"},
                "api": {"healthcheck": None, "container_name": "api", "gpu": 0,
                        "deps": {"postgres": {"condition": "service_healthy"}}},
            }
            broker.wait_healthy("user-kir", plan, timeout=30)
        finally:
            broker._inst_state, broker._exec_check, broker.subprocess.run = saved

        starts = [c for c in calls if c.startswith("incus start api")]
        first_ok = next(i for i, c in enumerate(calls) if c == "check:postgres"
                        and calls[:i + 1].count("check:postgres") == 2)
        self.assertTrue(starts, "api так и не запущен")
        self.assertGreater(calls.index(starts[0]), first_ok,
                           "api стартовал раньше, чем postgres стал healthy")


class TestProfiles(ServerCase):
    def test_missing_profile_services_not_waited(self):
        import time
        saved = broker._inst_state
        broker._inst_state = lambda proj: {"postgres": "running"}
        try:
            plan = {"postgres": {"healthcheck": None, "deps": {}, "gpu": 0,
                                 "container_name": "postgres"},
                    "ml": {"healthcheck": None, "deps": {}, "gpu": 1,
                           "container_name": "ml"}}
            t0 = time.time()
            healthy = broker.wait_healthy("user-kir", plan, timeout=30)
            self.assertIn("postgres", healthy)
            self.assertNotIn("ml", healthy)
            self.assertLess(time.time() - t0, 5, "ждали сервис выключенного профиля")
        finally:
            broker._inst_state = saved


class TestComposeArgs(ServerCase):
    def test_down_does_not_delete_project(self):
        CALLS.clear()
        path = os.path.join(self.tmp, "kir", "compose.yaml")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("services: {}\n")
        self.post("/compose/down", {"file": "/workspace/compose.yaml"})
        joined = [" ".join(c) for c in CALLS]
        self.assertFalse(any("down --project" in j for j in joined),
                         f"down удалит проект: {joined}")


class TestCompose(ServerCase):
    def test_compose_up_hides_noise_on_success(self):
        # при успехе вывод пустой — агент не должен видеть incus-обвязку
        path = os.path.join(self.tmp, "kir", "compose.yaml")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("services: {}\n")
        code, body = self.post("/compose/up", {"file": "/workspace/compose.yaml"})
        self.assertEqual(code, 200)
        self.assertEqual(body["stdout"].strip(), "")
        self.assertNotIn("ensure instance", body["stdout"])

    def test_compose_logs_uses_console(self):
        path = os.path.join(self.tmp, "kir", "compose.yaml")
        with open(path, "w") as f:
            f.write("services: {}\n")
        code, body = self.post("/compose/logs", {"file": "/workspace/compose.yaml",
                                                 "service": "web"})
        self.assertEqual(code, 200)
        self.assertIn("nginx started", body["stdout"])


if __name__ == "__main__":
    unittest.main()
