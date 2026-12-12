import contextlib
import datetime as dt
import io
import json
import os
import stat
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from anton import access, bridge, cli, config, runner
from anton.bridge import ACCESS, TOOLS, Bridge

NOW = dt.datetime(2026, 12, 14, 8, 0, 0, tzinfo=dt.timezone.utc)
SECRETS = ("MERLIN-TOKEN-SECRET", "ANTON-TOKEN-SECRET", "APP-KEY-SECRET", "CLAUDE-SECRET", "TELEGRAM-SECRET",
           "DASHBOARD-SECRET", "PRIVATE-LINE-SECRET")
# values of the private config: they must not leak either
APP_ID, BOT_ID, INSTALLATION, CHAT = "7770001", "7770002", "7770003", "7770004"
PRIVATE = (APP_ID, BOT_ID, INSTALLATION, CHAT, "marker-owner", "marker-repo", "marker-bot", "marker-publisher",
           "marker-author", "marker-label")
CONF = f"""
[github]
app_id = {APP_ID}
bot_name = "marker-bot[bot]"
bot_id = {BOT_ID}
[update]
repo = "marker-owner/marker-repo"
publisher = "marker-publisher"
[daemon]
bridge_daily_limit = 4
bridge_write_limit = 50
bridge_ask_limit = 60
[repos."marker-owner/marker-repo"]
installation_id = {INSTALLATION}
allowed_authors = ["marker-author"]
trigger_label = "marker-label"
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.conf, self.out = root / "conf", root / "out"
        for d in (self.conf, self.out):
            d.mkdir()
        patch = mock.patch.object(runner, "CONF_DIR", self.conf)
        patch.start()
        self.addCleanup(patch.stop)

    def put(self, name: str, text: str) -> Path:
        path = self.conf / name
        path.write_text(text + "\n")
        return path

    def set_up_everything(self):
        self.put("bridge-token", "MERLIN-TOKEN-SECRET" * 3)
        self.put("bridge-token-anton", "ANTON-TOKEN-SECRET" * 3)
        self.put("app-key.pem", "APP-KEY-SECRET")
        self.put("claude-token", "CLAUDE-SECRET")
        self.put("telegram-token", "TELEGRAM-SECRET")
        self.put("telegram-chat", CHAT)
        self.put("dashboard-token", "DASHBOARD-SECRET")
        self.put("private-strings", "PRIVATE-LINE-SECRET")
        self.put("repos.toml", CONF)

    def settings(self, more: str = "") -> config.Settings:
        return config.parse_settings(tomllib.loads(CONF + more))

    def report(self, settings=None):
        settings = settings or self.settings()
        svc = cli.bridge_service(None, settings)
        return access.report("anton", "9.9.9", Bridge(settings, svc, None), cli.bridge_token_files(),
                             access.credentials(self.conf), NOW, extra=access.limits(svc))


class ClassTests(unittest.TestCase):
    def test_every_tool_has_a_class(self):
        self.assertEqual(set(ACCESS), {t["name"] for t in TOOLS})
        self.assertEqual(len(ACCESS), 14)
        self.assertLessEqual(set(ACCESS.values()), set(access.CLASSES))

    def test_a_tool_that_writes_to_github_is_an_outward_write(self):
        for name in ("anton_create_issue", "anton_update_issue", "anton_comment", "anton_create_task", "anton_update_pr",
                     "anton_queue_issue"):
            with self.subTest(name=name):
                self.assertEqual(ACCESS[name], "outward-write")
        self.assertEqual(ACCESS["anton_get_issue"], "foreign-read")
        # a cancelled job of a labelled issue is reported on that public issue
        self.assertEqual((ACCESS["anton_cancel"], ACCESS["anton_update_apply"]), ("outward-write", "internal-write"))


class ReportTests(Base):
    def tools(self, report, client):
        return {t["name"]: (t["group"], t["class"]) for c in report["clients"] if c["name"] == client for t in c["tools"]}

    def test_every_client_gets_every_tool_with_its_class_and_its_limits(self):
        self.set_up_everything()
        report = self.report()
        self.assertEqual(sorted(report), ["clients", "credentials", "schema", "service", "version", "written"])
        self.assertEqual((report["schema"], report["service"], report["version"], report["written"]),
                         (1, "anton", "9.9.9", "2026-12-14T08:00:00Z"))
        self.assertEqual([c["name"] for c in report["clients"]], ["anton", "merlin"])
        for client in report["clients"]:
            with self.subTest(client=client["name"]):
                self.assertEqual(sorted(client), ["extra", "name", "token_changed", "tools"])
                self.assertEqual(client["extra"], {"jobs_per_day": 4, "writes_per_day": 50, "questions_per_day": 60})
                self.assertEqual([t["name"] for t in client["tools"]], [t["name"] for t in TOOLS])
        merlin = self.tools(report, "merlin")
        self.assertEqual(merlin["anton_ask"], ("anton", "own-read"))
        self.assertEqual(merlin["anton_cancel"], ("anton", "outward-write"))
        web = self.settings('allow_tools = ["Read", "WebSearch"]\n')  # the repo's table is the last one in CONF
        with_web = self.tools(self.report(web), "merlin")
        self.assertEqual((with_web["anton_ask"], with_web["anton_answer"]),
                         (("anton", "foreign-read"), ("anton", "foreign-read")))  # answers can carry text from the web
        self.assertEqual(with_web["anton_status"], ("anton", "own-read"))
        self.assertEqual(merlin["anton_get_issue"], ("anton", "foreign-read"))
        self.assertEqual(merlin["anton_create_task"], ("anton", "outward-write"))

    def test_only_the_clients_the_bridge_serves_are_listed(self):
        self.put("bridge-token", "x" * 31)                          # too short: the bridge does not serve it
        token = self.put("bridge-token-anton", "ANTON-TOKEN-SECRET" * 3)
        self.put("bridge-token-other", "y" * 40)                    # not a known client
        os.utime(token, (0, dt.datetime(2026, 10, 11, 12, tzinfo=dt.timezone.utc).timestamp()))
        report = self.report()
        self.assertEqual([c["name"] for c in report["clients"]], list(cli.bridge_tokens()))
        self.assertEqual([(c["name"], c["token_changed"]) for c in report["clients"]], [("anton", "2026-10-11")])

    def test_no_token_file_means_no_client(self):
        self.assertEqual(self.report()["clients"], [])

    def test_the_limits_are_the_ones_the_service_enforces(self):
        svc = cli.bridge_service(None, self.settings())
        self.assertEqual(access.limits(svc)("merlin"), {"jobs_per_day": svc.requester_limits["merlin"],
                                                        "writes_per_day": svc.write_limit, "questions_per_day": svc.ask_limit})
        svc.write_limit = None
        self.assertEqual(access.limits(svc)("stranger"), {"questions_per_day": 60})   # a limit that is not set is left out

    def test_extra_is_optional_and_checked(self):
        self.put("bridge-token", "MERLIN-TOKEN-SECRET" * 3)
        b, files = Bridge(self.settings(), None, None), cli.bridge_token_files()
        for extra in (None, lambda who: {}, lambda who: None):
            with self.subTest(extra=extra):
                self.assertNotIn("extra", access.report("anton", "1", b, files, [], NOW, extra)["clients"][0])
        seen = access.report("anton", "1", b, files, [], NOW, extra=lambda who: {"who": who, "n": 3})
        self.assertEqual(seen["clients"][0]["extra"], {"who": "merlin", "n": 3})
        for bad in ({f"k{i}": i for i in range(9)}, {"Upper": 1}, {"k": 1.5}, {"k": True}, {"k": {"nested": 1}},
                    {"k": "x" * 65}, {"k" * 31: 1}, {3: 1}, ["k"], {"k": -1}, {"k": 10 ** 10}, {"k": ""},
                    {"k": "two words"}, {"k": "/a/path"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                access.report("anton", "1", b, files, [], NOW, extra=lambda who: bad)

    def test_credentials_are_named_but_never_shown(self):
        self.set_up_everything()
        os.utime(self.conf / "app-key.pem", (0, dt.datetime(2026, 9, 1, 12, tzinfo=dt.timezone.utc).timestamp()))
        report = self.report()
        self.assertEqual(report["credentials"], [
            {"name": "github-app", "kind": "app-key", "present": True, "changed": "2026-09-01", "scopes": []},
            {"name": "claude", "kind": "oauth", "present": True, "changed": report["credentials"][1]["changed"], "scopes": []},
            {"name": "telegram", "kind": "bot-token", "present": True, "changed": report["credentials"][2]["changed"],
             "scopes": []}])
        text = json.dumps(report)
        for marker in SECRETS + PRIVATE + (str(self.conf), self.tmp.name, "bridge-token", "app-key.pem", "claude-token",
                                           "telegram-token", "/"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, text)

    def test_the_credential_files_are_the_ones_the_code_reads(self):
        by_name = {c.name: c.files for c in access.credentials(runner.CONF_DIR)}
        self.assertEqual(by_name["github-app"], (runner.CONF_DIR / runner.KEY_PATH.name,))
        self.assertEqual(by_name["claude"], (self.conf / "claude-token",))
        self.assertEqual(by_name["telegram"], (self.conf / "telegram-token",))

    def test_a_missing_credential_is_reported_as_missing(self):
        self.put("bridge-token", "MERLIN-TOKEN-SECRET" * 3)
        self.put("claude-token", "CLAUDE-SECRET")
        by_name = {c["name"]: c for c in self.report()["credentials"]}
        for name in ("github-app", "telegram"):
            with self.subTest(name=name):
                self.assertEqual((by_name[name]["present"], by_name[name]["changed"]), (False, None))
        self.assertTrue(by_name["claude"]["present"])
        self.assertRegex(by_name["claude"]["changed"], r"^\d{4}-\d\d-\d\d$")


class WriteTests(Base):
    def test_the_file_is_replaced_in_one_step_and_readable_by_everyone(self):
        (self.out / "anton.json").write_text("old")
        old = os.umask(0o077)                                        # as the command line sets it
        self.addCleanup(os.umask, old)
        target = access.write({"schema": 1, "service": "anton", "note": "Grüße"}, self.out, "anton")
        self.assertEqual(json.loads(target.read_text()), {"schema": 1, "service": "anton", "note": "Grüße"})
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
        self.assertEqual([p.name for p in self.out.iterdir()], ["anton.json"])   # no temporary file is left

    def test_a_failure_leaves_no_temporary_file(self):
        with self.assertRaises(TypeError):
            access.write({"bad": object()}, self.out, "anton")
        self.assertEqual(list(self.out.iterdir()), [])


class ConfigTests(Base):
    def load(self, text):
        return config.parse_access(tomllib.loads(text))

    def test_the_section_is_optional_and_checked(self):
        self.assertIsNone(self.load(""))
        self.assertIsNone(self.settings().access)
        self.assertEqual(self.load('[access]\ndir = "/srv/agent-access"'), config.AccessConfig(Path("/srv/agent-access"), "anton"))
        self.assertEqual(self.load('[access]\ndir = "/x"\nname = "anton-2"').name, "anton-2")
        for bad in ('access = 1', '[access]', '[access]\ndir = "relative"', '[access]\ndir = 3',
                    '[access]\ndir = "/x"\nname = "../etc"', '[access]\ndir = "/x"\nname = "A"'):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(bad)

    def test_config_check_loads_the_section(self):
        for more, said in (('[access]\ndir = "/srv/agent-access"\n', "access report on"), ("", "access report off")):
            path = self.put("repos.toml", CONF + more)
            with mock.patch.object(cli.config, "load_settings", return_value=config.load_settings(path)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.cmd_config_check(mock.Mock()), 0)
            self.assertIn(said, out.getvalue())
        path = self.put("repos.toml", CONF + '[access]\ndir = "relative"\n')
        with self.assertRaises(config.ConfigError):
            config.load_settings(path)


class PublishTests(Base):
    def publish(self, more):
        self.set_up_everything()
        settings = self.settings(more)
        svc = cli.bridge_service(None, settings)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cli._publish_access(settings, Bridge(settings, svc, None), svc)
        return err.getvalue()

    def test_the_report_is_written_when_the_section_is_there(self):
        self.assertEqual(self.publish(f'[access]\ndir = "{self.out}"'), "")
        report = json.loads((self.out / "anton.json").read_text())
        self.assertEqual((report["service"], report["version"], [c["name"] for c in report["clients"]]),
                         ("anton", cli.__version__, ["anton", "merlin"]))
        self.assertEqual(report["clients"][0]["extra"], {"jobs_per_day": 4, "writes_per_day": 50, "questions_per_day": 60})
        self.assertEqual([c["name"] for c in report["credentials"]], ["github-app", "claude", "telegram"])

    def test_the_name_from_the_section_names_the_file(self):
        self.assertEqual(self.publish(f'[access]\ndir = "{self.out}"\nname = "anton-2"'), "")
        self.assertEqual([p.name for p in self.out.iterdir()], ["anton-2.json"])

    def test_nothing_is_written_without_the_section(self):
        self.assertEqual(self.publish(""), "")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_directory_that_cannot_be_written_is_said_and_does_not_stop_the_service(self):
        message = self.publish(f'[access]\ndir = "{self.out}/missing"')
        self.assertEqual(message, "access report not written: FileNotFoundError\n")
        self.assertNotIn(str(self.out), message)

    def test_no_failure_stops_the_service(self):
        with mock.patch.object(Bridge, "access", side_effect=KeyError("a tool without a class")):
            self.assertEqual(self.publish(f'[access]\ndir = "{self.out}"'), "access report not written: KeyError\n")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_the_command_prints_the_same_report(self):
        self.set_up_everything()
        with mock.patch.object(cli.config, "load_settings", return_value=self.settings()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["access"]), 0)
        report = json.loads(out.getvalue())
        self.assertEqual([c["name"] for c in report["clients"]], ["anton", "merlin"])
        self.assertEqual(len(report["clients"][0]["tools"]), 14)
        for marker in SECRETS + PRIVATE + (str(self.conf),):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, out.getvalue())

    def serve(self, more):
        """Run `anton serve` with everything around the bridge replaced: no socket, no pool, no poller."""
        settings, state = self.settings(more), Path(self.tmp.name) / "state"
        with contextlib.ExitStack() as stack:
            for target, name, value in ((cli.config, "load_settings", mock.Mock(return_value=settings)),
                                        (cli, "STATE_DIR", state), (cli, "LOCK_PATH", state / "serve.lock"),
                                        (cli, "DB_PATH", state / "queue.db"), (cli.runner, "gc_jobs", mock.Mock(return_value=0)),
                                        (cli.updater, "mark_running", mock.Mock()), (cli, "Dispatcher", mock.Mock()),
                                        (cli, "TelegramNotifier", mock.Mock()), (cli, "Pool", mock.Mock()),
                                        (cli.poller, "poll_forever", mock.Mock()), (cli.signal, "signal", mock.Mock())):
                stack.enter_context(mock.patch.object(target, name, value))
            served = stack.enter_context(mock.patch.object(cli.bridge, "serve"))
            cli.Pool.return_value.drain.return_value = 0
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(cli.cmd_serve(mock.Mock()), 0)
        return served

    def test_serve_writes_the_report_when_it_starts_the_bridge(self):
        self.set_up_everything()
        served = self.serve(f'[access]\ndir = "{self.out}"')
        self.assertEqual(sorted(served.call_args.args[1]), ["anton", "merlin"])
        report = json.loads((self.out / "anton.json").read_text())
        self.assertEqual([c["name"] for c in report["clients"]], ["anton", "merlin"])
        self.assertEqual(report["clients"][1]["extra"], {"jobs_per_day": 4, "writes_per_day": 50, "questions_per_day": 60})

    def test_serve_without_a_bridge_writes_nothing(self):
        served = self.serve(f'[access]\ndir = "{self.out}"')      # no token file: no chat bridge
        served.assert_not_called()
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
