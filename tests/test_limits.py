"""Unit and integration tests for bin/limits and bin/wlimits."""
from datetime import datetime, timedelta, timezone
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

REPO = pathlib.Path(__file__).resolve().parents[1]


def load_limits_module(home_dir):
    env_prev = os.environ.get("LIMITS_HOME")
    os.environ["LIMITS_HOME"] = str(home_dir)
    try:
        loader = importlib.machinery.SourceFileLoader("limits_mod", str(REPO / "bin/limits"))
        spec = importlib.util.spec_from_loader("limits_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod
    finally:
        if env_prev is None:
            os.environ.pop("LIMITS_HOME", None)
        else:
            os.environ["LIMITS_HOME"] = env_prev


class LimitsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dotfiles-limits-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.cache = self.home / ".cache/agent_limits"
        self.cache.mkdir(parents=True)
        self.limits = load_limits_module(self.home)

    def test_agy_cache_recomputes_reset_from_iso_and_clears_expired_5h_window(self):
        now = time.time()
        past_iso = datetime.fromtimestamp(now - 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        future_iso = datetime.fromtimestamp(now + 100_000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        raw = {
            "email": "testuser@example.invalid",
            "quota": {
                "3p-5h": {
                    "remaining_fraction": 1.0,
                    "reset_time": "1970-01-01T00:00:00Z",
                    "reset_in_seconds": 0,
                },
                "3p-weekly": {
                    "remaining_fraction": 1.0,
                    "reset_time": "1970-01-01T00:00:00Z",
                    "reset_in_seconds": 0,
                },
                "gemini-5h": {
                    "remaining_fraction": 0.42,
                    "reset_time": past_iso,
                    "reset_in_seconds": 10_900,
                },
                "gemini-weekly": {
                    "remaining_fraction": 0.80,
                    "reset_time": future_iso,
                    "reset_in_seconds": 500_000,
                },
            },
        }
        (self.cache / "agy.json").write_text(json.dumps(raw))
        os.utime(self.cache / "agy.json", (now - 60_000, now - 60_000))

        res = self.limits.fetch_agy_quotas(fast_mode=True, filter_target="all", quiet=True)
        self.assertEqual(set(res.keys()), {"agy"})  # agy2/agy3 absent when unconfigured
        q = res["agy"]["data"]["quota"]
        # Expired 5h window resets to 100% and drops stale reset_in_seconds
        self.assertEqual(q["gemini-5h"]["remaining_fraction"], 1.0)
        self.assertIsNone(q["gemini-5h"]["reset_in_seconds"])
        # Future weekly window reflects remaining time from reset_time (~100_000s), not 500_000s
        self.assertAlmostEqual(q["gemini-weekly"]["reset_in_seconds"], 100_000, delta=10)
        # Unused 1970 sentinel stays at 100% with no reset countdown
        self.assertEqual(q["3p-weekly"]["remaining_fraction"], 1.0)
        self.assertIsNone(q["3p-weekly"]["reset_in_seconds"])

        report = self.limits.capture_report(None, None, None, res, filter_target="agy")
        self.assertNotIn("3P (Claude/GPT)", report)

        # Once 3P quota is actually used, its rows and weekly bottleneck appear
        raw["quota"]["3p-weekly"]["remaining_fraction"] = 0.25
        raw["quota"]["3p-weekly"]["reset_time"] = future_iso
        (self.cache / "agy.json").write_text(json.dumps(raw))
        res_used = self.limits.fetch_agy_quotas(fast_mode=True, filter_target="agy", quiet=True)
        self.assertAlmostEqual(self.limits.rem_7d_agy(res_used["agy"]), 25.0)
        report_used = self.limits.capture_report(None, None, None, res_used, filter_target="agy")
        self.assertIn("3P (Claude/GPT) 7d:", report_used)

    def test_codex_free_30d_label_stale_notice_and_expired_reset_at(self):
        now = time.time()
        # Cached 10 days ago with reset_at 2 days ago, but huge relative reset_after_seconds
        stale_payload = {
            "status": "ok",
            "agent": "codex",
            "account": "person@example.invalid",
            "email": "person@example.invalid",
            "plan_type": "free",
            "usage": {
                "rate_limit": {
                    "allowed": False,
                    "limit_reached": True,
                    "primary_window": {
                        "used_percent": 100,
                        "limit_window_seconds": 2_592_000,
                        "reset_after_seconds": 900_000,
                        "reset_at": int(now - 172_800),
                    },
                    "secondary_window": None,
                }
            },
        }
        cache_path = self.cache / "codex_quota.json"
        cache_path.write_text(json.dumps(stale_payload))
        os.utime(cache_path, (now - 864_000, now - 864_000))

        auth = self.home / ".codex/auth.json"
        auth.parent.mkdir()
        auth.write_text(json.dumps({"tokens": {"access_token": "expired-tok"}}))

        orig_urlopen = urllib.request.urlopen
        self.addCleanup(setattr, urllib.request, "urlopen", orig_urlopen)

        def fail_401(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", None, None)

        urllib.request.urlopen = fail_401
        res = self.limits.fetch_codex_quota()
        self.assertTrue(res.get("stale"))
        self.assertIn("token wygasł", res.get("stale_error", ""))
        pw = res["usage"]["rate_limit"]["primary_window"]
        self.assertEqual(pw["used_percent"], 0.0)
        self.assertIsNone(pw["reset_at"])

        report = self.limits.capture_report(None, None, {"codex": res}, {}, filter_target="codex")
        self.assertIn("Limit 30-dniowy:", report)
        self.assertNotIn("Limit 720-godzinny:", report)
        self.assertIn("token wygasł", report)
        self.assertAlmostEqual(self.limits.rem_7d_codex(res), 100.0)

    def test_codex_profiles_use_their_own_token_and_cache(self):
        names = lambda target: [p["name"] for p in self.limits.select_codex_profiles(target)]
        self.assertEqual(names("all"), ["codex"])  # codex2 absent when unconfigured
        for directory, token in ((".codex", "tok-1"), (".codex-profile2", "tok-2")):
            (self.home / directory).mkdir()
            (self.home / directory / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}))
        self.assertEqual(names("all"), ["codex", "codex2"])
        self.assertEqual(names("codex-all"), ["codex", "codex2"])
        self.assertEqual(names("codex"), ["codex"])
        self.assertEqual(names("codex2"), ["codex2"])
        self.assertEqual(names("agy"), [])

        orig_urlopen = urllib.request.urlopen
        self.addCleanup(setattr, urllib.request, "urlopen", orig_urlopen)
        used = {"Bearer tok-1": 10, "Bearer tok-2": 70}

        def usage(req, timeout=None):
            window = {
                "used_percent": used[req.get_header("Authorization")],
                "limit_window_seconds": 604_800,
                "reset_at": int(time.time() + 100_000),
            }
            return io.BytesIO(json.dumps({"rate_limit": {"secondary_window": window}}).encode())

        urllib.request.urlopen = usage
        _, _, live, *_ = self.limits.fetch_all_live(filter_target="codex-all")
        _, _, cached, *_ = self.limits.load_cached_snapshot(filter_target="codex-all")
        for res in (live, cached):
            self.assertAlmostEqual(self.limits.rem_7d_codex(res["codex"]), 90.0)
            self.assertAlmostEqual(self.limits.rem_7d_codex(res["codex2"]), 30.0)
        report = self.limits.capture_report(None, None, live, {}, filter_target="codex-all")
        self.assertIn("codex2", report)
        events = self.limits.collect_reset_timeline_events(None, None, live, {}, "codex-all")
        self.assertEqual({e["name"] for e in events}, {"codex", "codex2"})

    def test_claude_linux_credentials_file_and_cursor_cli_config_email(self):
        # Claude credentials via ~/.claude/.credentials.json + email via ~/.claude.json (no `security` binary)
        claude_dir = self.home / ".claude"
        claude_dir.mkdir()
        (claude_dir / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "tok-claude", "subscriptionType": "max"}})
        )
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "linuxuser@example.invalid"}})
        )

        # Cursor email via ~/.cursor/cli-config.json + token via ~/.config/cursor/auth.json
        cursor_dir = self.home / ".cursor"
        cursor_dir.mkdir()
        (cursor_dir / "cli-config.json").write_text(
            json.dumps({"authInfo": {"email": "cursoruser@example.invalid"}})
        )
        cursor_auth = self.home / ".config/cursor"
        cursor_auth.mkdir(parents=True)
        (cursor_auth / "auth.json").write_text(json.dumps({"accessToken": "tok-cursor"}))

        future_iso = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        future_ms = str(int((time.time() + 5 * 86400) * 1000))

        orig_urlopen = urllib.request.urlopen
        self.addCleanup(setattr, urllib.request, "urlopen", orig_urlopen)

        class FakeResp:
            def __init__(self, payload):
                self._payload = json.dumps(payload).encode()

            def read(self):
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            if "anthropic.com" in req.full_url:
                return FakeResp(
                    {
                        "five_hour": {"utilization": 25.0, "resets_at": future_iso},
                        "seven_day": {"utilization": 40.0, "resets_at": future_iso},
                    }
                )
            return FakeResp(
                {
                    "billingCycleEnd": future_ms,
                    "planUsage": {
                        "limit": 2000,
                        "remaining": 1250,
                        "totalPercentUsed": 37.5,
                        "autoPercentUsed": 10.0,
                        "apiPercentUsed": 27.5,
                    },
                }
            )

        urllib.request.urlopen = fake_urlopen
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = "/nonexistent"
        try:
            claude_res = self.limits.fetch_claude_quota()
            cursor_res = self.limits.fetch_cursor_quota()
        finally:
            os.environ["PATH"] = orig_path

        self.assertEqual(claude_res["status"], "ok", claude_res)
        self.assertEqual(cursor_res["status"], "ok", cursor_res)
        self.assertEqual((self.cache / "claude_quota.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.cache / "cursor_quota.json").stat().st_mode & 0o777, 0o600)

        report = self.limits.capture_report(claude_res, cursor_res, None, {}, filter_target="all")
        self.assertIn("lin... · Claude Max", report)
        self.assertIn("cur...", report)
        self.assertIn("(wydano $7.50)", report)

    def test_clip_ansi_line_preserves_reset_and_never_emits_osc4(self):
        colored = f"{self.limits.BOLD}{self.limits.CYAN}🌐 agy3 — bardzo długi wiersz testowy{self.limits.RESET}"
        clipped = self.limits.clip_ansi_line(colored, 12)
        self.assertTrue(clipped.endswith(self.limits.RESET))
        self.assertNotIn("\033]4;", clipped)
        visible = self.limits._ANSI_ESCAPE_RE.sub("", clipped)
        self.assertLessEqual(sum(self.limits._char_display_width(c) for c in visible), 12)

    def test_wlimits_wrapper_and_unknown_filter_exit_code(self):
        env = dict(os.environ, LIMITS_HOME=str(self.home), PATH="/usr/bin:/bin")
        bad = subprocess.run(
            ["/bin/bash", str(REPO / "bin/wlimits"), "unknown-agent"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("nieznany filtr", bad.stderr)

        # Non-TTY stdout renders one clean tight snapshot without OSC 4 palette rewrites
        ok = subprocess.run(
            ["/bin/bash", str(REPO / "bin/wlimits"), "15", "--no-color"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("=== POZOSTAŁE LIMITY AGENTÓW AI ===", ok.stdout)
        self.assertNotIn("\033", ok.stdout)

    def test_wlimits_tty_uses_alt_screen_quits_on_q_and_never_sends_osc4(self):
        import pty
        import select
        import signal

        pid, fd = pty.fork()
        if pid == 0:
            os.environ["LIMITS_HOME"] = str(self.home)
            os.environ["PATH"] = "/bin"
            os.environ["TERM"] = "xterm-256color"
            os.environ.pop("NO_COLOR", None)
            os.execv(sys.executable, [sys.executable, str(REPO / "bin/limits"), "-w", "60", "codex"])

        captured = bytearray()
        sent_q = False
        exit_status = None
        deadline = time.monotonic() + 6.0
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    captured.extend(chunk)
                    if not sent_q and b"[q] wyjd" in captured:
                        os.write(fd, b"q")
                        sent_q = True
                wpid, st = os.waitpid(pid, os.WNOHANG)
                if wpid == pid:
                    exit_status = st
                    break
        finally:
            if exit_status is None:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
                _, exit_status = os.waitpid(pid, 0)
            try:
                os.close(fd)
            except OSError:
                pass

        self.assertTrue(sent_q, captured.decode("utf-8", errors="replace"))
        self.assertEqual(os.waitstatus_to_exitcode(exit_status), 0)
        raw = bytes(captured)
        self.assertIn(b"\033[?1049h", raw)
        self.assertIn(b"\033[?1049l", raw)
        self.assertNotIn(b"\033]4;", raw)

    def test_probe_forces_file_token_storage_only_for_secondary_profiles(self):
        (self.home / ".agy-profile2").mkdir()
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        env_log = self.root / "agy_env.jsonl"
        agy_stub = bin_dir / "agy"
        agy_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, time\n"
            f"log = pathlib.Path({str(env_log)!r})\n"
            "entry = {'home': os.environ.get('HOME'), 'force_file': os.environ.get('AGY_CLI_FORCE_FILE_TOKEN_STORAGE')}\n"
            "with log.open('a') as f:\n"
            "    f.write(json.dumps(entry) + '\\n')\n"
            "name = 'agy2' if os.environ.get('HOME', '').endswith('.agy-profile2') else 'agy'\n"
            "cache = pathlib.Path(os.environ['LIMITS_HOME']) / '.cache/agent_limits' / f'{name}.json'\n"
            "cache.parent.mkdir(parents=True, exist_ok=True)\n"
            "cache.write_text(json.dumps({'email': f'{name}@example.invalid', 'quota': {}}))\n"
            "time.sleep(0.2)\n"
        )
        agy_stub.chmod(0o755)
        prev = os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
        os.environ["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        try:
            res = self.limits.fetch_agy_quotas(force_refresh=True, filter_target="agy-all", quiet=True)
        finally:
            if prev is None:
                os.environ.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
            else:
                os.environ["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = prev
        self.assertEqual(res["agy"]["status"], "ok")
        self.assertEqual(res["agy2"]["status"], "ok")
        seen = {row["home"]: row["force_file"] for row in (json.loads(line) for line in env_log.read_text().splitlines())}
        self.assertIsNone(seen[str(self.home)])
        self.assertEqual(seen[str(self.home / ".agy-profile2")], "1")

    def _codex(self, used_5h, used_7d, **usage):
        now = time.time()
        return {
            "status": "ok",
            "usage": {
                "rate_limit": {
                    "limit_reached": used_5h >= 100 or used_7d >= 100,
                    "primary_window": {
                        "used_percent": used_5h, "limit_window_seconds": 18_000, "reset_at": now + 7_230,
                    },
                    "secondary_window": {
                        "used_percent": used_7d, "limit_window_seconds": 604_800, "reset_at": now + 200_000,
                    },
                },
                **usage,
            },
        }

    def test_blocked_agents_sort_below_available_and_show_return_time(self):
        claude = {
            "status": "ok",
            "usage": {
                "five_hour": {"utilization": 19.0},
                "seven_day": {"utilization": 69.0},
                "seven_day_opus": {"utilization": 50.0},
            },
        }
        codex = self._codex(100, 24, rate_limit_reached_type={"type": "workspace_owner_credits_depleted"})
        report = self.limits.capture_report(claude, None, {"codex": codex}, {}, filter_target="all")
        plain = self.limits._ANSI_ESCAPE_RE.sub("", report)
        self.assertLess(plain.index("🤖 claude"), plain.index("🧠 codex"))
        self.assertIn("ZABLOKOWANY (limit wyczerpany, wraca za 2h 0m)", plain)
        self.assertIn("Brak kredytów workspace", plain)
        self.assertIn("Opus 7d:", plain)
        events = self.limits.collect_reset_timeline_events(None, claude, {"codex": codex}, {}, "all")
        self.assertIn(("codex", "5h"), {(e["name"], e["kind"]) for e in events})

        weekly = self.limits.capture_report(None, None, {"codex": self._codex(10, 100)}, {}, filter_target="codex")
        self.assertIn("limit 7-dniowy wyczerpany", weekly)
        # Kredyty pozwalają pracować dalej, więc to nie jest blokada
        self.assertEqual(self.limits.blocked_windows("codex", self._codex(100, 24, credits={"has_credits": True})), [])

    def test_agy_5h_block_is_not_reported_as_weekly(self):
        quota = {
            "gemini-5h": {"remaining_fraction": 0, "disabled": True, "reset_in_seconds": 3_600},
            "gemini-weekly": {"remaining_fraction": 0.5, "reset_in_seconds": 90_000},
        }
        res = {"agy": {"status": "ok", "data": {"quota": quota}, "age_seconds": 0}}
        report = self.limits.capture_report(None, None, None, res, filter_target="agy")
        self.assertIn("limit wyczerpany, wraca za 1h 0m", report)
        self.assertNotIn("tygodniowy wyczerpany", report)

    def test_agy_probe_respects_ttl_refresh_flag_and_marks_failed_refresh(self):
        cache = self.cache / "agy.json"
        cache.write_text(json.dumps({"email": "a@example.invalid", "quota": {}}))
        probed = []
        self.limits.resolve_agy_binary = lambda: "/bin/true"
        self.limits.probe_all_agy = lambda profiles: probed.append([p["name"] for p in profiles])

        fetch = lambda **kw: self.limits.fetch_agy_quotas(filter_target="agy", quiet=True, **kw)["agy"]
        self.assertNotIn("stale", fetch())
        self.assertEqual(probed, [])
        old = time.time() - 600
        os.utime(cache, (old, old))
        fetch(fast_mode=True)
        self.assertEqual(probed, [])
        res = fetch()  # stary cache -> probe, który tu nic nie zapisuje
        self.assertEqual(probed, [["agy"]])
        self.assertTrue(res["stale"])
        self.assertIn(
            "błąd odświeżania", self.limits.capture_report(None, None, None, {"agy": res}, filter_target="agy")
        )
        os.utime(cache)
        fetch(force_refresh=True)
        self.assertEqual(len(probed), 2)

    def test_cleanup_removes_only_old_orphaned_tmp_files(self):
        old = time.time() - 7_200
        names = ("agy.json.tmp.123", "codex_quota.json.tmp.12.34", "agy.json", "notes.tmp")
        for name in names:
            (self.cache / name).write_text("")
            os.utime(self.cache / name, (old, old))
        (self.cache / "agy2.json.tmp.5").write_text("")
        self.limits.cleanup_orphaned_tmp()
        self.assertEqual({p.name for p in self.cache.iterdir()}, {"agy.json", "notes.tmp", "agy2.json.tmp.5"})

    def test_gcp_credits_parse_cache_and_failure_fallback(self):
        header = ["Credit name", "Status", "Percent remaining", "Remaining value", "Original value", "Start date", "End date"]
        rows = [
            header,
            ["Monthly", "Available", "100%", "zł40.00", "zł40.00", "December 16, 2098", "December 16, 2099"],
            ["Monthly", "Available", "50%", "zł20.00", "zł40.00", "October 16, 2098", "October 16, 2099"],
            ["Monthly", "Used", "0%", "zł0.00", "zł36.36", "June 16, 2098", "June 16, 2099"],
            ["Welcome", "Expired", "", "zł1,086.19", "zł1,197.56", "April 9, 2024", "July 9, 2024"],
        ]
        self.assertIsNone(self.limits.parse_gcp_credits([]))
        self.assertIsNone(self.limits.parse_gcp_credits([header]))
        credits = self.limits.parse_gcp_credits(rows)
        self.assertEqual(credits[3]["remaining"], 1086.19)

        self.assertIsNone(self.limits.fetch_gcp_credits())  # bez konfiguracji: brak sekcji
        config = self.home / ".config/limits/gcp.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"billing_account": "AAAAAA-BBBBBB-CCCCCC"}))
        res = self.limits.fetch_gcp_credits()  # brak profilu Chrome
        self.assertIn("--login", res["error"])

        self.limits.scrape_gcp_credits = lambda account: credits
        res = self.limits.fetch_gcp_credits()
        report = self.limits.capture_report(None, None, None, {}, res, filter_target="vertex")
        plain = self.limits._ANSI_ESCAPE_RE.sub("", report)
        self.assertIn("] 60.00 zł pozostało (z 80.00 zł)", plain)
        self.assertIn("(z 80.00 zł) (doładowanie: 16.01.2099, za ", plain)
        self.assertRegex(plain, r"(?s)Resety ▸.*vertex.*kredyty")
        jan31 = {"credits": [{"name": "MONTHLY", "start": "2027-01-31"}]}
        self.assertEqual(str(self.limits.next_gcp_topup(jan31)), "2027-02-28")

        def fail(account):
            raise RuntimeError("strona Credits nie wczytała tabeli")

        self.limits.scrape_gcp_credits = fail
        self.assertNotIn("stale", self.limits.fetch_gcp_credits(max_age=600))
        self.assertTrue(self.limits.fetch_gcp_credits()["stale"])
