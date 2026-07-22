import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fed_agent.py"
REGISTRY = ROOT / "agents" / "peers.json"


def load_module():
    spec = importlib.util.spec_from_file_location("fed_agent", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RegistryTests(unittest.TestCase):
    def test_default_preset_preserves_existing_peers(self):
        module = load_module()
        registry = module.load_registry(REGISTRY)

        self.assertEqual(
            module.resolve_peers(registry, preset="default"),
            ["claude", "codex", "hermes"],
        )

    def test_ux_preset_adds_kimi_specialist(self):
        module = load_module()
        registry = module.load_registry(REGISTRY)

        self.assertEqual(
            module.resolve_peers(registry, preset="ux"),
            ["claude", "codex", "hermes", "kimi-ux"],
        )

    def test_kimi_peer_pins_openrouter_model_and_profile(self):
        module = load_module()
        peer = module.get_peer(module.load_registry(REGISTRY), "kimi-ux")

        self.assertEqual(peer["runtime"], "hermes-profile")
        self.assertEqual(peer["reader"], "hermes")
        self.assertEqual(peer["profile"], "kimi-ux")
        self.assertEqual(peer["provider"], "openrouter")
        self.assertEqual(peer["model"], "moonshotai/kimi-k3")
        self.assertEqual(
            peer["knowledge"],
            ["agents/knowledge/marketta-product-design.md"],
        )
        self.assertFalse(peer["default"])

    def test_kimi_prompt_composes_core_role_and_marketta_knowledge(self):
        module = load_module()
        peer = module.get_peer(module.load_registry(REGISTRY), "kimi-ux")

        prompt = module.compose_peer_prompt(peer).decode("utf-8")

        self.assertIn("Federated UX/UI Design Specialist", prompt)
        self.assertIn("Marketta Product Design Field Manual", prompt)
        self.assertIn("Owner Hub", prompt)
        self.assertIn("Operator console", prompt)
        self.assertIn("Client website", prompt)
        self.assertIn("headline fully legible within 900ms", prompt)

    def test_unknown_peer_is_rejected(self):
        module = load_module()
        registry = module.load_registry(REGISTRY)

        with self.assertRaisesRegex(ValueError, "unknown peer"):
            module.get_peer(registry, "not-real")


class CredentialTests(unittest.TestCase):
    def test_env_file_value_is_loaded_without_shell_evaluation(self):
        module = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "OTHER=value\nOPENROUTER_API_KEY='sk-or-v1-test-$HOME'\n",
                encoding="utf-8",
            )

            value = module.read_dotenv_value(env_path, "OPENROUTER_API_KEY")

        self.assertEqual(value, "sk-or-v1-test-$HOME")

    def test_upsert_secret_keeps_file_private_and_does_not_duplicate_key(self):
        module = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "OPENROUTER_API_KEY=old\nOTHER=value\nOPENROUTER_API_KEY=stale\n",
                encoding="utf-8",
            )

            module.upsert_dotenv_secret(env_path, "OPENROUTER_API_KEY", "new-secret")

            text = env_path.read_text(encoding="utf-8")
            mode = env_path.stat().st_mode & 0o777

        self.assertEqual(text.count("OPENROUTER_API_KEY="), 1)
        self.assertIn("OPENROUTER_API_KEY=new-secret", text)
        self.assertIn("OTHER=value", text)
        self.assertEqual(mode, 0o600)


class CliTests(unittest.TestCase):
    def test_resolve_cli_emits_one_peer_per_line(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "resolve", "--preset", "ux"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            ["claude", "codex", "hermes", "kimi-ux"],
        )

    def test_registry_contains_no_secret_value(self):
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))

        self.assertNotIn("sk-or-", json.dumps(data))
        self.assertEqual(
            data["peers"]["kimi-ux"]["credential_env"],
            "OPENROUTER_API_KEY",
        )


class SetupLifecycleTests(unittest.TestCase):
    def make_fake_hermes(self, root):
        bin_path = root / "bin"
        bin_path.mkdir()
        hermes = bin_path / "hermes"
        hermes.write_text(
            """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_HERMES_LOG"
if [ "$1 $2" = "profile show" ]; then
  profile="$3"
  if [ ! -d "$HERMES_HOME/profiles/$profile" ]; then exit 1; fi
  printf 'Profile: %s\\nModel:   moonshotai/kimi-k3 (openrouter)\\n' "$profile"
  exit 0
fi
if [ "$1 $2" = "profile create" ]; then
  mkdir -p "$HERMES_HOME/profiles/$3"
  exit 0
fi
if [ "$1 $2" = "profile delete" ]; then
  rm -rf "$HERMES_HOME/profiles/$4"
  exit 0
fi
if [ "$1 $2" = "profile alias" ]; then exit 0; fi
if [ "$1" = "-p" ] && [ "$3 $4" = "config set" ]; then exit 0; fi
exit 0
""",
            encoding="utf-8",
        )
        hermes.chmod(0o755)
        alias = bin_path / "kimi-ux"
        alias.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        alias.chmod(0o755)
        return bin_path

    def test_setup_creates_isolated_profile_without_printing_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_path = Path(tmp)
            bin_path = self.make_fake_hermes(temp_path)
            hermes_home = temp_path / ".hermes"
            source_env = temp_path / "source.env"
            secret = "test-openrouter-secret"
            source_env.write_text("OPENROUTER_API_KEY=%s\n" % secret, encoding="utf-8")
            log_path = temp_path / "hermes.log"
            env = os.environ.copy()
            env["PATH"] = str(bin_path) + os.pathsep + env["PATH"]
            env["HERMES_HOME"] = str(hermes_home)
            env["FAKE_HERMES_LOG"] = str(log_path)
            env.pop("OPENROUTER_API_KEY", None)

            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "setup",
                    "kimi-ux",
                    "--env-file",
                    str(source_env),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            profile_home = hermes_home / "profiles" / "kimi-ux"
            target_env = profile_home / ".env"
            target_prompt = profile_home / "SOUL.md"
            log = log_path.read_text(encoding="utf-8")
            configured_secret = load_module().read_dotenv_value(
                target_env, "OPENROUTER_API_KEY"
            )
            target_mode = target_env.stat().st_mode & 0o777
            target_prompt_text = target_prompt.read_text(encoding="utf-8")

        self.assertEqual(configured_secret, secret)
        self.assertEqual(target_mode, 0o600)
        self.assertEqual(
            target_prompt_text,
            load_module().compose_peer_prompt(
                load_module().get_peer(load_module().load_registry(REGISTRY), "kimi-ux")
            ).decode("utf-8"),
        )
        self.assertIn("config set model.provider openrouter", log)
        self.assertIn("config set model.default moonshotai/kimi-k3", log)
        self.assertNotIn(secret, result.stdout + result.stderr + log)

    def test_setup_fails_without_credential_and_does_not_print_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_path = Path(tmp)
            bin_path = self.make_fake_hermes(temp_path)
            env = os.environ.copy()
            env["PATH"] = str(bin_path) + os.pathsep + env["PATH"]
            env["HERMES_HOME"] = str(temp_path / ".hermes")
            env["FAKE_HERMES_LOG"] = str(temp_path / "hermes.log")
            env.pop("OPENROUTER_API_KEY", None)

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "setup", "kimi-ux"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("OPENROUTER_API_KEY", result.stderr)
        self.assertNotIn("sk-or-", result.stderr)

    def test_doctor_validates_profile_model_prompt_and_credential(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_path = Path(tmp)
            bin_path = self.make_fake_hermes(temp_path)
            source_env = temp_path / "source.env"
            source_env.write_text("OPENROUTER_API_KEY=test-key\n", encoding="utf-8")
            env = os.environ.copy()
            env["PATH"] = str(bin_path) + os.pathsep + env["PATH"]
            env["HERMES_HOME"] = str(temp_path / ".hermes")
            env["FAKE_HERMES_LOG"] = str(temp_path / "hermes.log")

            setup = subprocess.run(
                [sys.executable, str(SCRIPT), "setup", "kimi-ux", "--env-file", str(source_env)],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(setup.returncode, 0, setup.stderr)
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "doctor", "kimi-ux"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK kimi-ux", result.stdout)
        self.assertNotIn("test-key", result.stdout + result.stderr)

    def test_doctor_detects_drift_in_composed_knowledge(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_path = Path(tmp)
            bin_path = self.make_fake_hermes(temp_path)
            source_env = temp_path / "source.env"
            source_env.write_text("OPENROUTER_API_KEY=test-key\n", encoding="utf-8")
            env = os.environ.copy()
            env["PATH"] = str(bin_path) + os.pathsep + env["PATH"]
            env["HERMES_HOME"] = str(temp_path / ".hermes")
            env["FAKE_HERMES_LOG"] = str(temp_path / "hermes.log")

            setup = subprocess.run(
                [sys.executable, str(SCRIPT), "setup", "kimi-ux", "--env-file", str(source_env)],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(setup.returncode, 0, setup.stderr)
            soul = temp_path / ".hermes" / "profiles" / "kimi-ux" / "SOUL.md"
            soul.write_text(soul.read_text(encoding="utf-8") + "\nDRIFT\n", encoding="utf-8")

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "doctor", "kimi-ux"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("registered prompt and knowledge", result.stderr)

    def test_remove_requires_confirmation_flag(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "remove", "kimi-ux"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--yes", result.stderr)


if __name__ == "__main__":
    unittest.main()
