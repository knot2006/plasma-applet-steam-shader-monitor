import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest.mock import mock_open, patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_shaders", ROOT / "contents/scripts/check_shaders.py")
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class ShaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.steam = self.home / ".local/share/Steam"
        self.started_at = datetime(2026, 10, 26, 12, 0, 0).timestamp() + 0.5
        self.command = "123 /steam/fossilize_replay --num-threads 8 /steam/steamapps/shadercache/222/cache.foz\n"
        self.process = subprocess.CompletedProcess([], 0, self.command, "")
        self.runtime = self.home / "runtime"
        self.runtime.mkdir()
        self.mock_file = self.runtime / "steam_shader_mock.json"
        self.patch(patch.dict(os.environ, {"HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.runtime)}))
        self.run_process = self.patch(patch.object(helper.subprocess, "run", return_value=self.process))
        self.patch(patch.object(helper, "process_start_time", return_value=self.started_at))

    def patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def write_steam(self, log, steam=None):
        steam = steam or self.steam
        (steam / "logs").mkdir(parents=True, exist_ok=True)
        (steam / "logs/shader_log.txt").write_text(log)
        (steam / "steamapps").mkdir(exist_ok=True)
        for app_id, title in (("111", "Old Game"), ("222", "Current Game")):
            (steam / "steamapps" / f"appmanifest_{app_id}.acf").write_text(f'"name" "{title}"\n')

    def test_current_progress_ignores_other_games(self):
        self.write_steam(
            "[2026-10-26 12:00:01] Still replaying 222 (42%, 42/100).\n"
            "[2026-10-26 12:00:02] Still replaying 111 (100%, 100/100).\n"
        )
        info = helper.check()
        self.assertEqual((info["app_id"], info["game"], info["percent"], info["counts"]),
                         ("222", "Current Game", 42, "42/100"))

    def test_stale_other_game_does_not_replace_process_id(self):
        self.write_steam("[2026-10-26 11:00:00] Still replaying 111 (100%, 100/100).\n")
        info = helper.check()
        self.assertEqual((info["app_id"], info["game"], info["percent"]), ("222", "Current Game", 0))
        self.assertEqual(info["counts"], "")

    def test_stale_same_game_does_not_report_previous_run(self):
        self.write_steam("[2026-10-26 11:59:59] Still replaying 222 (100%, 100/100).\n")
        self.assertEqual(helper.check()["percent"], 0)

    def test_timestamp_precision_and_optional_counts(self):
        self.write_steam("[2026-10-26 12:00:00] Still replaying 222 (7%).\n")
        info = helper.check()
        self.assertEqual((info["percent"], info["counts"]), (7, ""))

    def test_percentage_uses_counts_instead_of_logged_percentage(self):
        for counts, expected in (("30474/2835611", 1), ("0/2815251", 0),
                                 (" 42 / 100 ", 42), ("999/1000", 99),
                                 ("100/100", 100), ("101/100", 100)):
            with self.subTest(counts=counts):
                self.write_steam(f"[2026-10-26 12:00:01] Still replaying 222 (50%, {counts}).\n")
                info = helper.check()
                self.assertEqual((info["percent"], info["status"], info["counts"]),
                                 (expected, f"{expected}%", counts.lstrip()))

    def test_multi_pass_job_reports_current_pass(self):
        # Taken from a real job: Steam's percentage averages both passes.
        lines = (
            "[2026-10-26 12:00:00] Starting processing job for app 222!\n",
            "[2026-10-26 12:00:00] Starting replay of FOZ databases for AppID 222 with /steam/fossilize_replay in:\n"
            "[2026-10-26 12:00:00] Still replaying 222 (0%, 0/1980).\n",
            "[2026-10-26 12:00:10] Still replaying 222 (48%, 894/917).\n",
            "[2026-10-26 12:00:14] Starting replay of FOZ databases for AppID 222 with /steam/fossilize_replay in:\n"
            "[2026-10-26 12:00:14] Still replaying 222 (50%, 0/4393).\n",
        )
        previous_job = "".join(lines).replace("2026-10-26", "2026-10-25")
        for end, expected in ((1, (0, 0, "")), (2, (1, 0, "0/1980")), (3, (1, 97, "894/917")), (4, (2, 0, "0/4393"))):
            with self.subTest(expected=expected):
                self.write_steam(previous_job + "".join(lines[:end]))
                info = helper.check()
                self.assertEqual((info["pass"], info["percent"], info["counts"]), expected)

    def test_pass_is_known_late_in_a_long_job(self):
        self.write_steam(
            "[2026-10-26 12:00:00] Starting processing job for app 222!\n"
            "[2026-10-26 12:00:00] Starting replay of FOZ databases for AppID 222 with /steam/fossilize_replay in:\n"
            + "[2026-10-26 12:00:01] Still replaying 222 (1%, 20/1000).\n" * 2000
        )
        self.assertEqual(helper.check()["pass"], 1)

    def test_pass_is_unknown_without_job_start(self):
        self.write_steam("[2026-10-26 12:00:01] Still replaying 222 (42%, 42/100).\n")
        self.assertEqual(helper.check()["pass"], 0)

    def test_unusable_counts_fall_back_to_logged_percentage(self):
        for counts in ("0/0", "unknown", "42/100 extra"):
            with self.subTest(counts=counts):
                self.write_steam(f"[2026-10-26 12:00:01] Still replaying 222 (7%, {counts}).\n")
                self.assertEqual(helper.check()["percent"], 7)

    def test_unreadable_process_start_does_not_trust_old_progress(self):
        self.write_steam("[2026-10-26 12:00:01] Still replaying 222 (100%, 100/100).\n")
        helper.process_start_time.return_value = None
        self.assertEqual(helper.check()["percent"], 0)

    def test_bad_timestamp_does_not_hide_valid_progress(self):
        self.write_steam(
            "[2026-10-26 12:00:01] Still replaying 222 (42%, 42/100).\n"
            "[invalid] Still replaying 222 (100%, 100/100).\n"
        )
        self.assertEqual(helper.check()["percent"], 42)

    def test_native_steam_roots(self):
        for relative in (".local/share/Steam", ".steam/debian-installation", ".steam/steam", ".steam/root"):
            with self.subTest(root=relative), tempfile.TemporaryDirectory() as home:
                steam = Path(home) / relative
                self.write_steam("[2026-10-26 12:00:01] Still replaying 222 (42%, 42/100).\n", steam)
                with patch.dict(os.environ, {"HOME": home}):
                    info = helper.check()
                self.assertEqual((info["game"], info["percent"]), ("Current Game", 42))

    def test_steam_root_symlink(self):
        steam = self.home / "custom install"
        self.write_steam("[2026-10-26 12:00:01] Still replaying 222 (42%, 42/100).\n", steam)
        (self.home / ".steam").mkdir()
        (self.home / ".steam/root").symlink_to(steam, target_is_directory=True)
        self.assertEqual(helper.check()["game"], "Current Game")

    def test_secondary_library_modern_and_legacy_locations(self):
        self.write_steam("")
        (self.steam / "steamapps/appmanifest_222.acf").unlink()
        library = self.home / "External Library"
        (library / "steamapps").mkdir(parents=True)
        (library / "steamapps/appmanifest_222.acf").write_text('"name" "External Game"\n')
        for folder in ("steamapps", "config"):
            with self.subTest(folder=folder):
                vdf = self.steam / folder / "libraryfolders.vdf"
                vdf.parent.mkdir(exist_ok=True)
                vdf.write_text(f'"libraryfolders"\n{{\n"1"\n{{\n"path" "{library}"\n}}\n}}\n')
                self.assertEqual(helper.check()["game"], "External Game")
                vdf.unlink()

    def test_idle_without_process(self):
        self.process.returncode = 1
        self.process.stdout = ""
        self.assertFalse(helper.check()["active"])

    def test_replay_without_shader_cache_is_idle(self):
        self.process.stdout = "99 /tmp/fossilize_replay --help\n"
        self.assertFalse(helper.check()["active"])

    def test_pgrep_failure_is_not_reported_as_idle(self):
        self.process.returncode = 3
        with self.assertRaises(RuntimeError):
            helper.check()

    def test_threads_and_id_come_from_same_process(self):
        self.process.stdout = "99 /tmp/fossilize_replay --num-threads 99\n" + self.command
        info = helper.check()
        self.assertEqual((info["app_id"], info["threads"]), ("222", 8))
        self.assertEqual(self.run_process.call_args.args[0],
                         ["pgrep", "-u", str(os.getuid()), "-ax", "fossilize_repla"])

    def test_mock_simulation_still_works(self):
        data = {"active": True, "game": "Simulation", "percent": 65}
        self.mock_file.write_text(json.dumps(data))
        self.assertEqual(helper.check(), data)

    def test_unusable_mock_is_ignored(self):
        def stale():
            self.mock_file.write_text('{"active": true, "game": "Simulation"}')
            old = time.time() - helper.MOCK_MAX_AGE - 5
            os.utime(self.mock_file, (old, old))

        for name, create in (("stale", stale), ("fifo", lambda: os.mkfifo(self.mock_file)),
                             ("not an object", lambda: self.mock_file.write_text("[]")),
                             ("invalid", lambda: self.mock_file.write_text("{"))):
            with self.subTest(name):
                create()
                self.assertEqual(helper.check()["app_id"], "222")
                self.mock_file.unlink()

    def test_mock_needs_runtime_directory(self):
        with patch.dict(os.environ):
            del os.environ["XDG_RUNTIME_DIR"]
            self.assertEqual(helper.check()["app_id"], "222")


class ProcessStartTests(unittest.TestCase):
    def test_current_process_start_is_in_past(self):
        started_at = helper.process_start_time(os.getpid())
        self.assertIsNotNone(started_at)
        self.assertLessEqual(started_at, time.time())
        self.assertGreater(started_at, time.time() - 120)

    def test_missing_process_returns_none(self):
        self.assertIsNone(helper.process_start_time("not-a-pid"))

    def test_process_name_can_contain_parentheses(self):
        ticks = 123 * os.sysconf("SC_CLK_TCK")
        stat = "123 (a name ) with (parentheses)) " + " ".join(["S"] + ["0"] * 18 + [str(ticks)])
        with patch("builtins.open", side_effect=[mock_open(read_data=stat)(), mock_open(read_data="btime 1000\n")()]):
            self.assertEqual(helper.process_start_time("123"), 1123)


class ProcessMatchTests(unittest.TestCase):
    def test_only_real_replay_processes_are_active(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory, "XDG_RUNTIME_DIR": directory}):
            if helper.check()["active"]:
                self.skipTest("Steam is processing shaders")
            for name, expected in (("unrelated", False), ("fossilize_replay", True)):
                with self.subTest(name=name):
                    script = Path(directory) / name
                    script.write_text("#!/bin/sh\necho ready\nread line\n")
                    script.chmod(0o755)
                    with subprocess.Popen([str(script), "fossilize_replay", "/steam/shadercache/222/cache.foz"],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
                        process.stdout.readline()
                        info = helper.check()
                        process.stdin.close()
                    self.assertEqual((info["active"], info["app_id"]), (expected, "222" if expected else ""))


class CliTests(unittest.TestCase):
    def test_helper_cli_with_native_root_and_live_process_timing(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            steam = home / ".steam/debian-installation"
            (steam / "logs").mkdir(parents=True)
            (steam / "steamapps").mkdir()
            (steam / "steamapps/appmanifest_222.acf").write_text('"name" "Current Game"\n')
            binaries = home / "bin"
            binaries.mkdir()
            pgrep = binaries / "pgrep"
            pgrep.write_text(f'''#!{sys.executable}
import os
from datetime import datetime
from pathlib import Path
steam = Path.home() / ".steam/debian-installation"
timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
(steam / "logs/shader_log.txt").write_text(f"[{{timestamp}}] Still replaying 222 (42%, 42/100).\\n")
print(f"{{os.getppid()}} fossilize_replay --num-threads 8 {{steam}}/steamapps/shadercache/222/cache.foz")
''')
            pgrep.chmod(0o755)
            env = dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=str(home), PATH=str(binaries) + os.pathsep + os.environ["PATH"])
            result = subprocess.run([sys.executable, str(ROOT / "contents/scripts/check_shaders.py")],
                                    env=env, capture_output=True, text=True, timeout=5, check=True)
            info = json.loads(result.stdout)
            self.assertEqual((info["active"], info["app_id"], info["game"], info["percent"], info["threads"]),
                             (True, "222", "Current Game", 42, 8))


if __name__ == "__main__":
    unittest.main()
