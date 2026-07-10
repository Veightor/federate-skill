#!/usr/bin/env python3
"""Select durable per-agent model settings and maintain their external state."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import selectors
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = ROOT / "profiles" / "model_policy.v1.json"
STATE_SCHEMA = "federate.agent-state.v1"
STATE_VERSION = 1
REPORT_SCHEMA = "federate.agent-selection-report.v1"
AGENTS = ("claude", "codex", "hermes")
EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max", "ultra")
PUBLIC_AVAILABLE_LIMIT = 25
HERMES_CACHE_TTL_SECONDS = 3600


class SelectionError(Exception):
    """A concise, expected CLI error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def emit(payload: dict[str, Any]) -> None:
    print("AGENT_SELECTION " + json.dumps(payload, sort_keys=True, separators=(",", ":")))


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def canonical_fingerprint(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def default_state_path() -> Path:
    explicit = os.environ.get("FEDERATE_STATE_FILE")
    if explicit:
        return Path(explicit).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    xdg_path = Path(state_home).expanduser() if state_home else None
    # The XDG base-directory contract requires absolute values; ignore a
    # malformed relative override instead of writing state into the CWD.
    base = xdg_path if xdg_path is not None and xdg_path.is_absolute() else Path.home() / ".local" / "state"
    return base / "federate" / "agents-v1.json"


def load_policy(path: Path) -> tuple[dict[str, Any], str]:
    try:
        raw = path.read_text(encoding="utf-8")
        policy = json.loads(raw)
    except FileNotFoundError as exc:
        raise SelectionError("MISSING_POLICY", f"missing model policy: {path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SelectionError("INVALID_POLICY", f"invalid model policy {path}: {exc}") from exc
    if not isinstance(policy, dict):
        raise SelectionError("INVALID_POLICY", f"model policy root is not an object: {path}")
    if policy.get("schema") != "federate.model-policy.v1" or policy.get("version") != 1:
        raise SelectionError("INVALID_POLICY", f"unsupported model policy schema/version: {path}")
    agents = policy.get("agents")
    if not isinstance(agents, dict) or any(name not in agents for name in AGENTS):
        raise SelectionError("INVALID_POLICY", f"model policy does not define all agents: {path}")
    for name in AGENTS:
        config = agents[name]
        if not isinstance(config, dict):
            raise SelectionError("INVALID_POLICY", f"invalid {name} policy: {path}")
        command = config.get("command")
        if not isinstance(command, str) or not command.strip():
            raise SelectionError("INVALID_POLICY", f"invalid {name} policy command: {path}")
    claude = agents["claude"]
    selection = claude.get("selection")
    if not isinstance(selection, dict) or any(
        not isinstance(selection.get(key), str) or not selection[key]
        for key in ("model", "effort")
    ):
        raise SelectionError("INVALID_POLICY", f"invalid Claude selection policy: {path}")
    for key in ("legacy_model", "model_minimum_version"):
        if not isinstance(selection.get(key), str) or not selection[key]:
            raise SelectionError("INVALID_POLICY", f"invalid Claude {key}: {path}")
    if numeric_version(selection["model_minimum_version"]) is None:
        raise SelectionError("INVALID_POLICY", f"invalid Claude minimum version: {path}")
    for agent, key in (("claude", "effort_preference"), ("codex", "model_preference"), ("codex", "effort_preference")):
        values = agents[agent].get(key)
        if not isinstance(values, list) or not values or any(
            not isinstance(item, str) or not item for item in values
        ):
            raise SelectionError("INVALID_POLICY", f"invalid {agent} {key}: {path}")
    for agent in AGENTS:
        mode_source = selection if agent == "claude" else agents[agent]
        if mode_source.get("execution_mode", "single_agent") not in {"single_agent", "nested"}:
            raise SelectionError("INVALID_POLICY", f"invalid {agent} execution mode: {path}")
    hermes_ttl = agents["hermes"].get("cache_ttl_seconds", HERMES_CACHE_TTL_SECONDS)
    if type(hermes_ttl) is not int or hermes_ttl <= 0:
        raise SelectionError("INVALID_POLICY", f"invalid Hermes cache TTL: {path}")
    return policy, canonical_fingerprint(policy)


def empty_state() -> dict[str, Any]:
    return {"schema": STATE_SCHEMA, "version": STATE_VERSION, "agents": {}}


def optional_string(value: Any) -> bool:
    return value is None or isinstance(value, str)


def validate_last_successful(agent: str, value: Any) -> str | None:
    if not isinstance(value, dict):
        return f"invalid {agent} last_successful entry"
    allowed = {
        "binary",
        "provider",
        "requested_model",
        "resolved_model",
        "effort",
        "execution_mode",
        "catalog_fingerprint",
        "at",
    }
    if any(key not in allowed for key in value):
        return f"unsupported field in {agent} last_successful"
    if not isinstance(value.get("requested_model"), str) or not value["requested_model"]:
        return f"invalid {agent} requested_model"
    for key in ("provider", "resolved_model", "effort", "catalog_fingerprint"):
        if key in value and not optional_string(value[key]):
            return f"invalid {agent} {key}"
    if "execution_mode" in value:
        mode = value["execution_mode"]
        if not isinstance(mode, str) or mode not in {"single_agent", "nested"}:
            return f"invalid {agent} execution_mode"
    if "at" in value and (not isinstance(value["at"], str) or not value["at"]):
        return f"invalid {agent} last_successful timestamp"
    if "binary" in value:
        binary = value["binary"]
        if not isinstance(binary, dict):
            return f"invalid {agent} binary"
        binary_allowed = {"command", "path", "version", "opaque_override"}
        if any(key not in binary_allowed for key in binary):
            return f"unsupported field in {agent} binary"
        for key in ("command", "path", "version"):
            if key in binary and not optional_string(binary[key]):
                return f"invalid {agent} binary {key}"
        if "opaque_override" in binary and not isinstance(binary["opaque_override"], bool):
            return f"invalid {agent} binary opaque_override"
    return None


def validate_catalog_ack(agent: str, value: Any) -> str | None:
    if not isinstance(value, dict):
        return f"invalid {agent} catalog_ack entry"
    allowed = {"fingerprint", "policy_revision", "decision", "at"}
    if any(key not in allowed for key in value):
        return f"unsupported field in {agent} catalog_ack"
    for key in ("fingerprint", "policy_revision", "at"):
        if not isinstance(value.get(key), str) or not value[key]:
            return f"invalid {agent} catalog_ack {key}"
    decision = value.get("decision")
    if not isinstance(decision, str) or decision not in {"accepted", "declined"}:
        return f"invalid {agent} catalog_ack decision"
    return None


def read_state(path: Path) -> tuple[str, dict[str, Any] | None, str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "MISSING", None, None
    except UnicodeError as exc:
        return "CORRUPT", None, f"invalid UTF-8: {exc}"
    except OSError as exc:
        return "CORRUPT", None, str(exc)
    try:
        state = json.loads(text)
    except json.JSONDecodeError as exc:
        return "CORRUPT", None, f"invalid JSON: {exc}"
    if not isinstance(state, dict):
        return "CORRUPT", None, "state root is not an object"

    schema = state.get("schema")
    version = state.get("version")
    schema_match = re.fullmatch(r"federate\.agent-state\.v([0-9]+)", schema) if isinstance(schema, str) else None
    schema_digits = (schema_match.group(1).lstrip("0") or "0") if schema_match else "0"
    current_digits = str(STATE_VERSION)
    future_schema = len(schema_digits) > len(current_digits) or (
        len(schema_digits) == len(current_digits) and schema_digits > current_digits
    )
    if future_schema or (type(version) is int and version > STATE_VERSION):
        return "FUTURE_SCHEMA", None, f"unsupported future state schema/version: {schema!r}/{version!r}"
    if schema != STATE_SCHEMA or type(version) is not int or version != STATE_VERSION:
        return "CORRUPT", None, f"unsupported state schema/version: {schema!r}/{version!r}"
    if any(key not in {"schema", "version", "agents"} for key in state):
        return "CORRUPT", None, "unsupported top-level state field"
    if not isinstance(state.get("agents"), dict):
        return "CORRUPT", None, "state agents is not an object"
    for agent, record in state["agents"].items():
        if agent not in AGENTS or not isinstance(record, dict):
            return "CORRUPT", None, f"invalid agent state entry: {agent!r}"
        if any(key not in {"last_successful", "catalog_ack"} for key in record):
            return "CORRUPT", None, f"unsupported field in {agent} state"
        if "last_successful" in record and (detail := validate_last_successful(agent, record["last_successful"])):
            return "CORRUPT", None, detail
        if "catalog_ack" in record and (detail := validate_catalog_ack(agent, record["catalog_ack"])):
            return "CORRUPT", None, detail
    return "VALID", state, None


def update_state(path: Path, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Serialize state writers through a sidecar lock and atomically replace the file."""

    parent = path.parent
    try:
        parent.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        # FEDERATE_STATE_FILE may deliberately point into an existing directory.
        # Do not change that directory's permissions as a side effect.
        pass
    lock_path = parent / (path.name + ".lock")
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(lock_fd, 0o600)
        with os.fdopen(lock_fd, "r+", encoding="utf-8", closefd=False) as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            status, existing, detail = read_state(path)
            if status in {"CORRUPT", "FUTURE_SCHEMA"}:
                raise SelectionError(status, f"refusing to overwrite {status.lower()} state: {detail}")
            state = existing if status == "VALID" and existing is not None else empty_state()
            mutator(state)
            encoded = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
            fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=parent)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb", closefd=False) as tmp:
                    tmp.write(encoded)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.close(fd)
                fd = -1
                os.replace(tmp_name, path)
                os.chmod(path, 0o600)
                dir_fd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            finally:
                if fd >= 0:
                    os.close(fd)
                try:
                    os.unlink(tmp_name)
                except FileNotFoundError:
                    pass
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            return state
    finally:
        os.close(lock_fd)


def run_version(binary: str, timeout: float) -> str | None:
    try:
        proc = subprocess.run(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = next((line.strip() for line in proc.stdout.splitlines() if line.strip()), "")
    return line[:200] or None


def run_help(binary: str, timeout: float) -> str | None:
    try:
        proc = subprocess.run(
            [binary, "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout[:100_000] if proc.returncode == 0 and proc.stdout else None


def numeric_version(value: str | None) -> tuple[int, int, int] | None:
    if not value:
        return None
    match = re.search(r"(?<![0-9])([0-9]+)\.([0-9]+)\.([0-9]+)(?![0-9])", value)
    return tuple(int(part) for part in match.groups()) if match else None


def binary_info(command: str, timeout: float) -> dict[str, Any]:
    path = shutil.which(command)
    return {
        "command": command,
        "path": str(Path(path).resolve()) if path else None,
        "version": run_version(path, timeout) if path else None,
    }


def effort_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, dict):
        for key in ("effort", "reasoningEffort", "reasoning_effort", "level", "name"):
            item = value.get(key)
            if isinstance(item, str):
                return item.lower()
    return None


def model_id(value: dict[str, Any]) -> str | None:
    for key in ("id", "slug", "model", "name"):
        item = value.get(key)
        if isinstance(item, str) and item:
            return item
    return None


def normalize_codex_models(raw_models: list[Any]) -> list[dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    for raw in raw_models:
        if not isinstance(raw, dict):
            continue
        ident = model_id(raw)
        if (
            not ident
            or raw.get("hidden") is True
            or raw.get("visibility") == "hide"
            or raw.get("supported_in_api") is False
        ):
            continue
        effort_raw: Any = []
        for key in (
            "supportedReasoningLevels",
            "supported_reasoning_levels",
            "supportedReasoningEfforts",
            "supported_reasoning_efforts",
            "reasoningEfforts",
        ):
            if key in raw:
                effort_raw = raw[key]
                break
        if isinstance(effort_raw, dict):
            effort_raw = list(effort_raw)
        efforts = sorted(
            {item for entry in effort_raw if (item := effort_value(entry))},
            key=lambda item: (EFFORT_ORDER.index(item) if item in EFFORT_ORDER else len(EFFORT_ORDER), item),
        ) if isinstance(effort_raw, list) else []
        upgrade = raw.get("upgrade")
        if isinstance(upgrade, dict):
            upgrade = model_id(upgrade)
        if not isinstance(upgrade, str):
            upgrade = None
        normalized[ident] = {
            "id": ident,
            "efforts": efforts,
            "upgrade": upgrade,
            "is_default": bool(raw.get("isDefault", raw.get("is_default", False))),
        }
    return [normalized[key] for key in sorted(normalized)]


def extract_model_list(result: Any) -> list[Any]:
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        for key in ("data", "models", "items"):
            value = result.get(key)
            if isinstance(value, list):
                return value
    raise SelectionError("DISCOVERY_FAILED", "Codex model/list returned no model array")


def codex_app_server_models(binary: str, timeout: float) -> list[dict[str, Any]]:
    """Perform the documented interactive initialize + model/list handshake."""

    try:
        proc = subprocess.Popen(
            [binary, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise SelectionError("DISCOVERY_FAILED", f"could not start Codex app-server: {exc}") from exc
    deadline = time.monotonic() + timeout
    selector = selectors.DefaultSelector()
    buffer = b""
    try:
        assert proc.stdin is not None and proc.stdout is not None
        os.set_blocking(proc.stdout.fileno(), False)
        selector.register(proc.stdout, selectors.EVENT_READ)

        def send(message: dict[str, Any]) -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")
                proc.stdin.flush()
            except OSError as exc:
                raise SelectionError(
                    "DISCOVERY_FAILED", f"Codex app-server input failed: {exc}"
                ) from exc

        def response(wanted_id: int) -> Any:
            nonlocal buffer
            while time.monotonic() < deadline:
                wait = max(0.0, deadline - time.monotonic())
                try:
                    events = selector.select(wait)
                except OSError as exc:
                    raise SelectionError(
                        "DISCOVERY_FAILED", f"Codex app-server output failed: {exc}"
                    ) from exc
                if not events:
                    break
                try:
                    chunk = os.read(proc.stdout.fileno(), 65536)
                except OSError as exc:
                    raise SelectionError(
                        "DISCOVERY_FAILED", f"Codex app-server output failed: {exc}"
                    ) from exc
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    try:
                        message = json.loads(line)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(message, dict):
                        continue
                    if message.get("id") == wanted_id:
                        if message.get("error") is not None:
                            raise SelectionError(
                                "DISCOVERY_FAILED", f"Codex app-server error: {message['error']}"
                            )
                        return message.get("result")
            raise SelectionError("DISCOVERY_FAILED", "Codex app-server model/list timed out")

        send(
            {
                "method": "initialize",
                "id": 0,
                "params": {
                    "clientInfo": {"name": "federate", "title": "Federate", "version": "1"},
                },
            }
        )
        response(0)
        send({"method": "initialized", "params": {}})
        send({"method": "model/list", "id": 1, "params": {}})
        result = response(1)
        return normalize_codex_models(extract_model_list(result))
    finally:
        selector.close()
        if proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def parse_debug_models(stdout: str) -> list[dict[str, Any]]:
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError as original_exc:
        decoder = json.JSONDecoder()
        value = None
        for index, character in enumerate(stdout):
            if character not in "{[":
                continue
            try:
                value, _end = decoder.raw_decode(stdout[index:])
                break
            except json.JSONDecodeError:
                continue
        if value is None:
            raise SelectionError(
                "DISCOVERY_FAILED", f"Codex debug models returned invalid JSON: {original_exc}"
            ) from original_exc
    return normalize_codex_models(extract_model_list(value))


def codex_debug_models(binary: str, timeout: float, bundled: bool) -> list[dict[str, Any]]:
    command = [binary, "debug", "models"] + (["--bundled"] if bundled else [])
    try:
        proc = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SelectionError("DISCOVERY_FAILED", f"Codex debug models failed: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip().splitlines()[-1][:200] if proc.stderr.strip() else f"exit {proc.returncode}"
        raise SelectionError("DISCOVERY_FAILED", f"Codex debug models failed: {detail}")
    return parse_debug_models(proc.stdout)


def codex_recommendation(models: list[dict[str, Any]], policy: dict[str, Any]) -> dict[str, Any]:
    by_id = {model["id"]: model for model in models}
    chosen = next((model for model in policy.get("model_preference", []) if model in by_id), None)
    if chosen is None:
        return {
            "provider": "openai",
            "requested_model": None,
            "resolved_model": None,
            "effort": None,
            "execution_mode": policy.get("execution_mode", "single_agent"),
        }
    supported = set(by_id[chosen]["efforts"])
    effort = next((item for item in policy.get("effort_preference", []) if item in supported), None)
    return {
        "provider": "openai",
        "requested_model": chosen,
        "resolved_model": chosen,
        "effort": effort,
        "execution_mode": policy.get("execution_mode", "single_agent"),
    }


def discover_codex(binary: dict[str, Any], policy: dict[str, Any], offline: bool, timeout: float) -> dict[str, Any]:
    if binary["path"] is None:
        return {"binary": binary, "available": [], "fingerprint": None, "error": "binary not found"}
    errors: list[str] = []
    models: list[dict[str, Any]] = []
    source = "bundled"
    degraded = False
    authoritative = False
    if not offline:
        try:
            models = codex_app_server_models(binary["path"], timeout)
            source = "app-server"
            authoritative = True
        except SelectionError as exc:
            errors.append(str(exc))
            try:
                models = codex_debug_models(binary["path"], timeout, bundled=False)
                source = "debug"
                authoritative = True
            except SelectionError as debug_exc:
                errors.append(str(debug_exc))
                try:
                    models = codex_debug_models(binary["path"], timeout, bundled=True)
                    source = "bundled"
                    degraded = True
                except SelectionError as bundled_exc:
                    errors.append(str(bundled_exc))
    else:
        try:
            models = codex_debug_models(binary["path"], timeout, bundled=True)
            degraded = True
        except SelectionError as exc:
            errors.append(str(exc))
    catalog_value = [
        {
            "id": item["id"],
            "efforts": item["efforts"],
            "upgrade": item["upgrade"],
            "is_default": item["is_default"],
        }
        for item in models
    ]
    return {
        "binary": binary,
        "available": models,
        "fingerprint": canonical_fingerprint(catalog_value) if models else None,
        "source": source,
        "freshness": "offline" if offline else ("degraded" if degraded else "live"),
        "authoritative": authoritative,
        "degraded": degraded or not authoritative,
        "error": "; ".join(errors)[-500:] if not models and errors else None,
        "recommendation": codex_recommendation(models, policy),
    }


def unquote_yaml_scalar(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    if value.startswith("'"):
        output: list[str] = []
        index = 1
        while index < len(value):
            if value[index] == "'":
                if index + 1 < len(value) and value[index + 1] == "'":
                    output.append("'")
                    index += 2
                    continue
                remainder = value[index + 1 :].strip()
                return "".join(output) if not remainder or remainder.startswith("#") else None
            output.append(value[index])
            index += 1
        return None
    if value.startswith('"'):
        escaped = False
        for index in range(1, len(value)):
            character = value[index]
            if escaped:
                escaped = False
                continue
            if character == "\\":
                escaped = True
                continue
            if character == '"':
                remainder = value[index + 1 :].strip()
                if remainder and not remainder.startswith("#"):
                    return None
                try:
                    decoded = json.loads(value[: index + 1])
                except json.JSONDecodeError:
                    return None
                return decoded if isinstance(decoded, str) else None
        return None
    value = re.sub(r"\s+#.*$", "", value).rstrip()
    if not value or value in {"null", "~"}:
        return None
    return value


def hermes_config(home: Path) -> dict[str, Any]:
    """Read only the small, stable model/agent scalar subset without loading YAML secrets."""

    path = Path(os.environ.get("HERMES_CONFIG_FILE", home / "config.yaml")).expanduser()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return {"path": str(path), "provider": None, "model": None, "observed_effort": None}
    section: str | None = None
    values: dict[str, Any] = {"path": str(path), "provider": None, "model": None, "observed_effort": None}
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        match = re.match(r"^\s*([A-Za-z0-9_-]+):(?:\s*(.*))?$", line)
        if not match:
            continue
        key, raw = match.group(1), (match.group(2) or "")
        if indent == 0:
            section = key if not raw.strip() else None
            if key == "model" and raw.strip():
                values["model"] = unquote_yaml_scalar(raw)
            continue
        if section == "model":
            if key in {"default", "name"}:
                values["model"] = unquote_yaml_scalar(raw)
            elif key == "provider":
                values["provider"] = unquote_yaml_scalar(raw)
        elif section == "agent" and key == "reasoning_effort":
            values["observed_effort"] = unquote_yaml_scalar(raw)
    return values


def hermes_catalog(
    home: Path, provider: str | None, configured_model: str | None, cache_ttl_seconds: int
) -> tuple[list[str], str | None, str, float | None, bool]:
    """Read Hermes's CLI-owned cache without treating it as a live entitlement check.

    Hermes binds these entries to a credential fingerprint and expires them after
    one hour. Federate deliberately does not read credentials to recompute that
    fingerprint, so even a fresh entry remains observational rather than
    authoritative.
    """

    cache_path = Path(os.environ.get("HERMES_MODEL_CACHE", home / "provider_models_cache.json")).expanduser()
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return [], None, "unverified", None, False
    if not isinstance(cache, dict) or not provider:
        return [], None, "unverified", None, False
    candidates = [provider]
    if provider.startswith("custom:"):
        candidates.append(provider.split(":", 1)[1])
    entry = next((cache.get(key) for key in candidates if isinstance(cache.get(key), dict)), None)
    if entry is None:
        return [], None, "unverified", None, False
    raw_models = entry.get("models", [])
    models: list[str] = []
    if isinstance(raw_models, list):
        for item in raw_models:
            if isinstance(item, str):
                models.append(item)
            elif isinstance(item, dict) and model_id(item):
                models.append(model_id(item) or "")
    models = sorted(set(models))
    cached_at = entry.get("at")
    binding = entry.get("fp")
    if isinstance(cached_at, bool) or not isinstance(cached_at, (int, float)):
        age = None
    else:
        age = time.time() - float(cached_at)
    binding_present = isinstance(binding, str) and bool(binding)
    fresh = bool(
        models
        and binding_present
        and age is not None
        and -300 <= age < cache_ttl_seconds
    )
    if not fresh:
        return models, None, "stale_cache", max(0.0, age) if age is not None else None, binding_present
    value = {
        "provider": provider,
        "configured_model": configured_model,
        "models": models,
        "credential_binding": binding,
    }
    return models, canonical_fingerprint(value), "fresh_cache", max(0.0, age), True


def discover_hermes(binary: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")).expanduser()
    config = hermes_config(home)
    cache_ttl_seconds = policy.get("cache_ttl_seconds", HERMES_CACHE_TTL_SECONDS)
    if type(cache_ttl_seconds) is not int or cache_ttl_seconds <= 0:
        cache_ttl_seconds = HERMES_CACHE_TTL_SECONDS
    models, fingerprint, freshness, cache_age, binding_present = hermes_catalog(
        home, config["provider"], config["model"], cache_ttl_seconds
    )
    configured_model_observed = bool(config["model"] and config["model"] in models)
    recommendation = {
        "provider": config["provider"],
        "requested_model": config["model"],
        "resolved_model": config["model"],
        "effort": None,
        "execution_mode": policy.get("execution_mode", "single_agent"),
    }
    return {
        "binary": binary,
        "available": [{"id": item, "provider": config["provider"]} for item in models],
        "fingerprint": fingerprint,
        "source": "config+cli-cache",
        "freshness": freshness,
        "authoritative": False,
        "degraded": freshness != "fresh_cache" or not configured_model_observed,
        "cache_age_seconds": round(cache_age, 3) if cache_age is not None else None,
        "cache_ttl_seconds": cache_ttl_seconds,
        "cache_binding_present": binding_present,
        "cache_binding_verified": False,
        "configured_model_observed": configured_model_observed,
        "live_probe": False,
        "observed_effort": config["observed_effort"],
        "effort_mode": "observational",
        "recommendation": recommendation,
    }


def discover_claude(binary: dict[str, Any], policy: dict[str, Any], timeout: float) -> dict[str, Any]:
    selection = policy["selection"]
    help_text = run_help(binary["path"], timeout) if binary["path"] else None
    model_flag = bool(help_text and "--model" in help_text)
    effort_flag = bool(help_text and "--effort" in help_text)
    effort_match = re.search(r"--effort\b.{0,300}?\(([^()]*)\)", help_text or "", re.DOTALL)
    advertised_efforts = (
        [item for item in EFFORT_ORDER if re.search(rf"\b{re.escape(item)}\b", effort_match.group(1))]
        if effort_match
        else []
    )
    installed_version = numeric_version(binary.get("version"))
    minimum_version = numeric_version(selection.get("model_minimum_version"))
    help_supports_best = bool(help_text and re.search(r"--model\b.{0,300}?\bbest\b", help_text, re.DOTALL))
    best_supported = bool(
        model_flag
        and (
            help_supports_best
            or (
                installed_version is not None
                and minimum_version is not None
                and installed_version >= minimum_version
            )
        )
    )
    legacy_model = selection.get("legacy_model")
    legacy_supported = bool(
        model_flag
        and isinstance(legacy_model, str)
        and legacy_model
        and help_text
        and re.search(rf"\b{re.escape(legacy_model)}\b", help_text)
    )
    model = selection["model"] if best_supported else (legacy_model if legacy_supported else None)
    effort = next(
        (item for item in policy.get("effort_preference", []) if item in advertised_efforts),
        None,
    )
    capability_warning = None
    if binary["path"] and model is None:
        capability_warning = "Claude CLI does not advertise a policy-supported model alias"
    elif binary["path"] and (not effort_flag or effort is None):
        capability_warning = "Claude CLI does not advertise a supported effort level"
    recommendation = {
        "provider": "anthropic",
        "requested_model": model,
        "resolved_model": None,
        "effort": effort,
        "execution_mode": selection.get("execution_mode", "single_agent"),
    }
    catalog = [{"id": model, "efforts": advertised_efforts}] if model else []
    return {
        "binary": binary,
        "available": catalog,
        "fingerprint": canonical_fingerprint(catalog),
        "source": "help+policy-alias",
        "freshness": "local-capability+account-resolved-at-launch",
        "capabilities": {
            "model_flag": model_flag,
            "effort_flag": effort_flag,
            "advertised_efforts": advertised_efforts,
            "best_alias": best_supported,
            "legacy_alias": legacy_supported,
        },
        "capability_warning": capability_warning,
        "recognized_aliases": [selection["model"], legacy_model],
        "degraded": bool(binary["path"] and model is None),
        "recommendation": recommendation,
        "paid_probe": False,
    }


def state_selection(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    model = record.get("requested_model", record.get("model"))
    if model is None:
        return None
    return {
        "provider": record.get("provider"),
        "requested_model": model,
        "resolved_model": record.get("resolved_model"),
        "effort": record.get("effort"),
        "execution_mode": record.get("execution_mode", "single_agent"),
    }


def same_selection(agent: str, first: dict[str, Any] | None, second: dict[str, Any] | None) -> bool:
    if first is None or second is None:
        return first is second
    keys = ["requested_model", "effort", "execution_mode"]
    if agent == "hermes":
        keys.append("provider")
    return all(first.get(key) == second.get(key) for key in keys)


def selection_valid(agent: str, selection: dict[str, Any], discovery: dict[str, Any]) -> bool | None:
    model = selection.get("requested_model")
    if agent == "claude":
        if model not in discovery.get("recognized_aliases", []):
            return None
        return model in {item["id"] for item in discovery.get("available", [])}
    if agent in {"codex", "hermes"} and not discovery.get("authoritative"):
        return None
    available = {item["id"]: item for item in discovery.get("available", [])}
    if model not in available:
        return False
    if agent == "codex" and selection.get("effort"):
        efforts = set(available[model].get("efforts", []))
        if efforts and selection["effort"] not in efforts:
            return False
    return True


def structured_override(agent: str, base_selection: dict[str, Any] | None) -> dict[str, Any] | None:
    prefix = "FED_" + agent.upper()
    keys = {
        "requested_model": prefix + "_MODEL",
        "effort": prefix + "_EFFORT",
        "provider": prefix + "_PROVIDER",
    }
    if agent == "claude":
        keys.pop("provider")
    if agent == "codex":
        keys.pop("provider")
    if agent == "hermes":
        keys.pop("effort")
    if not any(os.environ.get(key) for key in keys.values()):
        return None
    value = dict(
        base_selection
        or {
            "provider": None,
            "requested_model": None,
            "resolved_model": None,
            "effort": None,
            "execution_mode": "single_agent",
        }
    )
    for field, env_name in keys.items():
        if os.environ.get(env_name):
            value[field] = os.environ[env_name]
    effort_env = keys.get("effort")
    if agent == "codex" and effort_env and os.environ.get(effort_env):
        value["execution_mode"] = "nested" if os.environ[effort_env] == "ultra" else "single_agent"
    model_env = keys.get("requested_model")
    provider_env = keys.get("provider")
    if agent == "hermes" and provider_env and os.environ.get(provider_env) and not os.environ.get(model_env or ""):
        # Hermes model identity is provider-scoped. Do not carry a model across
        # an explicit provider change unless the caller supplies both.
        value["requested_model"] = None
        value["resolved_model"] = None
    if model_env and os.environ.get(model_env):
        value["resolved_model"] = os.environ[model_env]
        effort_env = keys.get("effort")
        if effort_env and not os.environ.get(effort_env):
            # Effort support belongs to the model. Never carry a remembered
            # level onto a different explicit model without its own override.
            value["effort"] = None
            if agent == "codex":
                value["execution_mode"] = "single_agent"
    return value


def public_discovery(discovery: dict[str, Any]) -> dict[str, Any]:
    available = discovery.get("available", [])
    result = {
        key: discovery.get(key)
        for key in (
            "binary",
            "source",
            "freshness",
            "fingerprint",
            "observed_effort",
            "effort_mode",
            "authoritative",
            "cache_age_seconds",
            "cache_ttl_seconds",
            "cache_binding_present",
            "cache_binding_verified",
            "configured_model_observed",
            "live_probe",
            "capabilities",
            "capability_warning",
            "paid_probe",
            "error",
        )
        if key in discovery
    }
    result.update(
        {
            "available": available[:PUBLIC_AVAILABLE_LIMIT],
            "available_count": len(available),
            "available_truncated": len(available) > PUBLIC_AVAILABLE_LIMIT,
        }
    )
    return result


def public_last_successful(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    result = {
        key: record.get(key)
        for key in (
            "provider",
            "requested_model",
            "resolved_model",
            "effort",
            "execution_mode",
            "catalog_fingerprint",
            "at",
        )
        if key in record
    }
    binary = record.get("binary")
    if isinstance(binary, dict):
        result["binary"] = {
            key: binary.get(key)
            for key in ("command", "path", "version", "opaque_override")
            if key in binary
        }
    return result


def evaluate_agent(
    agent: str,
    discovery: dict[str, Any],
    state_status: str,
    state: dict[str, Any] | None,
    policy_revision: str,
) -> dict[str, Any]:
    record = (state or {}).get("agents", {}).get(agent, {})
    remembered_record = record.get("last_successful") if isinstance(record, dict) else None
    remembered = state_selection(remembered_record)
    ack = record.get("catalog_ack") if isinstance(record, dict) else None
    recommendation = discovery.get("recommendation")
    result = public_discovery(discovery)
    result.update(
        {
            "current": remembered,
            "last_successful": public_last_successful(remembered_record),
            "recommended": recommendation,
        }
    )

    command_override = f"FED_{agent.upper()}_CMD"
    if os.environ.get(command_override):
        result.update({"status": "OVERRIDDEN", "reason": "opaque_command", "selected": remembered})
        return result
    if discovery["binary"]["path"] is None:
        result.update({"status": "MISSING_BINARY", "reason": "binary_not_found", "selected": remembered or recommendation})
        return result
    override_base = remembered or (recommendation if agent == "hermes" else None)
    override = structured_override(agent, override_base)
    if override is not None:
        result.update({"status": "OVERRIDDEN", "reason": "structured_selection", "selected": override})
        return result
    if state_status in {"CORRUPT", "FUTURE_SCHEMA"}:
        result.update({"status": "DEGRADED", "reason": state_status.lower(), "selected": recommendation})
        return result
    if discovery.get("error") or discovery.get("degraded"):
        reason = "catalog_discovery_failed" if discovery.get("error") else "catalog_non_authoritative"
        result.update({"status": "DEGRADED", "reason": reason, "selected": remembered})
        return result
    if remembered is None:
        result.update({"status": "FIRST_RUN", "reason": "no_last_successful", "selected": recommendation})
        return result

    valid = selection_valid(agent, remembered, discovery)
    if valid is False:
        result.update({"status": "SELECTION_INVALID", "reason": "remembered_selection_unavailable", "selected": recommendation})
        return result

    fingerprint = discovery.get("fingerprint")
    ack_matches = bool(
        fingerprint
        and isinstance(ack, dict)
        and ack.get("fingerprint") == fingerprint
        and ack.get("policy_revision") == policy_revision
    )
    # Hermes config/cache metadata can establish identity and catalog change,
    # but not that one model is a policy-certified intelligence upgrade.
    improvement = (
        agent != "hermes"
        and recommendation is not None
        and not same_selection(agent, remembered, recommendation)
    )
    if improvement and not ack_matches:
        result.update({"status": "UPGRADE_AVAILABLE", "reason": "policy_preferred_selection", "selected": remembered})
        return result
    baseline = remembered_record.get("catalog_fingerprint") if isinstance(remembered_record, dict) else None
    catalog_changed = bool(fingerprint and fingerprint != baseline and not ack_matches)
    if catalog_changed:
        result.update({"status": "CATALOG_CHANGED", "reason": "unacknowledged_catalog", "selected": remembered})
        return result
    if improvement and ack_matches and ack.get("decision") == "accepted":
        selected = recommendation
        reason = "accepted_selection_pending_success"
    else:
        selected = remembered
        reason = "last_successful"
    result.update({"status": "CURRENT", "reason": reason, "selected": selected})
    return result


def run_check(args: argparse.Namespace, policy: dict[str, Any], policy_revision: str) -> int:
    state_path = Path(args.state).expanduser()
    state_status, state, state_detail = read_state(state_path)
    timeout = max(0.1, args.timeout)
    discoveries: dict[str, dict[str, Any]] = {}
    for agent in AGENTS:
        agent_policy = policy["agents"][agent]
        if os.environ.get(f"FED_{agent.upper()}_CMD"):
            discoveries[agent] = {
                "binary": {"command": None, "path": None, "version": None},
                "available": [],
                "fingerprint": None,
                "recommendation": None,
            }
            continue
        binary = binary_info(agent_policy["command"], timeout)
        if agent == "claude":
            discoveries[agent] = discover_claude(binary, agent_policy, timeout)
        elif agent == "codex":
            discoveries[agent] = discover_codex(binary, agent_policy, args.offline, timeout)
        else:
            discoveries[agent] = discover_hermes(binary, agent_policy)
    report = {
        "schema": REPORT_SCHEMA,
        "command": "check",
        "ok": True,
        "offline": bool(args.offline),
        "policy_revision": policy_revision,
        "state": {"path": str(state_path), "status": state_status, "detail": state_detail},
        "agents": {
            agent: evaluate_agent(agent, discoveries[agent], state_status, state, policy_revision)
            for agent in AGENTS
        },
    }
    emit(report)
    return 0


def validate_argument(name: str, value: str | None, *, required: bool = False, limit: int = 512) -> None:
    if value is None:
        if required:
            raise SelectionError("INVALID_ARGUMENT", f"{name} is required")
        return
    if not value.strip():
        raise SelectionError("INVALID_ARGUMENT", f"{name} must not be empty")
    if len(value) > limit or any(ord(character) < 32 for character in value):
        raise SelectionError("INVALID_ARGUMENT", f"{name} contains invalid characters or is too long")


def record_provider(agent: str, explicit: str | None) -> str | None:
    if explicit is not None:
        return explicit
    if agent == "claude":
        return "anthropic"
    if agent == "codex":
        return "openai"
    if os.environ.get("FED_HERMES_PROVIDER"):
        return os.environ["FED_HERMES_PROVIDER"]
    home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")).expanduser()
    return hermes_config(home)["provider"]


def record_binary(agent: str, command: str, timeout: float) -> dict[str, Any]:
    override_name = f"FED_{agent.upper()}_CMD"
    override = os.environ.get(override_name)
    if override:
        return {
            "command": f"{override_name} (opaque override)",
            "path": None,
            "version": None,
            "opaque_override": True,
        }
    return binary_info(command, timeout)


def run_ack(args: argparse.Namespace, policy_revision: str) -> int:
    state_path = Path(args.state).expanduser()
    validate_argument("fingerprint", args.fingerprint, required=True, limit=256)
    ack = {
        "fingerprint": args.fingerprint,
        "policy_revision": policy_revision,
        "decision": args.decision,
        "at": utc_now(),
    }

    def mutate(state: dict[str, Any]) -> None:
        state["agents"].setdefault(args.agent, {})["catalog_ack"] = ack

    update_state(state_path, mutate)
    emit(
        {
            "schema": REPORT_SCHEMA,
            "command": "ack-catalog",
            "ok": True,
            "state_path": str(state_path),
            "agent": args.agent,
            "catalog_ack": ack,
        }
    )
    return 0


def run_record(args: argparse.Namespace, policy: dict[str, Any]) -> int:
    state_path = Path(args.state).expanduser()
    agent_policy = policy["agents"][args.agent]
    validate_argument("requested-model", args.requested_model, required=True)
    validate_argument("resolved-model", args.resolved_model)
    validate_argument("provider", args.provider, limit=256)
    validate_argument("effort", args.effort, limit=64)
    validate_argument("catalog-fingerprint", args.catalog_fingerprint, limit=256)
    provider = record_provider(args.agent, args.provider)
    validate_argument("inferred provider", provider, limit=256)
    binary = record_binary(args.agent, agent_policy["command"], max(0.1, args.timeout))
    execution_mode = args.execution_mode or (
        "nested" if args.agent == "codex" and args.effort == "ultra" else "single_agent"
    )
    successful = {
        "binary": binary,
        "provider": provider,
        "requested_model": args.requested_model,
        "resolved_model": args.resolved_model or args.requested_model,
        "effort": args.effort,
        "execution_mode": execution_mode,
        "catalog_fingerprint": args.catalog_fingerprint,
        "at": utc_now(),
    }

    def mutate(state: dict[str, Any]) -> None:
        record = state["agents"].setdefault(args.agent, {})
        previous = state_selection(record.get("last_successful"))
        acknowledgment = record.get("catalog_ack")
        record["last_successful"] = successful
        keep_acknowledgment = bool(
            isinstance(acknowledgment, dict)
            and args.catalog_fingerprint
            and acknowledgment.get("fingerprint") == args.catalog_fingerprint
            and same_selection(args.agent, previous, state_selection(successful))
        )
        if not keep_acknowledgment:
            record.pop("catalog_ack", None)

    update_state(state_path, mutate)
    emit(
        {
            "schema": REPORT_SCHEMA,
            "command": "record-success",
            "ok": True,
            "state_path": str(state_path),
            "agent": args.agent,
            "last_successful": successful,
        }
    )
    return 0


def add_common_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default = argparse.SUPPRESS if suppress_defaults else str(default_state_path())
    parser.add_argument("--state", default=default, help="external Federate agent state path")
    default = argparse.SUPPRESS if suppress_defaults else str(DEFAULT_POLICY)
    parser.add_argument("--policy", default=default, help="versioned model policy path")
    default = argparse.SUPPRESS if suppress_defaults else 3.0
    parser.add_argument("--timeout", type=float, default=default, help="per-discovery timeout in seconds")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    add_common_options(parser)
    subparsers = parser.add_subparsers(dest="command")

    check_parser = subparsers.add_parser("check", help="read state and discover selections without writing")
    add_common_options(check_parser, suppress_defaults=True)
    check_parser.add_argument("--offline", action="store_true", help="use only bundled/local model catalogs")

    ack_parser = subparsers.add_parser("ack-catalog", help="remember an operator catalog decision")
    add_common_options(ack_parser, suppress_defaults=True)
    ack_parser.add_argument("--agent", choices=AGENTS, required=True)
    ack_parser.add_argument("--fingerprint", required=True)
    ack_parser.add_argument("--decision", choices=("accepted", "declined"), required=True)

    record_parser = subparsers.add_parser("record-success", help="record a nonce-verified peer launch")
    add_common_options(record_parser, suppress_defaults=True)
    record_parser.add_argument("--agent", choices=AGENTS, required=True)
    record_parser.add_argument("--provider")
    record_parser.add_argument("--requested-model", required=True)
    record_parser.add_argument("--resolved-model")
    record_parser.add_argument("--effort")
    record_parser.add_argument("--execution-mode", choices=("single_agent", "nested"))
    record_parser.add_argument("--catalog-fingerprint")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    commands = {"check", "ack-catalog", "record-success"}
    if not any(item in commands for item in raw_argv) and not any(item in {"-h", "--help"} for item in raw_argv):
        raw_argv.insert(0, "check")
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if args.command is None:
        args.command = "check"
    if not hasattr(args, "offline"):
        args.offline = False
    try:
        policy, policy_revision = load_policy(Path(args.policy).expanduser())
        if args.command == "check":
            return run_check(args, policy, policy_revision)
        if args.command == "ack-catalog":
            return run_ack(args, policy_revision)
        return run_record(args, policy)
    except SelectionError as exc:
        emit(
            {
                "schema": REPORT_SCHEMA,
                "command": args.command,
                "ok": False,
                "error": {"code": exc.code, "message": str(exc)},
            }
        )
        return 2
    except OSError as exc:
        emit(
            {
                "schema": REPORT_SCHEMA,
                "command": args.command,
                "ok": False,
                "error": {"code": "IO_ERROR", "message": str(exc)[:500]},
            }
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
