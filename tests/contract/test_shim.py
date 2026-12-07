"""Контрактные тесты шима: что именно он отправляет брокеру.

Инкус и сеть не нужны — шим запускается с DOCKER_SHIM_DRY=1 и печатает
запрос в stderr вместо похода по HTTP.

Запуск: python3 -m unittest discover -s tests/contract -v
"""
import json
import os
import re
import subprocess
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
SHIM = os.path.join(ROOT, "bin", "docker-shim")


def call(*args, cwd=None):
    """Возвращает (rc, stdout, stderr) от шима в dry-режиме."""
    env = dict(os.environ, DOCKER_SHIM_DRY="1")
    p = subprocess.run([SHIM, *args], capture_output=True, text=True,
                       env=env, cwd=cwd or ROOT, timeout=60)
    return p.returncode, p.stdout, p.stderr


def dry_request(stderr: str) -> dict:
    """Разбирает строку dry-запроса: {method, path} + payload после пробела."""
    line = stderr.strip().splitlines()[0] if stderr.strip() else ""
    m = re.match(r'^(\{.*?\})(?:\s+(\{.*\}))?\s*$', line)
    assert m, f"не разобрал dry-строку: {line!r}"
    req = json.loads(m.group(1))
    if m.group(2):
        req["payload"] = json.loads(m.group(2))
    return req


class ShimBase(unittest.TestCase):
    def req(self, *args, cwd=None) -> dict:
        rc, out, err = call(*args, cwd=cwd)
        self.assertEqual(rc, 0, f"шим вернул rc={rc}, stderr={err!r}")
        return dry_request(err)


class TestReadOnly(ShimBase):
    def test_ps(self):
        self.assertEqual(self.req("ps")["path"], "/ps")

    def test_ps_method_get(self):
        self.assertEqual(self.req("ps")["method"], "GET")

    def test_images(self):
        self.assertEqual(self.req("images")["path"], "/images")

    def test_logs_passes_name(self):
        r = self.req("logs", "web")
        self.assertEqual(r["path"], "/logs?name=web")
        self.assertEqual(r["method"], "GET")


class TestRun(ShimBase):
    def test_minimal(self):
        p = self.req("run", "alpine:3.20")["payload"]
        self.assertEqual(p["image"], "alpine:3.20")
        self.assertFalse(p["detach"], "без -d шим не ставит detach — брокер отдаст вывод")
        self.assertFalse(p["rm"])

    def test_detach_and_rm(self):
        p = self.req("run", "-d", "--rm", "alpine:3.20")["payload"]
        self.assertTrue(p["detach"])
        self.assertTrue(p["rm"])

    def test_name(self):
        p = self.req("run", "-d", "--name", "web", "alpine:3.20")["payload"]
        self.assertEqual(p["name"], "web")

    def test_name_equals_form(self):
        p = self.req("run", "-d", "--name=web2", "alpine:3.20")["payload"]
        self.assertEqual(p["name"], "web2")

    def test_ports(self):
        p = self.req("run", "-d", "-p", "8080:80", "nginx:alpine")["payload"]
        self.assertEqual(p["ports"], ["8080:80"])

    def test_env(self):
        p = self.req("run", "--rm", "-e", "A=1", "-e", "B=2", "alpine:3.20")["payload"]
        self.assertEqual(p["env"], {"A": "1", "B": "2"})

    def test_env_value_with_equals(self):
        p = self.req("run", "--rm", "-e", "URL=http://x/?a=b", "alpine:3.20")["payload"]
        self.assertEqual(p["env"], {"URL": "http://x/?a=b"})

    def test_workdir(self):
        p = self.req("run", "--rm", "-w", "/tmp", "alpine:3.20")["payload"]
        self.assertEqual(p["workdir"], "/tmp")

    def test_volume(self):
        p = self.req("run", "--rm", "-v", "/workspace/data:/data", "alpine:3.20")["payload"]
        self.assertEqual(p["volumes"], ["/workspace/data:/data"])

    def test_entrypoint(self):
        p = self.req("run", "--rm", "--entrypoint", "/bin/sh", "alpine:3.20",
                     "-c", "echo hi")["payload"]
        self.assertEqual(p["entrypoint"], ["/bin/sh"])
        self.assertEqual(p["cmd"], ["-c", "echo hi"])

    def test_command_args(self):
        p = self.req("run", "--rm", "alpine:3.20", "sleep", "5")["payload"]
        self.assertEqual(p["cmd"], ["sleep", "5"])

    def test_ignored_flags_do_not_break(self):
        p = self.req("run", "-d", "--restart", "always", "--label", "a=b",
                     "-it", "alpine:3.20")["payload"]
        self.assertEqual(p["image"], "alpine:3.20")

    def test_image_after_flags(self):
        p = self.req("run", "-d", "-e", "X=1", "redis:7", "redis-server")["payload"]
        self.assertEqual(p["image"], "redis:7")
        self.assertEqual(p["cmd"], ["redis-server"])


class TestImages(ShimBase):
    def test_build(self):
        r = self.req("build", "-t", "app:v1", ".")
        self.assertEqual(r["path"], "/build")
        p = r["payload"]
        self.assertEqual(p["tag"], "app:v1")
        self.assertTrue(p["context"].endswith("/."))

    def test_build_with_dockerfile(self):
        p = self.req("build", "-t", "app:v1", "-f", "Dockerfile.dev", ".")["payload"]
        self.assertEqual(p["tag"], "app:v1")
        self.assertTrue(p["dockerfile"].endswith("Dockerfile.dev"))

    def test_pull(self):
        p = self.req("pull", "redis:7-alpine")["payload"]
        self.assertEqual(p["image"], "redis:7-alpine")


class TestRm(ShimBase):
    def test_rm(self):
        p = self.req("rm", "web")["payload"]
        self.assertEqual(p["name"], "web")

    def test_rm_force_flag(self):
        p = self.req("rm", "-f", "web")["payload"]
        self.assertEqual(p["name"], "web", "-f не должен попасть в имя")


class TestCompose(ShimBase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        with open(os.path.join(self.tmp, "compose.yaml"), "w") as f:
            f.write("services:\n  web:\n    image: nginx:alpine\n")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_up(self):
        r = self.req("compose", "up", "-d", cwd=self.tmp)
        self.assertIn("/compose/up", r["path"])
        self.assertTrue(r["payload"]["file"].endswith("compose.yaml"))

    def test_down(self):
        self.assertIn("/compose/down", self.req("compose", "down", cwd=self.tmp)["path"])

    def test_ps(self):
        self.assertIn("/compose/ps", self.req("compose", "ps", cwd=self.tmp)["path"])

    def test_logs_with_service(self):
        r = self.req("compose", "logs", "web", cwd=self.tmp)
        self.assertIn("/compose/logs", r["path"])
        self.assertEqual(r["payload"]["service"], "web")


class TestExec(ShimBase):
    def test_exec_payload(self):
        r = self.req("exec", "-e", "A=1", "-w", "/tmp", "-u", "root", "api", "ls", "-la")
        self.assertEqual(r["path"], "/exec")
        p = r["payload"]
        self.assertEqual(p["name"], "api")
        self.assertEqual(p["cmd"], ["ls", "-la"])
        self.assertEqual(p["env"], {"A": "1"})
        self.assertEqual(p["workdir"], "/tmp")
        self.assertEqual(p["user"], "root")
        self.assertFalse(p["detach"])

    def test_exec_detach(self):
        p = self.req("exec", "-d", "api", "sleep", "5")["payload"]
        self.assertTrue(p["detach"])

    def test_exec_requires_command(self):
        env = dict(os.environ, DOCKER_SHIM_DRY="1")
        proc = subprocess.run([SHIM, "exec", "api"], capture_output=True, text=True,
                              env=env, timeout=60)
        self.assertNotEqual(proc.returncode, 0)


class TestLocalOutput(ShimBase):
    """Команды, которые отвечают без брокера."""

    def test_version_looks_like_docker(self):
        rc, out, _ = call("version")
        self.assertEqual(rc, 0)
        self.assertIn("Client:", out)
        self.assertIn("Server:", out)
        self.assertRegex(out, r"Version:\s+\d+\.\d+\.\d+")
        self.assertIn("API version", out)
        self.assertNotIn("Incus", out)
        self.assertNotIn("incus", out)

    def test_version_short_flag(self):
        rc, out, _ = call("--version")
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"^Docker version \d+\.\d+\.\d+, build [0-9a-f]+")
        self.assertNotIn("incus", out.lower())

    def test_help(self):
        rc, out, _ = call("--help")
        self.assertEqual(rc, 0)
        self.assertIn("Commands", out)


class TestUnsupported(ShimBase):
    UNSUPPORTED = ["push", "login", "inspect", "start", "stop", "restart"]

    def test_unsupported_commands_fail_loudly(self):
        for cmd in self.UNSUPPORTED:
            with self.subTest(cmd=cmd):
                rc, out, err = call(cmd, "x")
                self.assertNotEqual(rc, 0, f"{cmd} должен падать")
                self.assertTrue(re.search(r"поддерж|unknown|неизвестн",
                                          (out + err).lower()),
                                f"{cmd}: нет внятного сообщения: {out+err!r}")

    def test_unknown_command(self):
        rc, out, err = call("frobnicate")
        self.assertNotEqual(rc, 0)


class TestApiTarget(unittest.TestCase):
    def test_docker_host_env_is_used(self):
        env = dict(os.environ, DOCKER_SHIM_DRY="1",
                   DOCKER_HOST="tcp://127.0.0.1:2375")
        p = subprocess.run([SHIM, "ps"], capture_output=True, text=True, env=env,
                           timeout=60)
        self.assertEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
