"""Regression checks in temporary HOME directories; no real installs or updates."""
import json
import io
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tempfile
import tarfile
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='dotfiles-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.home = self.root / 'home & spaces'
        self.home.mkdir()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        # Copy only source/config files, never the machine-local SSH config.
        for name in ['bin', 'zsh', 'git', 'ghostty', 'linearmouse', 'topgrade', 'vscode', 'cursor', 'claude', 'codex', 'antigravity', 'macos', 'launchd']:
            shutil.copytree(REPO / name, self.repo / name)
        (self.repo / 'ssh').mkdir()
        shutil.copy2(REPO / 'ssh/config.example', self.repo / 'ssh/config.example')
        for name in ['install.sh', 'Brewfile']:
            shutil.copy2(REPO / name, self.repo / name)
        self.mock = self.root / 'mock'
        self.mock.mkdir()
        self.log = self.root / 'commands.log'
        self.env = dict(os.environ, HOME=str(self.home), PATH=f'{self.mock}:/usr/bin:/bin:/usr/sbin:/sbin', MOCK_LOG=str(self.log), LIMITS_HOME=str(self.home))
        self.stub('pgrep', 'exit 1')
        self.stub('osascript', 'printf "osascript %s\\n" "$*" >> "$MOCK_LOG"')
        self.stub('brew', '''
printf '%s\\n' "$*" >> "$MOCK_LOG"
if [ "${1:-}" = shellenv ]; then exit 0; fi
if [ "${1:-}" = --caskroom ]; then printf '%s' "${MOCK_CASKROOM:-}"; exit 0; fi
if [ "${1:-}" = --cellar ]; then printf '%s' "${MOCK_CELLAR:-}"; exit 0; fi
if [ "${1:-}" = info ]; then printf '%s' "${BREW_INFO_JSON:-}"; exit 0; fi
if [ "${1:-}" = bundle ]; then exit "${BREW_FAIL:-0}"; fi
if [ "${1:-}" = list ]; then printf 'first\\nsecond\\n'; exit "${LIST_FAIL:-0}"; fi
if [ "${1:-}" = outdated ]; then
  if [ -n "${STILL_OUTDATED_SET+x}" ] && [ "${#}" -gt 4 ]; then
    printf '%s' "${STILL_OUTDATED_SET}"
    exit "${LIST_FAIL:-0}"
  fi
  printf 'first\\nsecond\\n%s' "${PINNED_OUTDATED:-}"
  exit "${LIST_FAIL:-0}"
fi
if [ "${1:-}" = upgrade ] && [ "${3:-}" = first ]; then exit "${CASK_FAIL:-0}"; fi
exit 0
''')
        self.stub('topgrade', 'printf "topgrade brkc=%s %s\\n" "${TOPGRADE_SKIP_BRKC_NOTIFY:-}" "$*" >> "$MOCK_LOG"; exit "${TOPGRADE_FAIL:-0}"')
        self.stub('pip3', 'exit 0')
        # The production PATH is deliberately fixed for launchd. In copies only,
        # substitute mocks so tests cannot invoke real updaters or package installs.
        for name in ['mac-update', 'mac-cleanup', 'install-cli']:
            p = self.repo / 'bin' / name
            s = p.read_text().splitlines()
            p.write_text('\n'.join(f'export PATH="{self.mock}:/usr/bin:/bin:/usr/sbin:/sbin"' if line.startswith('export PATH=') else line for line in s) + '\n')
        p = self.repo / 'install.sh'
        # Prevent the installer from resolving the host's absolute brew path.
        s = p.read_text().replace('/opt/homebrew/bin/brew', str(self.mock / 'brew')).replace('/usr/local/bin/brew', str(self.mock / 'missing-brew'))
        p.write_text(s)
        for plugin in ['zsh-autosuggestions', 'zsh-syntax-highlighting']:
            (self.home / '.oh-my-zsh/custom/plugins' / plugin).mkdir(parents=True)
        self.stub('launchctl', 'printf "%s\\n" "$*" >> "$MOCK_LOG"; [ "$1" = bootout ] && exit 0; exit "${LAUNCH_FAIL:-0}"')
        self.stub('swiftc', '''
printf "swiftc %s\\n" "$*" >> "$MOCK_LOG"
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out="$2"; shift 2; continue; fi
  shift
done
[ -n "$out" ] && printf '#!/bin/sh\\nexit 0\\n' > "$out"
exit "${SWIFTC_FAIL:-0}"
''')

    def stub(self, name, body):
        p = self.mock / name
        p.write_text('#!/bin/bash\n' + body + '\n')
        p.chmod(0o755)

    def run_script(self, name, *args, **variables):
        p = self.repo / ('install.sh' if name == 'install' else f'bin/{name}')
        return subprocess.run(['/bin/bash', str(p), *args], env=dict(self.env, **variables), capture_output=True, text=True, timeout=30)

    def test_update_failure_retries_without_success_stamp(self):
        r = self.run_script('mac-update', '--force', TOPGRADE_FAIL='42')
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertFalse((self.home / '.local/state/mac-update.last').exists())

    def test_cask_failure_does_not_stop_other_casks_or_stamp_success(self):
        r = self.run_script('mac-update', '--force', CASK_FAIL='1')
        self.assertEqual(r.returncode, 1)
        log = self.log.read_text()
        self.assertIn('upgrade --cask second', log)
        self.assertIn('osascript', log)
        self.assertFalse((self.home / '.local/state/mac-update.last').exists())

    def test_success_stamps_and_dry_run_does_not(self):
        r = self.run_script('mac-update', '--dry-run')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.home / '.local/state/mac-update.last').exists())
        r = self.run_script('mac-update', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.home / '.local/state/mac-update.last').exists())

    def test_pending_app_store_updates_are_reported_not_installed(self):
        self.stub('mas', 'printf "mas %s\\n" "$*" >> "$MOCK_LOG"; [ "$1" = outdated ] && echo "497799835 Xcode (26.1 -> 26.2)"; exit 0')
        self.stub('osascript', 'printf "osascript\\n" >> "$MOCK_LOG"')
        r = self.run_script('mac-update', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Xcode', r.stdout)
        log = self.log.read_text()
        self.assertIn('osascript', log)
        self.assertNotIn('mas upgrade', log)
        self.assertTrue((self.home / '.local/state/mac-update.last').exists())

    def test_failed_cask_listing_is_reported(self):
        r = self.run_script('mac-update', '--force', LIST_FAIL='1')
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.home / '.local/state/mac-update.last').exists())

    def test_pinned_casks_are_not_upgraded_without_a_terminal(self):
        r = self.run_script('mac-update', '--force', PINNED_OUTDATED='steam\ngoogle-drive\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('steam (pinned', r.stdout)
        self.assertIn('google-drive (pinned', r.stdout)
        self.assertNotIn('upgrade --cask steam', self.log.read_text())
        self.assertNotIn('upgrade --cask google-drive', self.log.read_text())

    def test_pkg_casks_detected_from_brew_info_are_held_for_sudo_and_notified(self):
        info_json = json.dumps({
            'casks': [{
                'token': 'temurin@17',
                'full_token': 'temurin@17',
                'artifacts': [{'uninstall': [{'pkgutil': 'net.temurin.17.jdk'}]}, {'pkg': ['OpenJDK17U.pkg']}],
            }]
        })
        self.stub('osascript', 'printf "osascript %s\\n" "$*" >> "$MOCK_LOG"')
        r = self.run_script('mac-update', '--force', PINNED_OUTDATED='temurin@17\n', BREW_INFO_JSON=info_json)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('temurin@17 (needs sudo', r.stdout)
        log = self.log.read_text()
        self.assertNotIn('upgrade --cask temurin@17', log)
        self.assertIn('osascript', log)
        self.assertTrue((self.home / '.local/state/mac-update.last').exists())

    def test_transient_prefetch_error_succeeds_when_cask_is_no_longer_outdated(self):
        r = self.run_script('mac-update', '--force', CASK_FAIL='1', STILL_OUTDATED_SET='')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('+ first', r.stdout)
        self.assertTrue((self.home / '.local/state/mac-update.last').exists())

    def test_caskroom_sdks_are_disabled_in_topgrade(self):
        caskroom = self.root / 'Caskroom'
        cellar = self.root / 'Cellar'
        (caskroom / 'flutter').mkdir(parents=True)
        (caskroom / 'gcloud-cli').mkdir(parents=True)
        (cellar / 'platformio').mkdir(parents=True)
        r = self.run_script('mac-update', '--force', MOCK_CASKROOM=str(caskroom), MOCK_CELLAR=str(cellar))
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.log.read_text()
        self.assertIn('brkc=true', log)
        self.assertNotIn('--no-self-update', log)
        self.assertIn('self_update', log)
        self.assertIn('flutter gcloud platformio_core', log)

    def test_log_output_is_dated_and_has_no_colour_codes(self):
        r = self.run_script('mac-update', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('=== ', r.stdout)
        self.assertIn('mac-update --force', r.stdout)
        self.assertNotIn('\033', r.stdout + r.stderr)

    def test_second_job_is_refused_while_lock_is_held(self):
        state = self.home / '.local/state'
        state.mkdir(parents=True)
        holder = subprocess.Popen(['sleep', '30'])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        (state / 'mac-maintenance.lock').symlink_to(str(holder.pid))
        r = self.run_script('mac-cleanup', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Another maintenance job is running', r.stdout)
        self.assertNotIn('cleanup', self.log.read_text() if self.log.exists() else '')
        self.assertFalse((state / 'mac-cleanup.last').exists())

    def test_stale_lock_is_taken_over_and_released(self):
        state = self.home / '.local/state'
        state.mkdir(parents=True)
        dead = subprocess.Popen(['true'])
        dead.wait()
        lock = state / 'mac-maintenance.lock'
        lock.symlink_to(str(dead.pid))
        r = self.run_script('mac-update', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((state / 'mac-update.last').exists())
        self.assertFalse(lock.is_symlink())

    def test_missing_library_refuses_to_run(self):
        shutil.rmtree(self.repo / 'bin/lib')
        r = self.run_script('mac-cleanup', '--force')
        self.assertEqual(r.returncode, 1)
        self.assertIn('refusing to run', r.stderr)
        self.assertFalse(self.log.exists() and 'cleanup' in self.log.read_text())

    def test_gradle_prunes_superseded_stale_versions_and_keeps_newest_pinned_and_modules(self):
        gradle = self.home / '.gradle'
        stale_cache = gradle / 'caches/8.10'
        stale_dist = gradle / 'wrapper/dists/gradle-8.10-all'
        pinned_cache = gradle / 'caches/8.12'
        newest_cache = gradle / 'caches/9.3.1'
        modules_jar = gradle / 'caches/modules-2/files-2.1/g.old/mod/1.0/sha/a.jar'
        for d in (stale_cache, stale_dist, pinned_cache, newest_cache, modules_jar.parent):
            d.mkdir(parents=True)
        for d in (stale_cache, pinned_cache, newest_cache):
            gc = d / 'gc.properties'
            gc.write_text('')
            os.utime(gc, (1, 1))
        os.utime(stale_dist, (1, 1))
        modules_jar.write_text('x')
        os.utime(modules_jar, (1, 1))
        wrapper_props = self.home / 'Projects/app/android/gradle/wrapper/gradle-wrapper.properties'
        wrapper_props.parent.mkdir(parents=True)
        wrapper_props.write_text('distributionUrl=https\\://services.gradle.org/distributions/gradle-8.12-all.zip\n')
        r = self.run_script('mac-cleanup', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(stale_cache.exists())
        self.assertFalse(stale_dist.exists())
        self.assertTrue(pinned_cache.exists())
        self.assertTrue(newest_cache.exists())
        self.assertTrue(modules_jar.exists())

    def test_idle_gradle_daemon_allows_maintenance_busy_daemon_blocks(self):
        self.stub('pgrep', '[ "$2" = GradleDaemon ]')
        gradle = self.home / '.gradle/wrapper/dists/test/gradle/bin/gradle'
        gradle.parent.mkdir(parents=True)
        gradle.write_text('#!/bin/bash\nprintf "  PID STATUS INFO\\n  123 %s test\\n" "$DAEMON_STATUS"\n')
        gradle.chmod(0o755)
        r = self.run_script('mac-update', '--force', DAEMON_STATUS='BUSY')
        self.assertEqual(r.returncode, 0)
        self.assertFalse((self.home / '.local/state/mac-update.last').exists())
        r = self.run_script('mac-update', '--force', DAEMON_STATUS='IDLE')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.home / '.local/state/mac-update.last').exists())

    def test_cleanup_handles_newline_path_and_preserves_recent_configs(self):
        project = self.home / 'Projects/mono/packages/sub'
        project.mkdir(parents=True)
        (project / 'pubspec.yaml').write_text('name: test\n')
        build = project / '.dart_tool/flutter_build'
        build.mkdir(parents=True)
        old = build / 'old\nconfiguration'
        old.mkdir()
        os.utime(old, (1, 1))
        rebuilt_in_place = build / 'rebuilt_old_dir'
        (rebuilt_in_place / 'nested').mkdir(parents=True)
        (rebuilt_in_place / 'nested/app.dill').write_text('fresh')
        os.utime(rebuilt_in_place / 'nested', (1, 1))
        os.utime(rebuilt_in_place, (1, 1))  # old dir mtimes, fresh deeply nested child file
        for i in range(7):
            d = build / str(i)
            d.mkdir()
            os.utime(d, (100 + i, 100 + i))
        r = self.run_script('mac-cleanup', '--dry-run')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(old.exists())
        r = self.run_script('mac-cleanup', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(rebuilt_in_place.exists())
        self.assertEqual(len(list(build.iterdir())), 8)

    def test_cleanup_keeps_recent_agent_versions_prunes_stale_and_grok_and_agy_old(self):
        now = time.time()
        versions = self.home / '.local/share/claude/versions'
        versions.mkdir(parents=True)
        # 1.0.0 is old (>48h), 1.0.1 is recent (<48h), 1.0.2 is current linked
        for name, ts in [('1.0.0', 100), ('1.0.1', now - 3600), ('1.0.2', now)]:
            p = versions / name
            p.write_text(name)
            os.utime(p, (ts, ts))
        # Orphaned legacy cursor-agent versions after migrating to ~/.grok
        legacy_cursor = self.home / '.local/share/cursor-agent/versions/2026.11.30'
        legacy_cursor.mkdir(parents=True)
        os.utime(legacy_cursor, (100, 100))
        # ~/.grok downloads + runtime hash directories
        grok_dl = self.home / '.grok/downloads'
        grok_rt = self.home / '.grok/runtime'
        grok_bin = self.home / '.grok/bin'
        for d in (grok_dl, grok_rt, grok_bin):
            d.mkdir(parents=True)
        old_hash = '1' * 64
        cur_hash = '2' * 64
        old_host = grok_dl / 'agent-host-2.0.9-macos-aarch64'
        cur_host = grok_dl / 'agent-host-2.0.15-macos-aarch64'
        old_host.write_text(f'bin-{old_hash}')
        cur_host.write_text(f'bin-{cur_hash}')
        os.utime(old_host, (100, 100))
        os.utime(cur_host, (now, now))
        (grok_bin / 'agent-host').symlink_to(pathlib.Path('../downloads') / cur_host.name)
        for h, ts in [(old_hash, 100), (cur_hash, now)]:
            rt = grok_rt / h
            rt.mkdir()
            os.utime(rt, (ts, ts))
            (grok_rt / f'.lock-{h}').write_text('')
            (grok_rt / f'.host-{h}@macos@host').write_text('')

        bin_dir = self.home / '.local/bin'
        bin_dir.mkdir(parents=True)
        (bin_dir / 'claude').symlink_to(versions / '1.0.2')
        (bin_dir / 'agent').symlink_to(grok_bin / 'agent-host')
        (bin_dir / 'cursor-agent').symlink_to(grok_bin / 'agent-host')
        (bin_dir / 'agy').write_text('current')
        (bin_dir / 'agy.1795946894.old').write_text('old')

        r = self.run_script('mac-cleanup', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((versions / '1.0.0').exists())
        self.assertTrue((versions / '1.0.1').exists())
        self.assertTrue((versions / '1.0.2').exists())
        self.assertFalse(legacy_cursor.exists())
        self.assertFalse(old_host.exists())
        self.assertTrue(cur_host.exists())
        self.assertFalse((grok_rt / old_hash).exists())
        self.assertFalse((grok_rt / f'.lock-{old_hash}').exists())
        self.assertFalse((grok_rt / f'.host-{old_hash}@macos@host').exists())
        self.assertTrue((grok_rt / cur_hash).exists())
        self.assertTrue((grok_rt / f'.lock-{cur_hash}').exists())
        self.assertTrue((bin_dir / 'agy').exists())
        self.assertFalse((bin_dir / 'agy.1795946894.old').exists())

    def test_cleanup_prunes_stale_npx_environments_and_keeps_fresh_and_cacache(self):
        stale_npx = self.home / '.npm/_npx/stale_env'
        fresh_npx = self.home / '.npm/_npx/fresh_env'
        cacache = self.home / '.npm/_cacache/content-v2/sha512/blob'
        for d in (stale_npx, fresh_npx, cacache.parent):
            d.mkdir(parents=True)
        (stale_npx / 'package.json').write_text('{}')
        os.utime(stale_npx / 'package.json', (1, 1))
        os.utime(stale_npx, (1, 1))
        (fresh_npx / 'package.json').write_text('{}')
        cacache.write_text('cached')
        os.utime(cacache, (1, 1))
        r = self.run_script('mac-cleanup', '--force')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(stale_npx.exists())
        self.assertTrue(fresh_npx.exists())
        self.assertTrue(cacache.exists())

    def test_agy_profile_home_unwraps_safely_without_touching_profile_auth(self):
        auth_files = {}
        for rel in ['.gemini/oauth_creds.json', '.agy-profile2/.gemini/oauth_creds.json', '.agy-profile3/.gemini/oauth_creds.json']:
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f'{{"profile":"{rel}"}}\n')
            auth_files[p] = p.read_text()
        profile_home = str(self.home / '.agy-profile3')
        # Verify bash 3.2 PATH unwrapping preserves real ~/.local/bin without quotes corruption.
        probe = subprocess.run(
            ['/bin/bash', '-c', 'export PATH="/usr/bin:$HOME/.local/bin"; JOB=update; source "$1"; printf "%s" "$PATH"', '_', str(self.repo / 'bin/lib/maintenance.sh')],
            env=dict(self.env, HOME=profile_home),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout, f'/usr/bin:{self.home}/.local/bin')
        for script in ('mac-update', 'mac-cleanup'):
            r = self.run_script(script, '--force', HOME=profile_home)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.home / '.local/state/mac-update.last').exists())
        self.assertTrue((self.home / '.local/state/mac-cleanup.last').exists())
        self.assertFalse((self.home / '.agy-profile3/.local/state').exists())
        for p, expected in auth_files.items():
            self.assertEqual(p.read_text(), expected)

    def test_help_flag_prints_usage_without_side_effects(self):
        for script in ('mac-update', 'mac-cleanup'):
            r = self.run_script(script, '--help')
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(f'{script} --force', r.stdout)
        self.assertFalse((self.home / '.local/state/mac-update.last').exists())
        self.assertFalse((self.home / '.local/state/mac-cleanup.last').exists())

    def test_install_preserves_identity_adds_include_and_is_idempotent(self):
        gitconfig = self.home / '.gitconfig'
        gitconfig.write_text('[user]\n name = Existing User\n email = test@example.invalid\n')
        r = self.run_script('install', '--yes', '--no-brew', '--no-cli', '--no-settings')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('Existing User', gitconfig.read_text())
        shared = str(self.repo / 'git/.gitconfig')
        self.assertEqual(gitconfig.read_text().count(shared), 1)
        expected_bins = {
            'local.dotfiles.cleanup.plist': 'mac-cleanup',
            'local.dotfiles.update.plist': 'mac-update',
            'local.dotfiles.screen-ocr.plist': 'screen-ocr',
        }
        for template in (self.repo / 'launchd').glob('*.plist'):
            data = plistlib.loads((self.home / 'Library/LaunchAgents' / template.name).read_bytes())
            self.assertEqual(data['ProgramArguments'][0], str(self.home / '.local/bin' / expected_bins[template.name]))
        self.assertTrue((self.home / '.local/bin/screen-ocr').exists())
        swiftc_runs_first = self.log.read_text().count('swiftc ')
        self.assertEqual(swiftc_runs_first, 1)
        before = list(self.home.rglob('*.backup-*'))
        r = self.run_script('install', '--yes', '--no-brew', '--no-cli', '--no-settings')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(gitconfig.read_text().count(shared), 1)
        self.assertEqual(list(self.home.rglob('*.backup-*')), before)
        self.assertEqual(self.log.read_text().count('swiftc '), 1)
        self.assertEqual(self.git_excludesfile(gitconfig), [str(self.home / '.config/git/ignore')])

    def git_excludesfile(self, gitconfig):
        r = subprocess.run(['git', 'config', '--file', str(gitconfig), '--get-all', 'core.excludesfile'], capture_output=True, text=True)
        return r.stdout.splitlines()

    def test_install_adds_absolute_excludesfile_to_existing_gitconfig_with_one_backup(self):
        # An existing ~/.gitconfig that already includes the shared file (the
        # upgrade path) gains an absolute core.excludesfile, so agy profiles
        # reading it via GIT_CONFIG_GLOBAL with another HOME keep the ignores.
        gitconfig = self.home / '.gitconfig'
        shared = str(self.repo / 'git/.gitconfig')
        gitconfig.write_text(f'[include]\n\tpath = {shared}\n[user]\n name = Existing User\n email = test@example.invalid\n')
        for _ in range(2):
            r = self.run_script('install', '--yes', '--no-brew', '--no-cli', '--no-settings')
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git_excludesfile(gitconfig), [str(self.home / '.config/git/ignore')])
        self.assertEqual(gitconfig.read_text().count(shared), 1)
        self.assertEqual(len(list(self.home.rglob('.gitconfig.backup-*'))), 1)
        self.assertNotIn('excludesfile', (self.repo / 'git/.gitconfig').read_text())

    def test_install_reports_brew_and_launchagent_failures(self):
        r = self.run_script('install', '--yes', '--no-cli', '--no-settings', BREW_FAIL='1', LAUNCH_FAIL='1')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('FAILED: Homebrew packages', r.stderr)
        self.assertIn('FAILED: LaunchAgent:', r.stderr)
        self.assertNotIn('Setup complete.', r.stdout)

    def test_existing_agent_config_is_preserved(self):
        p = self.home / '.claude/settings.json'
        p.parent.mkdir()
        p.write_text('{"theme":"existing"}\n')
        r = self.run_script('install', '--yes', '--no-brew', '--no-cli', '--no-settings', '--no-agents')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(p.read_text()), {'theme': 'existing'})

    def test_extra_agy_profiles_only_configured_when_present(self):
        (self.home / '.agy-profile2').mkdir()
        r = self.run_script('install', '--yes', '--no-brew', '--no-cli', '--no-settings', '--no-agents')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.home / '.gemini/antigravity-cli/statusline.py').is_symlink())
        self.assertTrue((self.home / '.agy-profile2/.gemini/antigravity-cli/statusline.py').is_symlink())
        self.assertFalse((self.home / '.agy-profile3').exists())

    def test_limits_and_statusline_share_portable_profile_cache(self):
        # No network or auth calls: feed a synthetic status line and inspect its cache.
        payload = json.dumps({'email': 'synthetic@example.invalid', 'quota': {}, 'model': {}})
        profile = self.home / '.agy-profile2'
        profile.mkdir()
        r = subprocess.run(['python3', str(self.repo / 'antigravity/statusline.py')], input=payload, env=dict(self.env, HOME=str(profile)), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        cached = self.home / '.cache/agent_limits/agy2.json'
        self.assertTrue(cached.exists())
        self.assertEqual(json.loads(cached.read_text())['email'], 'synthetic@example.invalid')

    def run_limits_fetchers(self):
        """Run both token-based fetchers in-process-isolated, with every HTTP call answering 401."""
        script = r"""
import importlib.machinery, importlib.util, json, sys, urllib.error, urllib.request
loader = importlib.machinery.SourceFileLoader('limits', sys.argv[1])
spec = importlib.util.spec_from_loader('limits', loader)
limits = importlib.util.module_from_spec(spec)
loader.exec_module(limits)
urls = []
def unauthorized(request, timeout=None):
    urls.append(request.full_url)
    raise urllib.error.HTTPError(request.full_url, 401, 'Unauthorized', None, None)
urllib.request.urlopen = unauthorized
print(json.dumps({'claude': limits.fetch_claude_quota(), 'codex': limits.fetch_codex_quota(), 'urls': urls}))
"""
        r = subprocess.run([sys.executable, '-c', script, str(self.repo / 'bin/limits')], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_limits_never_refreshes_or_rewrites_expired_tokens(self):
        credentials = json.dumps({'claudeAiOauth': {'accessToken': 'synthetic-access', 'refreshToken': 'synthetic-refresh', 'expiresAt': 1}})
        self.stub('security', 'printf "%s\\n" "security $*" >> "$MOCK_LOG"\ncat >> "$MOCK_LOG"\n' + f"printf '%s\\n' '{credentials}'")
        auth = self.home / '.codex/auth.json'
        auth.parent.mkdir()
        original = json.dumps({'tokens': {'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh'}})
        auth.write_text(original)
        result = self.run_limits_fetchers()
        # Only the two usage endpoints are contacted: no token endpoint, no retry.
        self.assertEqual(len(result['urls']), 2, result['urls'])
        for url in result['urls']:
            self.assertNotIn('oauth/token', url)
        log = self.log.read_text()
        self.assertIn('find-generic-password', log)
        self.assertNotIn('add-generic-password', log)
        self.assertEqual(auth.read_text(), original)
        for agent, command in (('claude', "'claude'"), ('codex', "'codex'")):
            self.assertEqual(result[agent]['status'], 'error', result[agent])
            self.assertIn('token wygasł', result[agent]['error'])
            self.assertIn(command, result[agent]['error'])

    def test_limits_source_has_no_token_refresh_code(self):
        text = (self.repo / 'bin/limits').read_text()
        for needle in ('grant_type', 'oauth/token', 'add-generic-password', 'def refresh_'):
            self.assertNotIn(needle, text)

    def test_backup_includes_claude_project_memory(self):
        memory = self.home / '.claude/projects/-synthetic project/memory'
        memory.mkdir(parents=True)
        (memory / 'MEMORY.md').write_text('- synthetic\n')
        # A project without a memory directory contributes nothing.
        (self.home / '.claude/projects/-other').mkdir()
        r = self.run_script('mac-backup', '--dry-run')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('Selected: .claude/projects/-synthetic project/memory\n', r.stdout)
        self.assertNotIn('-other', r.stdout)
        # The test repo lives outside HOME, so its private files cannot be archived.
        self.assertIn('outside HOME', r.stderr)

    def test_backup_finds_repo_private_files_wherever_it_is_checked_out(self):
        checkout = self.home / 'code/my dotfiles'
        shutil.copytree(self.repo, checkout)
        (checkout / 'ssh/config').write_text('Host synthetic\n')
        (checkout / 'exports/private').mkdir(parents=True)
        (self.home / '.local/bin').mkdir(parents=True)
        link = self.home / '.local/bin/mac-backup'
        link.symlink_to(checkout / 'bin/mac-backup')
        r = subprocess.run(['/bin/bash', str(link), '--dry-run'], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('Selected: code/my dotfiles/ssh/config\n', r.stdout)
        self.assertIn('Selected: code/my dotfiles/exports/private\n', r.stdout)

    def test_oversized_log_keeps_only_its_newest_whole_lines(self):
        log = self.home / 'Library/Logs/dotfiles/update.log'
        log.parent.mkdir(parents=True)
        lines = [f'line {i} ' + 'x' * 80 for i in range(30000)]
        log.write_text('\n'.join(lines) + '\n')
        inode = log.stat().st_ino
        r = self.run_script('mac-update', '--force')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        kept = log.read_text().splitlines()
        self.assertLessEqual(log.stat().st_size, 256 * 1024)
        self.assertEqual(kept[-1], lines[-1])
        self.assertIn(kept[0], lines)  # no line cut in half
        # Rewritten in place: launchd keeps appending to the same open file.
        self.assertEqual(log.stat().st_ino, inode)
        self.assertEqual(list((self.home / '.local/state').glob('*.log.*')), [])

    def test_small_log_is_left_alone(self):
        log = self.home / 'Library/Logs/dotfiles/update.log'
        log.parent.mkdir(parents=True)
        log.write_text('earlier run\n')
        r = self.run_script('mac-update', '--force')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(log.read_text(), 'earlier run\n')

    def test_failed_oh_my_zsh_install_is_reported_and_links_still_made(self):
        shutil.rmtree(self.home / '.oh-my-zsh')
        self.stub('curl', 'exit 22')
        r = self.run_script('install', '--yes', '--no-brew', '--no-cli', '--no-settings', '--no-agents')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('FAILED: Oh My Zsh and plugins', r.stderr)
        self.assertEqual(os.readlink(self.home / '.zshrc'), str(self.repo / 'zsh/.zshrc'))

    def test_failed_homebrew_install_is_reported_and_bundle_skipped(self):
        (self.mock / 'brew').unlink()
        self.stub('curl', 'exit 22')
        r = self.run_script('install', '--yes', '--no-cli', '--no-settings', '--no-agents')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('FAILED: Homebrew\n', r.stderr)
        self.assertNotIn('Homebrew packages', r.stdout + r.stderr)
        self.assertEqual(os.readlink(self.home / '.zshrc'), str(self.repo / 'zsh/.zshrc'))

    def test_install_does_not_report_links_ok_when_a_source_is_missing(self):
        (self.repo / 'ghostty/config').unlink()
        r = self.run_script('install', '--yes', '--no-brew', '--no-cli', '--no-settings', '--no-agents')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('FAILED: Missing source:', r.stderr)
        self.assertNotIn('OK: Configuration links', r.stdout)
        self.assertIn('OK: Agent settings and status lines', r.stdout)

    def test_backup_encrypts_and_preserves_symlinked_ssh_config(self):
        age = shutil.which('age')
        keygen = shutil.which('age-keygen')
        if not age or not keygen:
            self.skipTest('age and age-keygen are required for the encryption round trip')
        key = self.root / 'test-identity'
        subprocess.run([keygen, '-o', str(key)], capture_output=True, check=True)
        recipient = subprocess.check_output([keygen, '-y', str(key)], text=True).strip()
        self.stub('age', 'exec "$REAL_AGE" -r "$TEST_RECIPIENT" -o "$3"')
        self.env.update(REAL_AGE=age, TEST_RECIPIENT=recipient)
        (self.home / '.ssh').mkdir()
        source = self.root / 'ssh-config'
        source.write_text('Host synthetic\n HostName example.invalid\n')
        (self.home / '.ssh/config').symlink_to(source)
        archive = self.root / 'private.tar.gz.age'
        r = self.run_script('mac-backup', str(archive))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        plaintext = subprocess.check_output([age, '--decrypt', '-i', str(key), str(archive)])
        with tarfile.open(fileobj=io.BytesIO(plaintext), mode='r:gz') as data:
            self.assertTrue(data.getmember('.ssh/config').isfile())
            self.assertEqual(data.extractfile('.ssh/config').read(), source.read_bytes())
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        r = self.run_script('mac-backup', str(archive))
        self.assertEqual(r.returncode, 1)

    def test_failed_backup_leaves_no_incomplete_archive(self):
        (self.home / '.ssh').mkdir()
        (self.home / '.ssh/config').write_text('Host synthetic\n')
        self.stub('age', 'exit 1')
        archive = self.root / 'failed.tar.gz.age'
        r = self.run_script('mac-backup', str(archive))
        self.assertEqual(r.returncode, 1)
        self.assertFalse(archive.exists())
        self.assertEqual(list(self.root.glob('.dotfiles-backup.*')), [])

    def test_backup_rejects_missing_explicit_paths(self):
        archive = self.root / 'private.tar.gz.age'
        r = self.run_script('mac-backup', str(archive), 'missing-signing-key.jks')
        self.assertEqual(r.returncode, 1)
        self.assertIn('Requested backup path is missing', r.stderr)
        self.assertFalse(archive.exists())

    def test_settings_validate_before_write_and_apply_idempotently(self):
        state = self.root / 'preferences.json'
        state.write_text('{}')
        self.env['MOCK_PREFS'] = str(state)
        defaults = self.mock / 'defaults'
        defaults.write_text('''#!/usr/bin/env python3
import json, os, pathlib, plistlib, sys
p = pathlib.Path(os.environ['MOCK_PREFS'])
data = json.loads(p.read_text())
action, domain = sys.argv[1:3]
if action == 'export':
    sys.stdout.buffer.write(plistlib.dumps(data.get(domain, {})))
elif action == 'write':
    key = sys.argv[3]
    if sys.argv[4] == '-bool': value = sys.argv[5] == 'true'
    elif sys.argv[4] == '-int': value = int(sys.argv[5])
    elif sys.argv[4] == '-string': value = sys.argv[5]
    else: value = plistlib.loads(sys.argv[4].encode())
    data.setdefault(domain, {})[key] = value
    p.write_text(json.dumps(data))
    with open(os.environ['MOCK_LOG'], 'a') as log: log.write('defaults write\\n')
''')
        defaults.chmod(0o755)
        snapshot = self.root / 'snapshot.json'
        snapshot.write_text(json.dumps({'com.apple.dock': {'autohide': True}, 'unsupported': {'token': 'synthetic'}}))
        command = [sys.executable, str(self.repo / 'bin/mac-settings'), 'apply', '--file', str(snapshot)]
        r = subprocess.run(command, env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(json.loads(state.read_text()), {})
        snapshot.write_text(json.dumps({'com.apple.dock': {'autohide': True}, 'com.knollsoft.Rectangle': {'toggleTodo': {'keyCode': 11, 'modifierFlags': 786432}}}))
        r = subprocess.run(command + ['--dry-run'], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(state.read_text()), {})
        r = subprocess.run(command, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(state.read_text()), json.loads(snapshot.read_text()))
        before = self.log.read_text()
        r = subprocess.run(command, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.log.read_text(), before)
        self.assertTrue(list((self.home / '.local/state/dotfiles/preferences').glob('*/*.json')))

    def test_extract_handles_spaces_and_missing_arguments(self):
        text = (self.repo / 'zsh/.zshrc').read_text()
        start = text.index('extract () {')
        end = text.index('\n#java', start)
        command = ['zsh', '-f', '-c', text[start:end] + '\nextract "$@"', 'extract']
        r = subprocess.run(command, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        archive = self.root / 'archive with spaces.tar.gz'
        with tarfile.open(archive, 'w:gz') as data:
            member = tarfile.TarInfo('sample.txt')
            member.size = 2
            data.addfile(member, io.BytesIO(b'ok'))
        r = subprocess.run(command + [str(archive)], env=self.env, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.root / 'sample.txt').read_text(), 'ok')


if __name__ == '__main__':
    unittest.main()
