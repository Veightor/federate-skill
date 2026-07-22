import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fed_sessions.sh"


FAKE_TMUX = """#!/bin/sh
case "$1" in
  has-session) exit 1 ;;
  list-sessions) exit 0 ;;
  capture-pane) exit 0 ;;
  display-message) echo 0; exit 0 ;;
  show-options) exit 0 ;;
  send-keys) printf '%s\\n' "$*" >> "$TMUX_LOG"; exit 0 ;;
  *) exit 0 ;;
esac
"""


def executable(path, content="#!/bin/sh\nexit 0\n"):
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class RegistryDrivenSessionTests(unittest.TestCase):
    def run_sessions(self, extra_env):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        temp_path = Path(temporary.name)
        bin_path = temp_path / "bin"
        bin_path.mkdir()
        executable(bin_path / "tmux", FAKE_TMUX)
        for command in ("claude", "codex", "hermes", "kimi-ux"):
            executable(bin_path / command)
        log_path = temp_path / "tmux.log"

        env = os.environ.copy()
        env.update(extra_env)
        env["PATH"] = str(bin_path) + os.pathsep + env["PATH"]
        env["TMUX_LOG"] = str(log_path)
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        log = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        return result, log

    def test_ux_preset_creates_kimi_session_with_shell_safe_variable_name(self):
        result, log = self.run_sessions({"FED_PRESET": "ux", "FED_NS": "test-ux"})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("KIMI_UX_SESSION=fed-test-ux-kimi-ux-0", result.stdout)
        self.assertIn("send-keys -t fed-test-ux-kimi-ux-0 kimi-ux --cli --yolo Enter", log)

    def test_default_preset_does_not_create_optional_kimi_session(self):
        result, log = self.run_sessions({"FED_NS": "test-default"})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("KIMI_UX_SESSION", result.stdout)
        self.assertNotIn("kimi-ux --cli", log)

    def test_unknown_explicit_peer_fails_with_registry_error(self):
        result, _ = self.run_sessions(
            {"FED_AGENTS": "claude,not-real", "FED_NS": "test-unknown"}
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown peer", result.stderr)


if __name__ == "__main__":
    unittest.main()
