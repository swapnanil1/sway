"""Installer/session regression checks; never install packages or touch the host session."""
import os
import fcntl
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


class SwayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sway-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.log = self.root / "commands"
        self.env = os.environ.copy()
        # Never pass real login credentials/handoff sockets to mocked sessions.
        self.env.pop("PAM_KWALLET5_LOGIN", None)
        for key in list(self.env):
            if key.startswith("XDG_") or key in ("SWAYSOCK", "DISPLAY", "WAYLAND_DISPLAY"):
                self.env.pop(key)
        self.env.update(HOME=str(self.home), PATH=f"{self.bin}:{os.environ['PATH']}",
                        TEST_LOG=str(self.log), XDG_RUNTIME_DIR=str(self.runtime))
        self.stub("pacman", '[[ "$*" == "-Q plasma-workspace" ]]')
        self.stub("pgrep", 'exit 1')
        self.stub("notify-send", 'printf "notification %s\\n" "$*" >> "$TEST_LOG"')
        # Explicit allowlist: even a regression cannot run a privileged host operation.
        self.stub("sudo", '''printf 'sudo %s\n' "$*" >> "$TEST_LOG"
case "$1" in
  pacman|ufw) exit 0 ;;
  install) [[ "$4" == /usr/local/bin/sway-desktop || "$4" == /usr/share/wayland-sessions/sway-desktop.desktop ]] ;;
  cp) [[ "$3" == /usr/local/bin/sway-desktop || "$3" == /usr/share/wayland-sessions/sway-desktop.desktop ]] ;;
  *) exit 99 ;;
esac''')
        for cmd in ("systemctl", "dbus-update-activation-environment"):
            self.stub(cmd, f'printf \'{cmd} %s\\n\' "$*" >> "$TEST_LOG"')

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    def run_script(self, script, *args, expected=0):
        result = subprocess.run([str(REPO / script), *args], env=self.env,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def seed(self, relative, content):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def test_dry_run_makes_no_changes(self):
        result = self.run_script("install.sh", "--dry-run", "--extras")
        self.assertIn("ddcutil", result.stdout)
        self.assertFalse(list(self.home.iterdir()))
        self.assertFalse(self.log.exists())

    def test_ufw_profile_is_previewed_then_applied(self):
        self.stub("ufw", "exit 99")
        profile = (REPO / ".ufw.rules").read_text()
        self.seed(".config/sway-ufw.rules", profile)
        rules = [line for line in profile.splitlines()
                 if line and not line.startswith("#")]
        result = self.run_script("install.sh", "--dry-run")
        self.assertFalse(self.log.exists())
        for rule in rules:
            self.assertIn(f"[dry-run] sudo ufw {rule}", result.stdout)

        self.run_script("install.sh")
        ufw_calls = [line for line in self.log.read_text().splitlines()
                     if line.startswith("sudo ufw ")]
        self.assertEqual(ufw_calls, [f"sudo ufw --dry-run {rule}" for rule in rules]
                         + [f"sudo ufw {rule}" for rule in rules])

    def test_ufw_profile_rejects_command_options(self):
        self.stub("ufw", "exit 99")
        self.seed(".config/sway-ufw.rules", "allow 53 --datadir=/tmp\n")
        result = self.run_script("install.sh", expected=1)
        self.assertIn("Unsupported UFW rule", result.stderr)
        self.assertFalse(self.log.exists())

    def test_requires_existing_plasma(self):
        self.stub("pacman", "exit 1")
        self.run_script("install.sh", expected=1)
        self.assertFalse(self.log.exists())
        self.assertFalse(list(self.home.iterdir()))

    def test_install_and_reinstall_preserve_shared_settings_and_overrides(self):
        shared = [self.seed(p, f"keep {p}\n") for p in (
            ".config/kdeglobals", ".config/gtk-3.0/settings.ini", ".bashrc",
            ".config/gtk-4.0/settings.ini", ".config/kcminputrc",
            ".config/sway-outputs.conf",
            ".config/chromium-flags.conf", ".config/mimeapps.list",
            ".config/xdg-desktop-portal/portals.conf", ".config/sway-local.conf")]
        old_config = self.seed(".config/sway/config", "old sway config\n")
        snapshots = {p: p.read_bytes() for p in shared}
        self.run_script("install.sh", "--yes")
        self.assertTrue(old_config.parent.is_symlink())
        installed = self.home / ".local/share/sway"
        self.assertTrue((installed / "sway/config.d/00_colors.conf").is_file())
        self.assertFalse((self.home / ".config/systemd/user/graphical-session.target.wants").exists())
        self.assertIn("default=gtk", (self.home / ".config/xdg-desktop-portal/sway-portals.conf").read_text())
        (installed / "personal-marker").write_text("preserve previous copy")
        self.run_script("install.sh")
        for path, data in snapshots.items():
            self.assertEqual(path.read_bytes(), data)
        backups = self.home / ".local/state/sway/backups"
        self.assertEqual(len(list(backups.glob("*/config/sway/config"))), 1)
        self.assertEqual(len(list(backups.glob("*/installed-files/personal-marker"))), 1)
        commands = self.log.read_text()
        self.assertNotIn("--user start", commands)
        self.assertNotIn("--user stop", commands)
        self.assertNotIn("enable", commands)
        self.assertNotIn("gnome-keyring", commands)
        self.assertNotIn("chsh", commands)

    @unittest.skipUnless(shutil.which("kreadconfig6"), "KDE config reader unavailable")
    def test_cursor_is_shared_with_kde_without_rewriting_preferences(self):
        settings = self.seed(".config/kcminputrc",
                             "[Mouse]\ncursorTheme=Example Cursor\ncursorSize=32\n")
        before = settings.read_bytes()
        self.seed(".config/sway/env", (REPO / "sway/env").read_text())
        self.stub("pgrep", "exit 1")
        self.stub("sway", '''cat "$XDG_RUNTIME_DIR/sway-cursor.conf" >> "$TEST_LOG"
printf 'cursor=%s size=%s\n' "$XCURSOR_THEME" "$XCURSOR_SIZE" >> "$TEST_LOG"''')
        self.run_script("sway/session/sway-desktop")
        self.assertIn('seat * xcursor_theme "Example Cursor" 32', self.log.read_text())
        self.assertIn('cursor=Example Cursor size=32', self.log.read_text())
        self.assertEqual(settings.read_bytes(), before)
        self.assertFalse((self.runtime / "sway-cursor.conf").exists())

    def test_bad_cursor_values_cannot_inject_sway_commands(self):
        self.stub("kreadconfig6", "printf '%s' 'invalid; exec something'")
        self.stub("pgrep", "exit 1")
        self.stub("sway", 'cat "$XDG_RUNTIME_DIR/sway-cursor.conf" >> "$TEST_LOG"')
        self.seed(".config/sway/env", (REPO / "sway/env").read_text())
        self.run_script("sway/session/sway-desktop")
        self.assertIn('seat * xcursor_theme "breeze_cursors" 24', self.log.read_text())

    def test_exact_v2_portal_seed_is_backed_up(self):
        old = (REPO / "seeds/xdg-desktop-portal/portals.conf").read_text()
        path = self.seed(".config/xdg-desktop-portal/portals.conf", old)
        self.run_script("install.sh")
        self.assertFalse(path.exists())
        backups = list((self.home / ".local/state/sway/backups").glob("*/portals/legacy-generic.conf"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), old)

    def test_wrapper_rejects_existing_plasma_without_stopping_it(self):
        self.stub("pgrep", "exit 0")
        self.run_script("sway/session/sway-desktop", expected=1)
        self.assertFalse(self.log.exists())

    def test_wrapper_cleans_up_after_compositor_failure(self):
        self.stub("pgrep", "exit 1")
        self.stub("sway", "exit 7")
        self.seed(".config/sway/env", (REPO / "sway/env").read_text())
        self.run_script("sway/session/sway-desktop", expected=7)
        commands = self.log.read_text()
        self.assertIn("stop sway-session.target", commands)
        self.assertIn("unset-environment WAYLAND_DISPLAY DISPLAY SWAYSOCK", commands)
        self.assertIn("plasma-xdg-desktop-portal-kde.service", commands)
        self.assertFalse((self.runtime / "sway-cursor.conf").exists())
        self.assertNotIn("stop graphical-session.target", commands)

    def test_units_are_scoped_and_not_enabled_globally(self):
        folder = REPO / "systemd/user"
        for unit in folder.iterdir():
            self.assertTrue(unit.name.startswith("sway-"))
            text = unit.read_text()
            self.assertNotIn("[Install]", text)
            self.assertNotIn("graphical-session.target", text)
            if unit.suffix != ".target":
                self.assertIn("PartOf=sway-session.target", text)
        target = (folder / "sway-session.target").read_text()
        for line in target.splitlines():
            if line.startswith("Wants="):
                for dependency in line.split("=", 1)[1].split():
                    self.assertTrue((folder / dependency).is_file(), dependency)

    def test_failed_copy_leaves_working_installation_intact(self):
        self.run_script("install.sh")
        config = self.home / ".config/sway/config"
        before = config.read_bytes()
        self.stub("cp", "exit 28")
        self.run_script("install.sh", expected=28)
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse(list((self.home / ".local/share").glob(".sway-stage.*")))

    def test_failed_late_deployment_restores_user_files(self):
        old = self.seed(".config/sway/config", "original config\n")
        self.stub("systemctl", "exit 42")
        self.run_script("install.sh", expected=42)
        self.assertEqual(old.read_text(), "original config\n")
        self.assertFalse(old.parent.is_symlink())
        self.assertFalse((self.home / ".local/share/sway").exists())

    def test_failed_render_keeps_working_configuration(self):
        self.run_script("install.sh")
        config = self.home / ".config/sway/config.d/00_colors.conf"
        before = config.read_bytes()
        self.stub("envsubst", "printf partial; exit 23")
        self.run_script("install.sh", expected=23)
        self.assertEqual(config.read_bytes(), before)
        self.run_script(str(self.home / ".config/sway/scripts/theme"),
                        "--no-reload", "onedark", expected=23)
        self.assertEqual(config.read_bytes(), before)

    def test_second_session_and_installer_cannot_take_live_session_lock(self):
        with (self.runtime / "sway-session.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.run_script("sway/session/sway-desktop", expected=1)
            self.run_script("install.sh", expected=1)
        self.assertFalse(self.log.exists())

    def test_existing_sway_detected_without_inherited_socket(self):
        self.stub("pgrep", '[[ "$*" == *sway* ]]')
        self.run_script("sway/session/sway-desktop", expected=1)
        self.assertFalse(self.log.exists())

    def test_startup_reports_environment_import_failure(self):
        self.env.update(XDG_CURRENT_DESKTOP="sway", SWAYSOCK="/test/socket")
        self.stub("dbus-update-activation-environment", "exit 19")
        result = self.run_script("sway/scripts/session-start", expected=19)
        self.assertIn("startup failed", result.stderr)
        self.assertIn("idle locking may be unavailable", self.log.read_text())

    def test_startup_detects_failed_daemon_even_when_target_starts(self):
        self.env.update(XDG_CURRENT_DESKTOP="sway", SWAYSOCK="/test/socket")
        theme = self.seed(".config/sway/scripts/theme", "#!/bin/bash\nexit 0\n")
        theme.chmod(0o755)
        self.stub("systemctl", '''printf 'systemctl %s\\n' "$*" >> "$TEST_LOG"
[[ "$*" != *'is-active --quiet sway-swayidle.service'* ]]''')
        self.run_script("sway/scripts/session-start", expected=1)
        commands = self.log.read_text()
        self.assertIn("start sway-session.target", commands)
        self.assertIn("notification", commands)

    def test_failed_update_restores_previous_managed_copy(self):
        self.run_script("install.sh")
        marker = self.seed(".local/share/sway/personal-marker", "keep my edits\n")
        self.stub("systemctl", "exit 42")
        self.run_script("install.sh", expected=42)
        self.assertEqual(marker.read_text(), "keep my edits\n")
        self.assertTrue((self.home / ".config/sway/config").is_file())

    def test_kwallet_handoff_is_guarded_and_does_not_break_companion_startup(self):
        self.env.update(XDG_CURRENT_DESKTOP="sway", SWAYSOCK="/test/socket")
        theme = self.seed(".config/sway/scripts/theme", "#!/bin/bash\nexit 0\n")
        theme.chmod(0o755)
        # Substitute only the packaged helper path in an isolated script copy.
        # Do not add a production override or run the host's real PAM helper.
        helper = self.bin / "pam_kwallet_init"
        script = self.root / "session-start"
        script.write_text((REPO / "sway/scripts/session-start").read_text().replace(
            "/usr/lib/pam_kwallet_init", str(helper)))
        script.chmod(0o755)
        self.stub("pam_kwallet_init", 'echo wallet-handoff >> "$TEST_LOG"')
        self.run_script(str(script))
        self.assertNotIn("wallet-handoff", self.log.read_text())
        self.env["PAM_KWALLET5_LOGIN"] = "/test/pam-socket"
        self.run_script(str(script))
        commands = self.log.read_text()
        self.assertEqual(commands.count("wallet-handoff"), 1)
        self.assertLess(commands.rindex("dbus-update-activation-environment"),
                        commands.index("wallet-handoff"))
        self.assertLess(commands.rindex("start sway-session.target"),
                        commands.index("wallet-handoff"))
        self.stub("pam_kwallet_init", "exit 23")
        result = self.run_script(str(script))
        self.assertIn("KWallet PAM initialization failed", result.stderr)
        helper.unlink()
        result = self.run_script(str(script))
        self.assertNotIn("KWallet PAM initialization failed", result.stderr)

    def test_custom_data_and_state_roots_survive_reinstallation(self):
        data = self.root / "data"
        state = self.root / "state with spaces"
        self.env.update(XDG_DATA_HOME=str(data), XDG_STATE_HOME=str(state))
        self.run_script("install.sh")
        config = self.home / ".config/sway/config"
        self.assertEqual(config.resolve(), data / "sway/sway/config")
        (data / "sway/marker").write_text("preserve")
        self.run_script("install.sh")
        backups = list((state / "sway/backups").glob("*/installed-files/marker"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "preserve")

    def test_relative_xdg_roots_rejected_before_mutation(self):
        for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
            with self.subTest(key=key):
                self.env[key] = "relative/path"
                result = self.run_script("install.sh", "--dry-run", expected=1)
                self.assertIn("must be absolute", result.stderr)
                del self.env[key]
        self.assertFalse(list(self.home.iterdir()))
        self.assertFalse(self.log.exists())

    def test_ensure_recovers_when_all_generated_theme_files_are_missing(self):
        self.run_script("install.sh")
        root = self.home / ".local/share/sway"
        (root / "sway/theme.env").unlink()
        (root / "sway/config.d/00_colors.conf").unlink()
        self.run_script(str(root / "sway/scripts/theme"), "--ensure")
        self.assertIn("THEME=onedark", (root / "sway/theme.env").read_text())
        self.assertTrue((root / "sway/config.d/00_colors.conf").is_file())

    def test_optional_reload_failure_does_not_abort_theme_change(self):
        self.run_script("install.sh")
        root = self.home / ".local/share/sway"
        for cmd in ("swaymsg", "makoctl", "systemctl"):
            self.stub(cmd, "exit 42")
        sound = root / "sway/scripts/sound"
        sound.write_text("#!/bin/bash\nexit 0\n")
        self.run_script(str(root / "sway/scripts/theme"), "nord")
        self.assertIn("THEME=nord", (root / "sway/theme.env").read_text())
        self.assertIn("notification", self.log.read_text())

    def test_wallet_check_does_not_activate_missing_provider(self):
        self.stub("busctl", '''printf 'busctl %s\\n' "$*" >> "$TEST_LOG"
exit 1''')
        result = self.run_script("sway/scripts/wallet-check", expected=1)
        self.assertIn("does not mean credentials were deleted", result.stdout)
        commands = self.log.read_text()
        self.assertIn("--auto-start=no", commands)
        self.assertNotIn("GetSecret", commands)

    def test_wallet_check_only_reports_provider_identity(self):
        self.stub("busctl", '''printf 'busctl %s\\n' "$*" >> "$TEST_LOG"
case "$*" in
  *GetNameOwner*) echo 's ":1.42"' ;;
  *GetConnectionUnixProcessID*) echo 'u 123' ;;
  *) exit 99 ;;
esac''')
        result = self.run_script("sway/scripts/wallet-check")
        self.assertIn("Secret Service owner:", result.stdout)
        self.assertNotIn("get-property", self.log.read_text())
        self.assertNotIn("GetSecret", self.log.read_text())


if __name__ == "__main__":
    unittest.main()
