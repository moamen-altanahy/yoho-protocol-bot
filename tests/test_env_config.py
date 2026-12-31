import json
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.config import (  # noqa: E402
    Config,
    apply_env,
    load_config,
    parse_bool,
    read_env_file,
)
from yoho.main import build_parser  # noqa: E402


class EnvFileTests(unittest.TestCase):
    def test_a_missing_file_is_an_empty_layer(self):
        self.assertEqual(read_env_file(pathlib.Path(tempfile.gettempdir()) / "no-such-file.env"), {})

    def test_it_reads_values_comments_quotes_and_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / ".env"
            path.write_text(
                "# a comment\n"
                "\n"
                "YOHO_HOST=example.test\n"
                "export YOHO_PORT=1234\n"
                'YOHO_PASSWORD="p a s s"\n'
                "YOHO_ACCOUNT='0100'\n"
                "YOHO_CHANNEL= # trailing comment\n"
                "not a pair\n",
                encoding="utf-8",
            )
            values = read_env_file(path)
        self.assertEqual(values["YOHO_HOST"], "example.test")
        self.assertEqual(values["YOHO_PORT"], "1234")
        self.assertEqual(values["YOHO_PASSWORD"], "p a s s")
        self.assertEqual(values["YOHO_ACCOUNT"], "0100")
        self.assertEqual(values["YOHO_CHANNEL"], "")
        self.assertNotIn("not a pair", values)


class ParseTests(unittest.TestCase):
    def test_booleans(self):
        for text in ("1", "true", "TRUE", "yes", "on"):
            self.assertTrue(parse_bool(text, "X"))
        for text in ("0", "false", "no", "off"):
            self.assertFalse(parse_bool(text, "X"))
        with self.assertRaises(ValueError):
            parse_bool("maybe", "YOHO_TLS")


class ApplyEnvTests(unittest.TestCase):
    def test_the_endpoint_and_the_login_come_from_the_environment(self):
        cfg = apply_env(Config(), {
            "YOHO_HOST": "bot.example.test",
            "YOHO_PORT": "4321",
            "YOHO_TLS": "true",
            "YOHO_AUTH_MODE": "password",
            "YOHO_ACCOUNT": "0100",
            "YOHO_PASSWORD": "secret",
            "YOHO_APP_VERSION": "9.9",
        })
        self.assertEqual(cfg.endpoint.host, "bot.example.test")
        self.assertEqual(cfg.endpoint.port, 4321)
        self.assertTrue(cfg.endpoint.tls)
        self.assertEqual(cfg.auth.mode, "password")
        self.assertEqual(cfg.auth.account, "0100")
        self.assertEqual(cfg.auth.password, "secret")
        self.assertEqual(cfg.auth.app_version, "9.9")

    def test_the_loops_and_the_log_can_be_tuned(self):
        cfg = apply_env(Config(), {
            "YOHO_LOG_LEVEL": "debug",
            "YOHO_LOG_JSON": "1",
            "YOHO_SCAN_INTERVAL": "30",
            "YOHO_DWELL_SECONDS": "45.5",
            "YOHO_BOXES_ENABLED": "no",
            "YOHO_BOXES_INTERVAL": "120",
            "YOHO_STATE_FILE": "/tmp/state.json",
        })
        self.assertEqual(cfg.log.level, "DEBUG")
        self.assertTrue(cfg.log.json)
        self.assertEqual(cfg.scan.interval_seconds, 30)
        self.assertEqual(cfg.join.dwell_seconds, 45.5)
        self.assertFalse(cfg.boxes.enabled)
        self.assertEqual(cfg.boxes.interval_seconds, 120)
        self.assertEqual(cfg.state_file, "/tmp/state.json")

    def test_an_empty_variable_does_not_wipe_a_value(self):
        cfg = Config()
        cfg.endpoint.host = "from-file"
        apply_env(cfg, {"YOHO_HOST": "   "})
        self.assertEqual(cfg.endpoint.host, "from-file")

    def test_a_bad_port_is_refused_loudly(self):
        with self.assertRaises(ValueError):
            apply_env(Config(), {"YOHO_PORT": "eighty"})

    def test_a_bad_auth_mode_is_refused_loudly(self):
        with self.assertRaises(ValueError):
            apply_env(Config(), {"YOHO_AUTH_MODE": "cookie"})

    def test_nothing_set_changes_nothing(self):
        cfg = Config()
        before = json.dumps(cfg, default=lambda o: o.__dict__, sort_keys=True)
        apply_env(cfg, {})
        after = json.dumps(cfg, default=lambda o: o.__dict__, sort_keys=True)
        self.assertEqual(before, after)


class LoadConfigTests(unittest.TestCase):
    def _cwd(self, path):
        class _Cwd:
            def __enter__(self):
                self.previous = os.getcwd()
                os.chdir(path)

            def __exit__(self, *exc):
                os.chdir(self.previous)

        return _Cwd()

    def test_the_file_is_read_when_there_is_no_environment(self):
        with tempfile.TemporaryDirectory() as tmp, self._cwd(tmp):
            path = pathlib.Path(tmp) / "config.json"
            path.write_text(json.dumps({"endpoint": {"host": "from-file", "port": 1111}}), encoding="utf-8")
            cfg = load_config(path, environ={})
        self.assertEqual(cfg.endpoint.host, "from-file")
        self.assertEqual(cfg.endpoint.port, 1111)

    def test_the_env_file_overrides_the_json_file(self):
        with tempfile.TemporaryDirectory() as tmp, self._cwd(tmp):
            path = pathlib.Path(tmp) / "config.json"
            path.write_text(json.dumps({"endpoint": {"host": "from-file"}, "auth": {"token": "file-token"}}), encoding="utf-8")
            (pathlib.Path(tmp) / ".env").write_text("YOHO_HOST=from-dotenv\n", encoding="utf-8")
            cfg = load_config(path, environ={})
        self.assertEqual(cfg.endpoint.host, "from-dotenv")
        self.assertEqual(cfg.auth.token, "file-token")

    def test_the_real_environment_overrides_the_env_file(self):
        with tempfile.TemporaryDirectory() as tmp, self._cwd(tmp):
            path = pathlib.Path(tmp) / "config.json"
            path.write_text("{}", encoding="utf-8")
            (pathlib.Path(tmp) / ".env").write_text("YOHO_HOST=from-dotenv\n", encoding="utf-8")
            cfg = load_config(path, environ={"YOHO_HOST": "from-shell"})
        self.assertEqual(cfg.endpoint.host, "from-shell")

    def test_a_custom_env_file_path(self):
        with tempfile.TemporaryDirectory() as tmp, self._cwd(tmp):
            path = pathlib.Path(tmp) / "config.json"
            path.write_text("{}", encoding="utf-8")
            custom = pathlib.Path(tmp) / "server.env"
            custom.write_text("YOHO_HOST=custom-env\n", encoding="utf-8")
            cfg = load_config(path, environ={"YOHO_ENV_FILE": str(custom)})
        self.assertEqual(cfg.endpoint.host, "custom-env")

    def test_no_file_and_no_endpoint_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp, self._cwd(tmp):
            with self.assertRaises(FileNotFoundError):
                load_config(pathlib.Path(tmp) / "missing.json", environ={})

    def test_no_file_but_a_host_in_the_environment_runs_from_defaults(self):
        with tempfile.TemporaryDirectory() as tmp, self._cwd(tmp):
            cfg = load_config(pathlib.Path(tmp) / "missing.json", environ={
                "YOHO_HOST": "bot.example.test",
                "YOHO_PORT": "9001",
            })
        self.assertEqual(cfg.endpoint.host, "bot.example.test")
        self.assertEqual(cfg.endpoint.port, 9001)
        self.assertEqual(cfg.scan.page_size, Config().scan.page_size)

    def test_the_example_env_file_is_readable_and_complete(self):
        """The shipped .env.example must parse and must carry the endpoint."""
        with tempfile.TemporaryDirectory() as tmp, self._cwd(tmp):
            values = read_env_file(ROOT / ".env.example")
            self.assertIn("YOHO_HOST", values)
            cfg = apply_env(Config(), values)
        self.assertTrue(cfg.endpoint.host)
        self.assertIn(cfg.auth.mode, ("token", "password", "auto"))

    def test_the_cli_takes_its_config_path_from_the_environment(self):
        previous = os.environ.get("YOHO_CONFIG")
        os.environ["YOHO_CONFIG"] = "/etc/yoho/config.json"
        try:
            args = build_parser().parse_args([])
        finally:
            if previous is None:
                os.environ.pop("YOHO_CONFIG", None)
            else:
                os.environ["YOHO_CONFIG"] = previous
        self.assertEqual(args.config, "/etc/yoho/config.json")


if __name__ == "__main__":
    unittest.main()
