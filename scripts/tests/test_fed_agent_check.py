#!/usr/bin/env python3
"""Hermetic tests for Federate agent/model selection and state."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "fed_agent_check.py"

DEFAULT_MODELS = [
    {
        "slug": "gpt-5.5",
        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "xhigh"}],
        "isDefault": True,
        "priority": 0,
        "description": "default, but not policy-best",
    },
    {
        "slug": "gpt-5.6-sol",
        "supported_reasoning_levels": [
            {"effort": "low"},
            {"effort": "max"},
            {"effort": "ultra"},
        ],
        "isDefault": False,
        "priority": 99,
    },
]

FAKE_CLI = r'''#!/usr/bin/env python3
import json
import os
import sys
import time

name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
if args == ["--version"]:
    if name == "claude":
        print(os.environ.get("CLAUDE_VERSION", "2.1.205 (Claude Code)"))
    elif name == "hermes" and os.environ.get("EMIT_UTF8_VERSION") == "1":
        sys.stdout.buffer.write(b"Hermes Agent \xc2\xb7 test\n")
    else:
        print(name + " test-1.0")
    raise SystemExit(0)
if name == "claude" and args == ["--help"]:
    print(os.environ.get(
        "CLAUDE_HELP",
        "--model <model> aliases: best, fable, opus, sonnet\n"
        "--effort <level> (low, medium, high, xhigh, max)",
    ))
    raise SystemExit(0)
if name != "codex":
    raise SystemExit(0)
models = json.loads(os.environ.get("CODEX_MODELS", "[]"))
if args == ["app-server"]:
    if os.environ.get("CODEX_FAIL_APP") == "1":
        raise SystemExit(3)
    for line in sys.stdin:
        message = json.loads(line)
        if message.get("method") == "initialize":
            print(json.dumps({"id": message["id"], "result": {"serverInfo": {"name": "fake"}}}), flush=True)
            if os.environ.get("CODEX_BREAK_PIPE") == "1":
                sys.stdin.close()
                time.sleep(2)
                raise SystemExit(0)
        elif message.get("method") == "model/list":
            print(json.dumps({"id": message["id"], "result": {"data": models}}), flush=True)
    raise SystemExit(0)
if args[:2] == ["debug", "models"]:
    bundled = "--bundled" in args
    if os.environ.get("CODEX_FAIL_DEBUG") == "1" or (bundled and os.environ.get("CODEX_FAIL_BUNDLED") == "1"):
        print("discovery disabled", file=sys.stderr)
        raise SystemExit(4)
    if os.environ.get("CODEX_DEBUG_PREFIX"):
        print(os.environ["CODEX_DEBUG_PREFIX"])
    print(json.dumps({"models": models}))
    raise SystemExit(0)
raise SystemExit(2)
'''


class Fixture:
    def __init__(self, *, binaries: tuple[str, ...] = ("claude", "codex", "hermes")):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in binaries:
            path = self.bin / name
            path.write_text(FAKE_CLI, encoding="utf-8")
            path.chmod(0o755)
        self.home = self.root / "home"
        self.hermes = self.home / ".hermes"
        self.hermes.mkdir(parents=True)
        (self.hermes / "config.yaml").write_text(
            "model:\n  default: zai-org/GLM-5.2-TEE\n  provider: custom:chutes.ai\n"
            "agent:\n  reasoning_effort: max\n",
            encoding="utf-8",
        )
        (self.hermes / "provider_models_cache.json").write_text(
            json.dumps(
                {
                    "chutes.ai": {
                        "at": time.time(),
                        "fp": "fixture",
                        "models": ["zai-org/GLM-5.2-TEE", "zai-org/GLM-5"],
                    }
                }
            ),
            encoding="utf-8",
        )
        self.state = self.root / "uncreated" / "federate" / "agents-v1.json"
        self.env = os.environ.copy()
        for name in (
            "FEDERATE_STATE_FILE",
            "XDG_STATE_HOME",
            "FED_CLAUDE_CMD",
            "FED_CODEX_CMD",
            "FED_HERMES_CMD",
            "FED_CLAUDE_MODEL",
            "FED_CLAUDE_EFFORT",
            "FED_CODEX_MODEL",
            "FED_CODEX_EFFORT",
            "FED_HERMES_MODEL",
            "FED_HERMES_PROVIDER",
            "HERMES_CONFIG_FILE",
            "HERMES_MODEL_CACHE",
        ):
            self.env.pop(name, None)
        python_dir = str(Path(sys.executable).resolve().parent)
        self.env.update(
            {
                "HOME": str(self.home),
                "HERMES_HOME": str(self.hermes),
                "PATH": os.pathsep.join((str(self.bin), python_dir, os.defpath)),
                "CODEX_MODELS": json.dumps(DEFAULT_MODELS),
            }
        )

    def close(self) -> None:
        self.temp.cleanup()

    def run(self, *args: str, env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess[str], dict]:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=ROOT,
            env=env or self.env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
        )
        lines = proc.stdout.splitlines()
        if len(lines) != 1 or not lines[0].startswith("AGENT_SELECTION "):
            raise AssertionError(f"unexpected output: stdout={proc.stdout!r} stderr={proc.stderr!r}")
        return proc, json.loads(lines[0].removeprefix("AGENT_SELECTION "))

    def check(self, *, offline: bool = False, env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess[str], dict]:
        args = ["check", "--state", str(self.state), "--timeout", "1"]
        if offline:
            args.append("--offline")
        return self.run(*args, env=env)


class FedAgentCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = Fixture()

    def tearDown(self) -> None:
        self.fx.close()

    def test_first_run_is_read_only_and_uses_policy_not_default_or_ultra(self):
        proc, report = self.fx.check()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["state"]["status"], "MISSING")
        self.assertFalse(self.fx.state.parent.exists(), "check must not create its state directory")
        self.assertEqual(report["agents"]["claude"]["status"], "FIRST_RUN")
        self.assertEqual(report["agents"]["claude"]["recommended"]["requested_model"], "best")
        self.assertEqual(report["agents"]["claude"]["recommended"]["effort"], "max")
        self.assertFalse(report["agents"]["claude"]["paid_probe"])
        codex = report["agents"]["codex"]
        self.assertEqual(codex["status"], "FIRST_RUN")
        self.assertEqual(codex["recommended"]["requested_model"], "gpt-5.6-sol")
        self.assertEqual(codex["recommended"]["effort"], "max")
        hermes = report["agents"]["hermes"]
        self.assertEqual(hermes["recommended"]["provider"], "custom:chutes.ai")
        self.assertEqual(hermes["recommended"]["requested_model"], "zai-org/GLM-5.2-TEE")
        self.assertIsNone(hermes["recommended"]["effort"])
        self.assertEqual(hermes["observed_effort"], "max")

    def test_claude_capabilities_choose_only_supported_alias_and_effort(self):
        env = dict(self.fx.env)
        env["CLAUDE_VERSION"] = "2.1.72 (Claude Code)"
        env["CLAUDE_HELP"] = "--model <model> aliases: opus, sonnet\n--effort <level> (low, medium, high)"
        _, old = self.fx.check(env=env)
        claude = old["agents"]["claude"]
        self.assertEqual(claude["status"], "FIRST_RUN")
        self.assertEqual(claude["selected"]["requested_model"], "opus")
        self.assertEqual(claude["selected"]["effort"], "high")
        self.assertFalse(claude["capabilities"]["best_alias"])

        env["CLAUDE_HELP"] = "--model <model> aliases: opus, sonnet"
        _, no_effort = self.fx.check(env=env)
        claude = no_effort["agents"]["claude"]
        self.assertEqual(claude["selected"]["requested_model"], "opus")
        self.assertIsNone(claude["selected"]["effort"])
        self.assertIsNotNone(claude["capability_warning"])

        env["CLAUDE_HELP"] = "Claude Code without structured model flags"
        _, unsupported = self.fx.check(env=env)
        claude = unsupported["agents"]["claude"]
        self.assertEqual(claude["status"], "DEGRADED")
        self.assertIsNone(claude["selected"])

        self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "claude",
            "--requested-model",
            "best",
            "--effort",
            "max",
        )
        env["CLAUDE_HELP"] = "--model <model> aliases: opus, sonnet\n--effort <level> (low, medium, high)"
        _, downgraded = self.fx.check(env=env)
        claude = downgraded["agents"]["claude"]
        self.assertEqual(claude["status"], "SELECTION_INVALID")
        self.assertEqual(claude["selected"]["requested_model"], "opus")

    def test_online_codex_uses_interactive_app_server(self):
        env = dict(self.fx.env)
        env["CODEX_FAIL_DEBUG"] = "1"
        proc, report = self.fx.check(offline=False, env=env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["agents"]["codex"]["source"], "app-server")
        self.assertEqual(report["agents"]["codex"]["recommended"]["requested_model"], "gpt-5.6-sol")

    def test_codex_app_server_broken_pipe_uses_catalog_fallback(self):
        env = dict(self.fx.env)
        env["CODEX_BREAK_PIPE"] = "1"
        proc, report = self.fx.check(offline=False, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        codex = report["agents"]["codex"]
        self.assertEqual(codex["source"], "debug")
        self.assertEqual(codex["status"], "FIRST_RUN")
        self.assertEqual(codex["recommended"]["requested_model"], "gpt-5.6-sol")

    def test_hermes_cache_is_observational_and_freshness_bounded(self):
        _, fresh = self.fx.check()
        hermes = fresh["agents"]["hermes"]
        self.assertEqual(hermes["freshness"], "fresh_cache")
        self.assertFalse(hermes["authoritative"])
        self.assertFalse(hermes["cache_binding_verified"])
        self.assertEqual(hermes["cache_ttl_seconds"], 3600)
        self.assertEqual(hermes["status"], "FIRST_RUN")

        cache_path = self.fx.hermes / "provider_models_cache.json"
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        cache["chutes.ai"]["at"] = 1
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
        _, stale = self.fx.check()
        hermes = stale["agents"]["hermes"]
        self.assertEqual(hermes["freshness"], "stale_cache")
        self.assertFalse(hermes["authoritative"])
        self.assertEqual(hermes["status"], "DEGRADED")
        self.assertIsNone(hermes["selected"])

    def test_hermes_yaml_scalars_and_cache_membership_are_safe(self):
        config_path = self.fx.hermes / "config.yaml"
        config_path.write_text(
            "model:\n"
            "  default: zai-org/GLM-5.2-TEE # preferred\n"
            "  provider: 'custom:chutes.ai' # account\n"
            "agent:\n"
            '  reasoning_effort: "max" # observed only\n',
            encoding="utf-8",
        )
        _, parsed = self.fx.check()
        hermes = parsed["agents"]["hermes"]
        self.assertEqual(hermes["status"], "FIRST_RUN")
        self.assertEqual(hermes["recommended"]["requested_model"], "zai-org/GLM-5.2-TEE")
        self.assertEqual(hermes["recommended"]["provider"], "custom:chutes.ai")
        self.assertEqual(hermes["observed_effort"], "max")
        self.assertTrue(hermes["configured_model_observed"])

        config_path.write_text(
            "model:\n"
            '  default: "zai\\u002dorg/GLM-unknown"\n'
            "  provider: custom:chutes.ai\n",
            encoding="utf-8",
        )
        _, unknown = self.fx.check()
        hermes = unknown["agents"]["hermes"]
        self.assertEqual(hermes["recommended"]["requested_model"], "zai-org/GLM-unknown")
        self.assertFalse(hermes["configured_model_observed"])
        self.assertEqual(hermes["status"], "DEGRADED")
        self.assertIsNone(hermes["selected"])

    def test_hermes_config_change_is_catalog_change_not_certified_upgrade(self):
        _, initial = self.fx.check()
        fingerprint = initial["agents"]["hermes"]["fingerprint"]
        self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "hermes",
            "--provider",
            "custom:chutes.ai",
            "--requested-model",
            "zai-org/GLM-5.2-TEE",
            "--catalog-fingerprint",
            fingerprint,
        )
        (self.fx.hermes / "config.yaml").write_text(
            "model:\n  default: zai-org/GLM-5\n  provider: custom:chutes.ai\n"
            "agent:\n  reasoning_effort: max\n",
            encoding="utf-8",
        )
        _, changed = self.fx.check()
        hermes = changed["agents"]["hermes"]
        self.assertEqual(hermes["status"], "CATALOG_CHANGED")
        self.assertEqual(hermes["selected"]["requested_model"], "zai-org/GLM-5.2-TEE")
        self.assertEqual(hermes["recommended"]["requested_model"], "zai-org/GLM-5")

    def test_codex_fingerprint_ignores_order_priority_and_prose_but_tracks_default(self):
        _, first = self.fx.check()
        changed = [dict(item) for item in reversed(DEFAULT_MODELS)]
        changed[0]["priority"] = -100
        changed[0]["description"] = "different prose"
        env = dict(self.fx.env)
        env["CODEX_MODELS"] = json.dumps(changed)
        _, second = self.fx.check(env=env)

        self.assertEqual(
            first["agents"]["codex"]["fingerprint"],
            second["agents"]["codex"]["fingerprint"],
        )
        changed[0]["isDefault"] = not changed[0].get("isDefault", False)
        env["CODEX_MODELS"] = json.dumps(changed)
        _, third = self.fx.check(env=env)
        self.assertNotEqual(
            first["agents"]["codex"]["fingerprint"],
            third["agents"]["codex"]["fingerprint"],
        )

    def test_codex_policy_excludes_explicitly_unsupported_catalog_entries(self):
        models = [dict(item) for item in DEFAULT_MODELS]
        models[1]["supported_in_api"] = False
        env = dict(self.fx.env)
        env["CODEX_MODELS"] = json.dumps(models)

        _, report = self.fx.check(env=env)

        codex = report["agents"]["codex"]
        self.assertEqual(codex["recommended"]["requested_model"], "gpt-5.5")
        self.assertNotIn("gpt-5.6-sol", {item["id"] for item in codex["available"]})

    def test_record_and_ack_are_atomic_private_and_preserve_only_durable_entries(self):
        _, check = self.fx.check()
        fingerprint = check["agents"]["codex"]["fingerprint"]
        proc, record = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--provider",
            "openai",
            "--requested-model",
            "gpt-5.6-sol",
            "--effort",
            "max",
            "--catalog-fingerprint",
            fingerprint,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(record["last_successful"]["binary"]["command"], "codex")
        self.assertEqual(stat.S_IMODE(self.fx.state.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.fx.state.stat().st_mode), 0o600)

        proc, _ = self.fx.run(
            "ack-catalog",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--fingerprint",
            fingerprint,
            "--decision",
            "declined",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        state = json.loads(self.fx.state.read_text(encoding="utf-8"))
        self.assertEqual(state["schema"], "federate.agent-state.v1")
        self.assertEqual(state["version"], 1)
        self.assertEqual(set(state), {"schema", "version", "agents"})
        self.assertEqual(set(state["agents"]["codex"]), {"last_successful", "catalog_ack"})
        self.assertEqual(stat.S_IMODE((self.fx.state.parent / (self.fx.state.name + ".lock")).stat().st_mode), 0o600)
        self.assertFalse(list(self.fx.state.parent.glob(f".{self.fx.state.name}.*")))

        existing_parent = self.fx.root / "existing-state-parent"
        existing_parent.mkdir(mode=0o750)
        existing_state = existing_parent / "agents.json"
        proc, _ = self.fx.run(
            "record-success",
            "--state",
            str(existing_state),
            "--agent",
            "claude",
            "--requested-model",
            "best",
            "--effort",
            "max",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            stat.S_IMODE(existing_parent.stat().st_mode),
            0o750,
            "an explicit state's existing parent permissions must be preserved",
        )
        _, checked = self.fx.check()
        remembered = checked["agents"]["codex"]["last_successful"]
        self.assertEqual(remembered["binary"]["command"], "codex")
        self.assertEqual(remembered["requested_model"], "gpt-5.6-sol")
        self.assertEqual(remembered["effort"], "max")

    def test_catalog_change_is_reported_once_then_ack_suppresses_it(self):
        _, initial = self.fx.check()
        old_fingerprint = initial["agents"]["codex"]["fingerprint"]
        self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--provider",
            "openai",
            "--requested-model",
            "gpt-5.6-sol",
            "--effort",
            "max",
            "--catalog-fingerprint",
            old_fingerprint,
        )
        _, current = self.fx.check()
        self.assertEqual(current["agents"]["codex"]["status"], "CURRENT")

        env = dict(self.fx.env)
        env["CODEX_MODELS"] = json.dumps(DEFAULT_MODELS + [{"slug": "future-unknown", "supported_reasoning_levels": []}])
        _, changed = self.fx.check(env=env)
        self.assertEqual(changed["agents"]["codex"]["status"], "CATALOG_CHANGED")
        new_fingerprint = changed["agents"]["codex"]["fingerprint"]
        self.fx.run(
            "ack-catalog",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--fingerprint",
            new_fingerprint,
            "--decision",
            "declined",
            env=env,
        )
        _, acknowledged = self.fx.check(env=env)
        self.assertEqual(acknowledged["agents"]["codex"]["status"], "CURRENT")

    def test_corrupt_and_future_state_are_read_only_and_refused_by_writers(self):
        self.fx.state.parent.mkdir(parents=True)
        self.fx.state.write_text("{broken", encoding="utf-8")
        before = self.fx.state.read_bytes()
        proc, report = self.fx.check()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["state"]["status"], "CORRUPT")
        self.assertEqual(report["agents"]["codex"]["status"], "DEGRADED")
        self.assertEqual(self.fx.state.read_bytes(), before)
        proc, error = self.fx.run(
            "ack-catalog",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--fingerprint",
            "sha256:test",
            "--decision",
            "declined",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(error["error"]["code"], "CORRUPT")
        self.assertEqual(self.fx.state.read_bytes(), before)

        future = {"schema": "federate.agent-state.v2", "version": 2, "agents": {}}
        self.fx.state.write_text(json.dumps(future), encoding="utf-8")
        proc, error = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "claude",
            "--requested-model",
            "best",
            "--effort",
            "max",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(error["error"]["code"], "FUTURE_SCHEMA")
        self.assertEqual(json.loads(self.fx.state.read_text(encoding="utf-8")), future)

    def test_invalid_remembered_selection_is_detected(self):
        self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--provider",
            "openai",
            "--requested-model",
            "retired-model",
            "--effort",
            "max",
        )
        _, report = self.fx.check()
        self.assertEqual(report["agents"]["codex"]["status"], "SELECTION_INVALID")
        self.assertEqual(report["agents"]["codex"]["selected"]["requested_model"], "gpt-5.6-sol")

    def test_missing_binary_discovery_failure_offline_and_overrides(self):
        missing = Fixture(binaries=("claude", "codex"))
        self.addCleanup(missing.close)
        _, report = missing.check()
        self.assertEqual(report["agents"]["hermes"]["status"], "MISSING_BINARY")
        env = dict(missing.env)
        env["FED_HERMES_MODEL"] = "cannot-supply-an-executable"
        _, report = missing.check(env=env)
        self.assertEqual(report["agents"]["hermes"]["status"], "MISSING_BINARY")

        env["FED_HERMES_CMD"] = "remote-hermes-wrapper"
        _, report = missing.check(env=env)
        self.assertEqual(report["agents"]["hermes"]["status"], "OVERRIDDEN")

        env = dict(self.fx.env)
        env.update({"CODEX_FAIL_APP": "1", "CODEX_FAIL_DEBUG": "1", "CODEX_FAIL_BUNDLED": "1"})
        _, report = self.fx.check(offline=False, env=env)
        self.assertEqual(report["agents"]["codex"]["status"], "DEGRADED")
        self.assertIsNone(report["agents"]["codex"]["selected"])

        _, offline = self.fx.check(offline=True)
        self.assertEqual(offline["agents"]["codex"]["freshness"], "offline")
        self.assertFalse(offline["agents"]["codex"]["authoritative"])
        self.assertEqual(offline["agents"]["codex"]["status"], "DEGRADED")
        self.assertIsNone(offline["agents"]["codex"]["selected"])

        env = dict(self.fx.env)
        env["FED_CLAUDE_CMD"] = "anything --opaque"
        env["FED_CODEX_MODEL"] = "explicit-model"
        _, report = self.fx.check(env=env)
        self.assertEqual(report["agents"]["claude"]["status"], "OVERRIDDEN")
        self.assertEqual(report["agents"]["claude"]["reason"], "opaque_command")
        self.assertEqual(report["agents"]["codex"]["status"], "OVERRIDDEN")
        self.assertEqual(report["agents"]["codex"]["selected"]["requested_model"], "explicit-model")

        env = dict(self.fx.env)
        env.update({"FED_CLAUDE_CMD": "", "FED_CODEX_MODEL": "", "FED_CODEX_EFFORT": ""})
        _, report = self.fx.check(env=env)
        self.assertEqual(report["agents"]["claude"]["status"], "FIRST_RUN")
        self.assertEqual(report["agents"]["codex"]["status"], "FIRST_RUN")

    def test_public_catalog_is_capped_and_debug_warning_prefix_is_tolerated(self):
        many = [
            {"slug": f"model-{index:02d}", "supported_reasoning_levels": []}
            for index in range(40)
        ] + DEFAULT_MODELS
        env = dict(self.fx.env)
        env["CODEX_MODELS"] = json.dumps(many)
        env["CODEX_DEBUG_PREFIX"] = "warning: using cached catalog"
        env["CODEX_FAIL_APP"] = "1"
        _, report = self.fx.check(env=env)
        codex = report["agents"]["codex"]
        self.assertEqual(codex["available_count"], 42)
        self.assertTrue(codex["available_truncated"])
        self.assertEqual(len(codex["available"]), 25)
        self.assertEqual(codex["recommended"]["requested_model"], "gpt-5.6-sol")

    def test_partial_structured_override_starts_from_last_successful(self):
        self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--requested-model",
            "gpt-5.5",
            "--resolved-model",
            "gpt-5.5-account-alias",
            "--effort",
            "low",
        )
        env = dict(self.fx.env)
        env["FED_CODEX_EFFORT"] = "max"
        _, report = self.fx.check(env=env)
        selected = report["agents"]["codex"]["selected"]
        self.assertEqual(selected["requested_model"], "gpt-5.5")
        self.assertEqual(selected["resolved_model"], "gpt-5.5-account-alias")
        self.assertEqual(selected["effort"], "max")

        env.pop("FED_CODEX_EFFORT")
        env["FED_CODEX_MODEL"] = "gpt-5.6-terra"
        _, report = self.fx.check(env=env)
        selected = report["agents"]["codex"]["selected"]
        self.assertEqual(selected["requested_model"], "gpt-5.6-terra")
        self.assertEqual(selected["resolved_model"], "gpt-5.6-terra")
        self.assertIsNone(selected["effort"])
        self.assertEqual(selected["execution_mode"], "single_agent")

        env["FED_CODEX_MODEL"] = "gpt-5.5"
        _, report = self.fx.check(env=env)
        selected = report["agents"]["codex"]["selected"]
        self.assertEqual(selected["requested_model"], "gpt-5.5")
        self.assertIsNone(selected["effort"])

    def test_first_run_partial_override_does_not_fill_unrequested_policy_fields(self):
        env = dict(self.fx.env)
        env["FED_CODEX_MODEL"] = "gpt-5.5"
        _, model_only = self.fx.check(offline=False, env=env)
        selected = model_only["agents"]["codex"]["selected"]
        self.assertEqual(selected["requested_model"], "gpt-5.5")
        self.assertIsNone(selected["effort"])

        env = dict(self.fx.env)
        env["FED_CODEX_EFFORT"] = "high"
        _, effort_only = self.fx.check(offline=False, env=env)
        selected = effort_only["agents"]["codex"]["selected"]
        self.assertIsNone(selected["requested_model"])
        self.assertEqual(selected["effort"], "high")
        self.assertEqual(selected["execution_mode"], "single_agent")

        env["FED_CODEX_EFFORT"] = "ultra"
        _, ultra = self.fx.check(offline=False, env=env)
        self.assertEqual(ultra["agents"]["codex"]["selected"]["execution_mode"], "nested")

        _, recorded = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--requested-model",
            "gpt-5.6-sol",
            "--effort",
            "ultra",
        )
        self.assertEqual(recorded["last_successful"]["execution_mode"], "nested")

        env = dict(self.fx.env)
        env["FED_HERMES_PROVIDER"] = "custom:another-provider"
        _, provider_only = self.fx.check(offline=False, env=env)
        selected = provider_only["agents"]["hermes"]["selected"]
        self.assertEqual(selected["provider"], "custom:another-provider")
        self.assertIsNone(selected["requested_model"])

    def test_explicit_override_remains_authoritative_with_corrupt_state(self):
        self.fx.state.parent.mkdir(parents=True)
        self.fx.state.write_text("{broken", encoding="utf-8")
        env = dict(self.fx.env)
        env["FED_CODEX_MODEL"] = "explicit-model"
        _, report = self.fx.check(offline=False, env=env)
        codex = report["agents"]["codex"]
        self.assertEqual(report["state"]["status"], "CORRUPT")
        self.assertEqual(codex["status"], "OVERRIDDEN")
        self.assertEqual(codex["selected"]["requested_model"], "explicit-model")

    def test_record_infers_provider_and_does_not_persist_opaque_command_secret(self):
        _, initial = self.fx.check()
        fingerprint = initial["agents"]["codex"]["fingerprint"]
        _, codex = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--requested-model",
            "gpt-5.6-sol",
            "--effort",
            "max",
            "--catalog-fingerprint",
            fingerprint,
        )
        self.assertEqual(codex["last_successful"]["provider"], "openai")
        _, checked = self.fx.check()
        self.assertEqual(checked["agents"]["codex"]["status"], "CURRENT")

        self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--provider",
            "custom-compatible-provider",
            "--requested-model",
            "gpt-5.6-sol",
            "--effort",
            "max",
            "--catalog-fingerprint",
            fingerprint,
        )
        _, checked = self.fx.check()
        self.assertEqual(
            checked["agents"]["codex"]["status"],
            "CURRENT",
            "provider identity must not create a false Codex model upgrade",
        )

        _, claude = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "claude",
            "--requested-model",
            "best",
            "--effort",
            "max",
        )
        self.assertEqual(claude["last_successful"]["provider"], "anthropic")
        _, hermes = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "hermes",
            "--requested-model",
            "zai-org/GLM-5.2-TEE",
        )
        self.assertEqual(hermes["last_successful"]["provider"], "custom:chutes.ai")
        env = dict(self.fx.env)
        env["FED_HERMES_PROVIDER"] = "custom:launch-provider"
        _, hermes_override = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "hermes",
            "--requested-model",
            "launch-model",
            env=env,
        )
        self.assertEqual(hermes_override["last_successful"]["provider"], "custom:launch-provider")

        secret_command = "custom-codex --token do-not-persist"
        env = dict(self.fx.env)
        env["FED_CODEX_CMD"] = secret_command
        _, opaque = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--requested-model",
            "gpt-5.6-sol",
            env=env,
        )
        binary = opaque["last_successful"]["binary"]
        self.assertEqual(binary["command"], "FED_CODEX_CMD (opaque override)")
        self.assertTrue(binary["opaque_override"])
        self.assertIsNone(binary["path"])
        self.assertNotIn(secret_command, self.fx.state.read_text(encoding="utf-8"))

    def test_deeply_malformed_v1_state_is_degraded_not_a_traceback(self):
        self.fx.state.parent.mkdir(parents=True)
        malformed_records = [
            {"last_successful": {"requested_model": ["not", "a", "string"]}},
            {
                "last_successful": {
                    "requested_model": "gpt-5.6-sol",
                    "binary": {"command": "codex", "path": ["bad"], "version": None},
                }
            },
            {"last_successful": {"requested_model": "gpt-5.6-sol", "execution_mode": ["bad"]}},
            {"last_successful": {"requested_model": "gpt-5.6-sol", "unexpected": True}},
            {
                "catalog_ack": {
                    "fingerprint": ["bad"],
                    "policy_revision": "sha256:policy",
                    "decision": "declined",
                    "at": "2026-01-01T00:00:00Z",
                }
            },
            {
                "catalog_ack": {
                    "fingerprint": "sha256:catalog",
                    "policy_revision": "sha256:policy",
                    "decision": ["declined"],
                    "at": "2026-01-01T00:00:00Z",
                }
            },
        ]
        for record in malformed_records:
            with self.subTest(record=record):
                state = {
                    "schema": "federate.agent-state.v1",
                    "version": 1,
                    "agents": {"codex": record},
                }
                self.fx.state.write_text(json.dumps(state), encoding="utf-8")
                proc, report = self.fx.check()
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(report["state"]["status"], "CORRUPT")
                self.assertEqual(report["agents"]["codex"]["status"], "DEGRADED")

        self.fx.state.unlink()
        proc, error = self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--requested-model",
            "",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(error["error"]["code"], "INVALID_ARGUMENT")
        proc, error = self.fx.run(
            "ack-catalog",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--fingerprint",
            "",
            "--decision",
            "declined",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(error["error"]["code"], "INVALID_ARGUMENT")

    def test_record_success_clears_stale_catalog_ack(self):
        self.fx.run(
            "ack-catalog",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--fingerprint",
            "sha256:old",
            "--decision",
            "accepted",
        )
        self.fx.run(
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--requested-model",
            "gpt-5.5",
            "--effort",
            "xhigh",
        )
        state = json.loads(self.fx.state.read_text(encoding="utf-8"))
        self.assertNotIn("catalog_ack", state["agents"]["codex"])

    def test_record_success_preserves_matching_decline_for_same_selection(self):
        _, report = self.fx.check()
        fingerprint = report["agents"]["codex"]["fingerprint"]
        record_args = (
            "record-success",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--requested-model",
            "gpt-5.5",
            "--effort",
            "xhigh",
            "--catalog-fingerprint",
            fingerprint,
        )
        self.fx.run(*record_args)
        self.fx.run(
            "ack-catalog",
            "--state",
            str(self.fx.state),
            "--agent",
            "codex",
            "--fingerprint",
            fingerprint,
            "--decision",
            "declined",
        )
        self.fx.run(*record_args)
        state = json.loads(self.fx.state.read_text(encoding="utf-8"))
        self.assertEqual(state["agents"]["codex"]["catalog_ack"]["decision"], "declined")
        _, checked = self.fx.check()
        self.assertEqual(checked["agents"]["codex"]["status"], "CURRENT")

    def test_default_state_path_honors_explicit_then_xdg(self):
        explicit = self.fx.root / "explicit.json"
        env = dict(self.fx.env)
        env["FEDERATE_STATE_FILE"] = str(explicit)
        proc, report = self.fx.run("check", "--offline", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["state"]["path"], str(explicit))

        env.pop("FEDERATE_STATE_FILE")
        xdg = self.fx.root / "xdg"
        env["XDG_STATE_HOME"] = str(xdg)
        _, report = self.fx.run("check", "--offline", env=env)
        self.assertEqual(report["state"]["path"], str(xdg / "federate" / "agents-v1.json"))

        env["XDG_STATE_HOME"] = "relative-state"
        _, report = self.fx.run("check", "--offline", env=env)
        self.assertEqual(
            report["state"]["path"],
            str(self.fx.home / ".local" / "state" / "federate" / "agents-v1.json"),
        )

    def test_invalid_policy_and_state_io_errors_keep_the_one_line_contract(self):
        policy = self.fx.root / "invalid-policy.json"
        policy.write_text(
            json.dumps(
                {
                    "schema": "federate.model-policy.v1",
                    "version": 1,
                    "agents": {"claude": None, "codex": {}, "hermes": {}},
                }
            ),
            encoding="utf-8",
        )
        proc, report = self.fx.run("check", "--policy", str(policy), "--offline")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(report["error"]["code"], "INVALID_POLICY")

        policy.write_text("[]", encoding="utf-8")
        proc, report = self.fx.run("check", "--policy", str(policy), "--offline")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(report["error"]["code"], "INVALID_POLICY")

        not_a_directory = self.fx.root / "state-parent-file"
        not_a_directory.write_text("occupied", encoding="utf-8")
        proc, report = self.fx.run(
            "record-success",
            "--state",
            str(not_a_directory / "agents.json"),
            "--agent",
            "claude",
            "--requested-model",
            "best",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(report["error"]["code"], "IO_ERROR")

    def test_invalid_utf8_boundaries_degrade_without_tracebacks(self):
        self.fx.state.parent.mkdir(parents=True)
        self.fx.state.write_bytes(b"\xff\xfe")
        proc, report = self.fx.check()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["state"]["status"], "CORRUPT")
        self.assertEqual(report["agents"]["codex"]["status"], "DEGRADED")

        self.fx.state.unlink()
        policy = self.fx.root / "invalid-utf8-policy.json"
        policy.write_bytes(b"\xff")
        proc, report = self.fx.run("check", "--policy", str(policy), "--offline")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(report["error"]["code"], "INVALID_POLICY")

        (self.fx.hermes / "config.yaml").write_bytes(b"\xff")
        proc, report = self.fx.check()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["agents"]["hermes"]["status"], "DEGRADED")

        (self.fx.hermes / "config.yaml").write_text(
            "model:\n  default: zai-org/GLM-5.2-TEE\n  provider: custom:chutes.ai\n",
            encoding="utf-8",
        )
        (self.fx.hermes / "provider_models_cache.json").write_bytes(b"\xff")
        proc, report = self.fx.check()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["agents"]["hermes"]["status"], "DEGRADED")

    def test_non_utf8_process_locale_decodes_cli_output_explicitly(self):
        env = dict(self.fx.env)
        env.update(
            {
                "LC_ALL": "C",
                "LANG": "C",
                "PYTHONUTF8": "0",
                "PYTHONCOERCECLOCALE": "0",
                "EMIT_UTF8_VERSION": "1",
            }
        )
        proc, report = self.fx.check(offline=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("\u00b7", report["agents"]["hermes"]["binary"]["version"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
