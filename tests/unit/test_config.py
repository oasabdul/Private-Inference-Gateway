"""Configuration parsing, interpolation, and schema tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from private_inference_gateway.config import (
    ConfigError,
    GatewayConfig,
    load_gateway_config,
    load_key_file,
    load_keys_for_config,
)
from tests.helpers import hash_token, make_key, write_keys


def _document(
    *,
    upstream: str = "http://127.0.0.1:8000",
    keys_file: str | None = None,
    extra_spec: dict | None = None,
) -> dict:
    spec = {
        "auth": {
            "enabled": keys_file is not None,
            "mode": "local",
            "keys_file": keys_file,
        },
        "models": [
            {
                "alias": "chat",
                "backend": "openai",
                "upstream": upstream,
                "health_path": "/health",
            }
        ],
    }
    if extra_spec:
        spec.update(extra_spec)
    return {
        "apiVersion": "pai/v1",
        "kind": "GatewayConfig",
        "metadata": {"name": "test"},
        "spec": spec,
    }


def _write(path: Path, document: object) -> Path:
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    return path


def test_loads_minimal_config_and_normalizes_url(tmp_path: Path) -> None:
    path = _write(tmp_path / "gateway.yaml", _document(upstream="http://127.0.0.1:8000/"))
    loaded = load_gateway_config(path)
    assert loaded.config.spec.models[0].upstream == "http://127.0.0.1:8000"
    assert loaded.config.spec.auth.enabled is False
    assert loaded.config.spec.aliases == ["chat"]


def test_environment_interpolation_and_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAI_TEST_URL", "http://env-upstream:9000")
    document = _document(upstream="${PAI_TEST_URL}")
    document["metadata"]["name"] = "${PAI_TEST_NAME:-env-name}"
    path = _write(tmp_path / "gateway.yaml", document)
    loaded = load_gateway_config(path)
    assert loaded.config.spec.models[0].upstream == "http://env-upstream:9000"
    assert loaded.config.metadata.name == "env-name"


def test_missing_environment_variable_names_variable_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PAI_DOES_NOT_EXIST", raising=False)
    path = _write(tmp_path / "gateway.yaml", _document(upstream="${PAI_DOES_NOT_EXIST}"))
    with pytest.raises(ConfigError, match="PAI_DOES_NOT_EXIST"):
        load_gateway_config(path)


def test_unknown_keys_are_rejected(tmp_path: Path) -> None:
    document = _document()
    document["spec"]["server"] = {"mystery": True}
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError, match="mystery"):
        load_gateway_config(path)


def test_duplicate_yaml_keys_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "gateway.yaml"
    path.write_text(
        """
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: test
spec:
  auth:
    enabled: false
  models:
    - alias: chat
      upstream: http://127.0.0.1:8000
    - alias: chat
      upstream: http://127.0.0.1:8000
"""
    )
    with pytest.raises(ConfigError, match="duplicate alias/upstream"):
        load_gateway_config(path)


def test_duplicate_top_level_yaml_key_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "gateway.yaml"
    path.write_text(
        """
apiVersion: pai/v1
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: test
spec:
  auth:
    enabled: false
  models:
    - alias: chat
      upstream: http://127.0.0.1:8000
"""
    )
    with pytest.raises(ConfigError, match="duplicate key"):
        load_gateway_config(path)


def test_duplicate_alias_upstream_pair_after_normalization(tmp_path: Path) -> None:
    document = _document()
    document["spec"]["models"].append(
        {
            "alias": "chat",
            "backend": "openai",
            "upstream": "http://127.0.0.1:8000/",
        }
    )
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError, match="duplicate alias/upstream"):
        load_gateway_config(path)


@pytest.mark.parametrize(
    "upstream",
    [
        "ftp://127.0.0.1:8000",
        "http://user:secret@127.0.0.1:8000",
        "http://127.0.0.1:8000?token=secret",
        "http://127.0.0.1:8000/#fragment",
        "not-a-url",
    ],
)
def test_invalid_upstream_urls_are_rejected(tmp_path: Path, upstream: str) -> None:
    path = _write(tmp_path / "gateway.yaml", _document(upstream=upstream))
    with pytest.raises(ConfigError, match="upstream"):
        load_gateway_config(path)


def test_invalid_timeout_and_retry_bounds(tmp_path: Path) -> None:
    document = _document()
    document["spec"]["models"][0]["timeout_seconds"] = 0
    document["spec"]["models"][0]["max_retries"] = 6
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError) as excinfo:
        load_gateway_config(path)
    assert "timeout_seconds" in str(excinfo.value)
    assert "max_retries" in str(excinfo.value)


def test_auth_local_requires_keys_file(tmp_path: Path) -> None:
    document = _document()
    document["spec"]["auth"] = {"enabled": True, "mode": "local"}
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError, match="keys_file"):
        load_gateway_config(path)


def test_security_service_mode_requires_url(tmp_path: Path) -> None:
    document = _document()
    document["spec"]["auth"] = {"enabled": True, "mode": "security-service"}
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError, match="security_service_url"):
        load_gateway_config(path)


def test_admin_requires_hash_and_valid_argon2id(tmp_path: Path) -> None:
    document = _document()
    document["spec"]["auth"]["admin_enabled"] = True
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError, match="admin_key_hash"):
        load_gateway_config(path)

    document["spec"]["auth"]["admin_key_hash"] = "$argon2i$v=19$m=1024,t=1,p=1$abc$def"
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError, match="Argon2id"):
        load_gateway_config(path)


def test_metadata_requires_existing_alias(tmp_path: Path) -> None:
    document = _document()
    document["spec"]["model_metadata"] = [{"alias": "missing"}]
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError, match="no configured upstream"):
        load_gateway_config(path)


def test_redis_backend_requires_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    document = _document()
    document["spec"]["limits"] = {"rate_limit_backend": "redis"}
    path = _write(tmp_path / "gateway.yaml", document)
    with pytest.raises(ConfigError, match="REDIS_URL"):
        load_gateway_config(path)


def test_key_file_validates_and_resolves_relative_path(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"], expires_at=datetime(2035, 1, 1, tzinfo=UTC))
    assert token not in repr(record)
    keys_path = write_keys(tmp_path / "keys.yaml", [record])
    path = _write(tmp_path / "gateway.yaml", _document(keys_file="keys.yaml"))
    loaded = load_gateway_config(path)
    assert loaded.keys_path == keys_path
    keys = load_keys_for_config(loaded)
    assert keys is not None
    assert keys.key_file.keys[0].key_id == record.key_id


def test_key_file_rejects_invalid_hash(tmp_path: Path) -> None:
    path = tmp_path / "keys.yaml"
    path.write_text(
        """
apiVersion: pai/v1
kind: APIKeyFile
keys:
  - key_id: key_0123456789abcdef0123456789abcdef
    tenant_id: tenant-test
    key_hash: plaintext-not-a-hash
"""
    )
    with pytest.raises(ConfigError, match="Argon2id"):
        load_key_file(path)


def test_key_file_rejects_duplicate_key_ids(tmp_path: Path) -> None:
    key_id = "key_0123456789abcdef0123456789abcdef"
    token = "sk-test"
    record = {
        "key_id": key_id,
        "tenant_id": "tenant-test",
        "key_hash": hash_token(token),
    }
    path = tmp_path / "keys.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "apiVersion": "pai/v1",
                "kind": "APIKeyFile",
                "keys": [record, {**record, "tenant_id": "tenant-other"}],
            }
        )
    )
    with pytest.raises(ConfigError, match="unique"):
        load_key_file(path)


def test_key_file_rejects_tenant_and_unknown_fields(tmp_path: Path) -> None:
    path = tmp_path / "keys.yaml"
    path.write_text(
        f"""
apiVersion: pai/v1
kind: APIKeyFile
keys:
  - key_id: key_0123456789abcdef0123456789abcdef
    tenant_id: Tenant_Invalid
    key_hash: "{hash_token('secret')}"
    plaintext_key: do-not-commit
"""
    )
    with pytest.raises(ConfigError) as excinfo:
        load_key_file(path)
    message = str(excinfo.value)
    assert "tenant_id" in message
    assert "plaintext_key" in message
    assert "do-not-commit" not in message


def test_secret_fields_are_excluded_from_repr(tmp_path: Path) -> None:
    _token, record = make_key()
    assert "key_hash" not in repr(record)
    config = load_gateway_config(
        _write(tmp_path / "gateway.yaml", _document(keys_file=None))
    ).config
    data = config.model_dump()
    data["spec"]["models"][0]["headers"] = {"Authorization": "Bearer super-secret"}
    with_secret = GatewayConfig.model_validate(data)
    assert "super-secret" not in repr(with_secret.spec.models[0])