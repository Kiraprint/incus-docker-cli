"""Юнит-тесты брокера: чистая логика без Incus и без сети.

Запуск: python3 -m unittest discover -s tests/unit -v
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from incus_docker import broker  # noqa: E402


class ConfigBase(unittest.TestCase):
    def setUp(self):
        self._saved = dict(broker.CONFIG)
        broker.CONFIG = dict(broker.DEFAULTS)

    def tearDown(self):
        broker.CONFIG = self._saved


class TestLoadConfig(ConfigBase):
    def test_defaults_when_file_missing(self):
        cfg = broker.load_config("/nonexistent/config.json")
        self.assertEqual(cfg["port_base"], 8000)
        self.assertEqual(cfg["network"], "agentbr0")
        self.assertEqual(cfg["users"], {})

    def test_override_from_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"network": "mynet", "port_base": 9000}, f)
            path = f.name
        try:
            cfg = broker.load_config(path)
            self.assertEqual(cfg["network"], "mynet")
            self.assertEqual(cfg["port_base"], 9000)
            # не заданное в файле берётся из дефолтов
            self.assertEqual(cfg["project_prefix"], "user-")
        finally:
            os.unlink(path)

    def test_broken_json_does_not_crash(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write("{ not json")
            path = f.name
        try:
            cfg = broker.load_config(path)
            self.assertEqual(cfg["port_base"], 8000)
        finally:
            os.unlink(path)


class TestUsersMap(ConfigBase):
    def test_explicit_users(self):
        cfg = dict(broker.DEFAULTS)
        cfg["users"] = {"alice": {"port": 8001}, "bob": {"port": 8002}}
        self.assertEqual(broker.users_map(cfg), {8001: "alice", 8002: "bob"})

    def test_explicit_user_without_port_derives_from_base(self):
        cfg = dict(broker.DEFAULTS)
        cfg["users"] = {"alice": {"idmap_base": 1131072}}
        # 8000 + (1131072-1065536)//65536 = 8000 + 1
        self.assertEqual(broker.users_map(cfg), {8001: "alice"})

    def test_inactive_user_skipped(self):
        cfg = dict(broker.DEFAULTS)
        cfg["users"] = {"alice": {"port": 8001, "state": "disabled"}}
        self.assertEqual(broker.users_map(cfg), {})

    def test_users_file_format(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("# comment\n"
                    "testuser 1065536 active\n"
                    "kir 1131072 active\n"
                    "old 1196608 disabled\n")
            path = f.name
        try:
            cfg = dict(broker.DEFAULTS)
            cfg["users_file"] = path
            m = broker.users_map(cfg)
            self.assertEqual(m, {8000: "testuser", 8001: "kir"})
        finally:
            os.unlink(path)

    def test_explicit_users_win_over_file(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("kir 1131072 active\n")
            path = f.name
        try:
            cfg = dict(broker.DEFAULTS)
            cfg["users"] = {"alice": {"port": 8001}}
            cfg["users_file"] = path
            m = broker.users_map(cfg)
            self.assertEqual(m[8001], "alice")
        finally:
            os.unlink(path)


class TestWorkspace(ConfigBase):
    def test_default_layout(self):
        broker.CONFIG["workspace_root"] = "/srv/users"
        self.assertEqual(broker.workspace_of("kir"), "/srv/users/kir")

    def test_per_user_override(self):
        broker.CONFIG["users"] = {"kir": {"workspace": "/data/kir"}}
        self.assertEqual(broker.workspace_of("kir"), "/data/kir")


class TestProjectAndAlias(ConfigBase):
    def test_project_for(self):
        broker.CONFIG["project_prefix"] = "user-"
        self.assertEqual(broker.project_for("Kir"), "user-kir")
        self.assertEqual(broker.project_for("a b"), "user-a-b")

    def test_alias_for_sanitizes(self):
        broker.CONFIG["image_prefix"] = ""
        self.assertEqual(broker.alias_for("kir", "docker.io/library/nginx:alpine"),
                         "kir-docker.io-library-nginx-alpine")

    def test_alias_for_prefix(self):
        broker.CONFIG["image_prefix"] = "omp-"
        self.assertEqual(broker.alias_for("kir", "redis:7-alpine"), "omp-kir-redis-7-alpine")

    def test_alias_is_stable_and_bounded(self):
        broker.CONFIG["image_prefix"] = ""
        a = broker.alias_for("kir", "a" * 500)
        self.assertEqual(a, broker.alias_for("kir", "a" * 500))
        self.assertLessEqual(len(a), 120)


class TestSanitizePath(ConfigBase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        broker.CONFIG["workspace_root"] = self.tmp

    def tearDown(self):
        super().tearDown()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_compose_path(self):
        self.assertEqual(broker.sanitize_path("kir", ""),
                         os.path.join(os.path.realpath(self.tmp), "kir", "compose.yaml"))

    def test_container_path_mapped_to_host(self):
        os.makedirs(os.path.join(self.tmp, "kir", "proj"))
        got = broker.sanitize_path("kir", "/workspace/proj/compose.yaml")
        self.assertEqual(got, os.path.join(os.path.realpath(self.tmp), "kir",
                                           "proj", "compose.yaml"))

    def test_outside_workspace_rejected(self):
        with self.assertRaises(PermissionError):
            broker.sanitize_path("kir", "/etc/passwd")

    def test_traversal_rejected(self):
        os.makedirs(os.path.join(self.tmp, "kir"))
        with self.assertRaises(PermissionError):
            broker.sanitize_path("kir", "/workspace/../../etc/passwd")


class TestFlattenCommands(unittest.TestCase):
    """Incus не принимает переводы строк в OCI-конфиге — многострочные
    команды из compose превращаются в однострочную обёртку."""

    def test_block_scalar(self):
        src = ("services:\n  c:\n    command: |\n      echo one\n      echo two\n")
        out = broker.flatten_multiline_commands(src)
        self.assertIn('command: ["sh", "-c", "echo ', out)
        self.assertNotIn("echo one\n", out)

    def test_list_with_block(self):
        src = ("services:\n  c:\n    command:\n      - sh\n      - -c\n"
               "      - |\n        echo A\n    ports: [\"1:1\"]\n")
        out = broker.flatten_multiline_commands(src)
        self.assertIn('command: ["sh", "-c", "echo ', out)
        self.assertIn("ports", out)   # соседние ключи не потеряны

    def test_single_line_untouched(self):
        src = 'services:\n  c:\n    command: ["echo", "hi"]\n'
        self.assertEqual(broker.flatten_multiline_commands(src), src)

    def test_script_is_preserved(self):
        import base64
        src = "services:\n  c:\n    command: |\n      echo X\n"
        out = broker.flatten_multiline_commands(src)
        b64 = out.split("echo ")[1].split(" |")[0]
        self.assertEqual(base64.b64decode(b64).decode().strip(), "echo X")


class TestContainerNames(unittest.TestCase):
    """Имена инстансов = имена сервисов, иначе DNS стека не работает."""

    def test_added_for_each_service(self):
        src = "services:\n  api:\n    image: x\n  db:\n    image: y\n"
        out = broker.add_container_names(src)
        self.assertIn("container_name: api", out)
        self.assertIn("container_name: db", out)

    def test_existing_container_name_kept(self):
        src = "services:\n  api:\n    container_name: fixed\n    image: x\n"
        out = broker.add_container_names(src)
        self.assertIn("container_name: fixed", out)
        self.assertNotIn("container_name: api", out)

    def test_top_level_keys_untouched(self):
        src = ("services:\n  api:\n    image: x\nvolumes:\n  data:\n")
        out = broker.add_container_names(src)
        self.assertNotIn("container_name: data", out)
        self.assertNotIn("container_name: volumes", out)

    def test_single_char_service_not_named(self):
        # incus-compose требует имя минимум из 2 символов
        src = "services:\n  g:\n    image: x\n"
        out = broker.add_container_names(src)
        self.assertNotIn("container_name", out)

    def test_indent_preserved(self):
        src = "services:\n  api:\n    image: x\n"
        out = broker.add_container_names(src)
        self.assertIn("    container_name: api", out)


class TestComposePlan(unittest.TestCase):
    """Разбор compose: container_name, GPU, restart-политика."""

    def _plan(self, text):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as f:
            f.write(text)
            path = f.name
        try:
            return broker.compose_plan(path)
        finally:
            os.unlink(path)

    def test_gpu_from_deploy_reservations(self):
        plan = self._plan("""
services:
  ml:
    image: x
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
""")
        self.assertEqual(plan["ml"]["gpu"], 1)

    def test_gpu_from_x_incus(self):
        plan = self._plan("""
services:
  ml:
    image: x
    x-incus:
      gpu: 2
""")
        self.assertEqual(plan["ml"]["gpu"], 2)

    def test_gpu_from_runtime_nvidia(self):
        plan = self._plan("""
services:
  ml:
    image: x
    runtime: nvidia
""")
        self.assertEqual(plan["ml"]["gpu"], 1)

    def test_restart_policy_parsed(self):
        plan = self._plan("""
services:
  a:
    image: x
    restart: unless-stopped
""")
        self.assertEqual(plan["a"]["restart"], "unless-stopped")

    def test_container_name_defaults_to_service(self):
        plan = self._plan("services:\n  a:\n    image: x\n")
        self.assertEqual(plan["a"]["container_name"], "a")

    def test_broken_yaml_is_survivable(self):
        self.assertEqual(self._plan("services: [\n"), {})


class TestStripIncusGpu(unittest.TestCase):
    def test_gpu_removed_with_empty_x_incus(self):
        src = ("services:\n  a:\n    image: x\n    x-incus:\n      gpu: 1\n")
        out = broker.strip_incus_gpu(src)
        self.assertNotIn("gpu", out)
        self.assertNotIn("x-incus", out)

    def test_other_keys_kept(self):
        src = ("services:\n  a:\n    image: x\n    x-incus:\n      gpu: 1\n"
               "      limits.cpu: \"4\"\n")
        out = broker.strip_incus_gpu(src)
        self.assertNotIn("gpu:", out)
        self.assertIn("limits.cpu", out)


class TestScrub(unittest.TestCase):
    def test_drops_incus_compose_noise(self):
        text = ("ensure instance web-1: done\n"
                "ensure network default: done\n"
                "create project user-kir: done\n"
                "delete instance web-1: done\n"
                "Container web-1 Started\n")
        out = broker.scrub(text)
        self.assertNotIn("ensure instance", out)
        self.assertNotIn("ensure network", out)
        self.assertNotIn("create project", out)
        self.assertNotIn("delete instance", out)
        self.assertIn("Container web-1 Started", out)

    def test_empty_input(self):
        self.assertEqual(broker.scrub(""), "")

    def test_keeps_ordinary_output(self):
        text = "web-1\nRunning\n"
        self.assertEqual(broker.scrub(text), text)


class TestEmbeddedDns(ConfigBase):
    """Docker-совместимость: 127.0.0.11 внутри контейнера.

    Образы рассчитывают на embedded DNS Docker (nginx resolver + set $upstream),
    поэтому брокер поднимает форвардер в netns инстанса отдельным transient-юнитом.
    """

    def _run(self, ss_output=""):
        calls = []

        class R:
            def __init__(self, out="", rc=0):
                self.stdout, self.stderr, self.returncode = out, "", rc

        def fake(args, **kw):
            a = [str(x) for x in args]
            calls.append(a)
            joined = " ".join(a)
            if "list" in a and "-f" in a and "json" in a:
                return R('[{"name":"api","status":"Running"},'
                         '{"name":"db","status":"Stopped"}]')
            if a and a[0] == "incus" and len(a) > 1 and a[1] == "query":
                return R('{"pid": 4242}')
            if "cat" in a and "/etc/resolv.conf" in joined:
                return R("nameserver 10.0.0.1\n")
            if a and a[0] == "nsenter" and "ss" in a:
                return R(ss_output)
            return R("")

        saved = broker.subprocess.run
        broker.subprocess.run = fake
        try:
            started = broker.ensure_docker_dns("user-kir")
        finally:
            broker.subprocess.run = saved
        return started, calls

    def test_spawns_forwarders_for_running_instance(self):
        started, calls = self._run()
        self.assertEqual(started, 1)
        runs = [c for c in calls if c and c[0] == "systemd-run"]
        self.assertTrue(runs, "не созданы transient-юниты")
        joined = " ".join(" ".join(c) for c in runs)
        self.assertIn("127.0.0.11", joined)
        self.assertIn("10.0.0.1:53", joined)
        self.assertIn("-udp", joined)
        self.assertIn("-tcp", joined)

    def test_skips_when_already_listening(self):
        started, calls = self._run(ss_output="UNCONN 0 0 127.0.0.11:53 0.0.0.0:*")
        self.assertEqual(started, 0)
        self.assertFalse([c for c in calls if c and c[0] == "systemd-run"])

    def test_skips_stopped_instances(self):
        started, calls = self._run()
        runs = " ".join(" ".join(c) for c in calls if c and c[0] == "systemd-run")
        self.assertNotIn("idc-dns-user-kir-db", runs)


class TestEnsureHealthd(ConfigBase):
    def test_no_remote_skips(self):
        broker.CONFIG["incus_remote"] = None
        self.assertFalse(broker.ensure_healthd("user-kir"))

    def test_remote_runs_healthd_up(self):
        calls = []

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(args, **kw):
            calls.append([str(x) for x in args])
            return R()

        broker.CONFIG["incus_remote"] = "localhttps"
        saved = broker.subprocess.run
        broker.subprocess.run = fake_run
        try:
            self.assertTrue(broker.ensure_healthd("user-kir"))
        finally:
            broker.subprocess.run = saved
        self.assertEqual(calls[0][1:4], ["--remote", "localhttps", "-p"])
        self.assertIn("healthd", calls[0])
        self.assertIn("up", calls[0])


class TestRestartPolicy(ConfigBase):
    def test_starts_only_stopped_with_policy(self):
        calls = []

        class R:
            def __init__(self, out="", rc=0):
                self.stdout, self.stderr, self.returncode = out, "", rc

        def fake_run(args, **kw):
            a = [str(x) for x in args]
            calls.append(a)
            if "list" in a:
                return R('{"type":"sync","status":"Success","metadata":[]}')
            return R("")

        plan = {"api": {"container_name": "api", "gpu": 0, "restart": "unless-stopped"},
                "db": {"container_name": "db", "gpu": 0, "restart": ""}}
        saved_state = broker._inst_state
        broker._inst_state = lambda proj: {"api": "stopped", "db": "stopped"}
        saved = broker.subprocess.run
        broker.subprocess.run = fake_run
        try:
            started = broker.restart_policy_apply("user-kir", plan)
        finally:
            broker._inst_state = saved_state
            broker.subprocess.run = saved
        self.assertEqual(started, ["api"])
        self.assertFalse(any("start db" in " ".join(c) for c in calls))


class TestResolveInstanceName(ConfigBase):
    """incus list делает нечёткий поиск: 'web' → 'web-1'. Берём вывод, не запрос."""

    def test_uses_stdout(self):
        calls = []

        class R:
            stdout = "web-1\n"
            stderr = ""
            returncode = 0

        def fake_run(args, **kw):
            calls.append(args)
            return R()

        saved = broker.subprocess.run
        broker.subprocess.run = fake_run
        try:
            self.assertEqual(broker.resolve_instance("user-kir", "web"), "web-1")
        finally:
            broker.subprocess.run = saved

    def test_empty_output_falls_back_to_request(self):
        class R:
            stdout = ""
            stderr = "not found"
            returncode = 1

        saved = broker.subprocess.run
        broker.subprocess.run = lambda *a, **k: R()
        try:
            self.assertEqual(broker.resolve_instance("user-kir", "web"), "web")
        finally:
            broker.subprocess.run = saved


class TestHook(ConfigBase):
    def test_no_hook_configured_is_noop(self):
        broker.CONFIG["hooks"] = {}
        broker.publish_into_agent("kir", [8080])  # не должно упасть

    def test_hook_receives_user_and_ports(self):
        tmp = tempfile.mkdtemp()
        out = os.path.join(tmp, "args.txt")
        hook = os.path.join(tmp, "hook.sh")
        with open(hook, "w") as f:
            f.write("#!/bin/sh\nprintf '%s\\n' \"$@\" > " + out + "\n")
        os.chmod(hook, 0o755)
        broker.CONFIG["hooks"] = {"after_up": hook}
        try:
            broker.publish_into_agent("kir", [8080, 9090])
            with open(out) as f:
                self.assertEqual(f.read().split(), ["kir", "8080", "9090"])
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
