"""CLI tests using Click's CliRunner."""

from __future__ import annotations

import stat
from pathlib import Path

import httpx
import pytest
import respx
import yaml
from click.testing import CliRunner

from private_inference_gateway.cli import cli
from private_inference_gateway.config import APIKeyFile
from private_inference_gateway.security.keys import KeyStore

ROOT = Path(__file__).resolve().parents[2]


def test_version_command() -> None:
    result = CliRunner().invoke(cli, ["version"])
    assert result.exit_code == 0
    assert "inference-gateway 0.1.0" in result.output


def test_hash_key_help_documents_tenant_expiry_and_rate_limit() -> None:
    result = CliRunner().invoke(cli, ["hash-key", "--help"])
    assert result.exit_code == 0
    assert "tenant_<lowercase-slug>" in result.output
    assert "2027-01-01T00:00:00Z" in result.output
    assert "Per-key request limit" in result.output


def test_hash_key_invalid_expiry_reports_expected_format() -> None:
    result = CliRunner().invoke(
        cli, ["hash-key", "--expires-at", "next-week"], input="secret\n"
    )
    assert result.exit_code == 1
    assert "ISO 8601" in result.output
    assert "2027-01-01T00:00:00Z" in result.output


def test_hash_key_reads_stdin_and_never_echoes_it() -> None:
    secret = "sk-cli-secret-value"
    result = CliRunner().invoke(
        cli,
        ["hash-key", "--tenant-id", "tenant_test", "--models", "chat"],
        input=f"{secret}\n",
    )
    assert result.exit_code == 0, result.output
    assert secret not in result.output
    document = yaml.safe_load(result.output)
    key_file = APIKeyFile.model_validate(document)
    record = key_file.keys[0]
    assert record.tenant_id == "tenant_test"
    assert record.key_hash.startswith("$argon2id$")
    assert KeyStore([record]).verify(secret).key_id == record.key_id


def test_hash_key_writes_private_file_without_plaintext(tmp_path: Path) -> None:
    secret = "sk-output-secret"
    output = tmp_path / "keys.yaml"
    result = CliRunner().invoke(
        cli,
        ["hash-key", "--tenant-id", "tenant_test", "--output", str(output)],
        input=f"{secret}\n",
    )
    assert result.exit_code == 0, result.output
    assert secret not in result.output
    assert output.exists()
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    text = output.read_text()
    assert secret not in text
    record = APIKeyFile.model_validate(yaml.safe_load(text)).keys[0]
    assert KeyStore([record]).verify(secret)


def test_hash_key_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    output = tmp_path / "keys.yaml"
    output.write_text("existing")
    result = CliRunner().invoke(
        cli,
        ["hash-key", "--tenant-id", "tenant_test", "--output", str(output)],
        input="secret\n",
    )
    assert result.exit_code == 1
    assert "refusing to overwrite" in result.output
    assert output.read_text() == "existing"


def test_hash_key_rejects_invalid_tenant_without_echoing_key() -> None:
    secret = "sk-invalid-tenant_secret"
    result = CliRunner().invoke(
        cli,
        ["hash-key", "--tenant-id", "Tenant_Bad"],
        input=f"{secret}\n",
    )
    assert result.exit_code == 1
    assert secret not in result.output
    assert "tenant_id" in result.output


def test_hash_key_rejects_empty_input() -> None:
    result = CliRunner().invoke(cli, ["hash-key"], input="\n")
    assert result.exit_code == 1
    assert "must not be empty" in result.output


def test_validate_example_config() -> None:
    result = CliRunner().invoke(
        cli, ["validate", "--config", str(ROOT / "examples" / "gateway.yaml")]
    )
    assert result.exit_code == 0, result.output
    assert "Configuration valid" in result.output
    assert "Auth: local" in result.output


def test_validate_json_summary_and_env_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "gateway.yaml"
    config.write_text(
        """
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: env-config
spec:
  auth:
    enabled: false
  models:
    - alias: chat
      upstream: http://primary.test
"""
    )
    monkeypatch.setenv("PAI_CONFIG_FILE", str(config))
    result = CliRunner().invoke(cli, ["validate", "--json"])
    assert result.exit_code == 0, result.output
    import json

    payload = json.loads(result.output)
    assert payload["valid"] is True
    assert payload["models"] == ["chat"]
    assert payload["auth"]["enabled"] is False


def test_validate_reports_bad_config_without_values(tmp_path: Path) -> None:
    config = tmp_path / "gateway.yaml"
    config.write_text(
        """
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: test
spec:
  auth:
    enabled: false
  server:
    mystery_secret: super-secret-value
  models:
    - alias: chat
      upstream: http://primary.test
"""
    )
    result = CliRunner().invoke(cli, ["validate", "--config", str(config)])
    assert result.exit_code == 1
    assert "mystery_secret" in result.output
    assert "super-secret-value" not in result.output


@respx.mock
def test_check_upstreams_json_and_exit_code(tmp_path: Path) -> None:
    config = tmp_path / "gateway.yaml"
    config.write_text(
        """
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: checker
spec:
  auth:
    enabled: false
  routing:
    health_check_timeout_seconds: 1
  models:
    - alias: chat
      upstream: http://primary.test
      health_path: /health
"""
    )
    respx.get("http://primary.test/health").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    result = CliRunner().invoke(
        cli, ["check-upstreams", "--config", str(config), "--json"]
    )
    assert result.exit_code == 0, result.output
    import json

    payload = json.loads(result.output)
    assert payload["ready"] is True
    assert payload["aliases"]["chat"]["healthy_upstreams"] == 1


@respx.mock
def test_check_upstreams_unhealthy_exit_code(tmp_path: Path) -> None:
    config = tmp_path / "gateway.yaml"
    config.write_text(
        """
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: checker
spec:
  auth:
    enabled: false
  routing:
    health_check_timeout_seconds: 1
  models:
    - alias: chat
      upstream: http://primary.test
      health_path: /health
"""
    )
    respx.get("http://primary.test/health").mock(return_value=httpx.Response(503))
    result = CliRunner().invoke(
        cli, ["check-upstreams", "--config", str(config), "--json"]
    )
    assert result.exit_code == 1
    import json

    payload = json.loads(result.output)
    assert payload["ready"] is False