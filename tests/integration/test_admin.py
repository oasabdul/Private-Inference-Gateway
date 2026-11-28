"""Protected admin endpoint tests."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.helpers import (
    bearer,
    gateway_context,
    hash_token,
    make_config,
    make_key,
)


@pytest.mark.asyncio
async def test_admin_endpoints_disabled_by_default(tmp_path: Path) -> None:
    config = make_config(tmp_path, auth_enabled=False)
    async with gateway_context(config) as (client, _):
        response = await client.get("/admin/upstreams")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_admin_requires_separate_admin_token(tmp_path: Path) -> None:
    admin_token = "admin-super-secret"
    token, record = make_key()
    config = make_config(
        tmp_path,
        keys=[record],
        admin_enabled=True,
        admin_key_hash=hash_token(admin_token),
    )
    async with gateway_context(config) as (client, _):
        missing = await client.get("/admin/upstreams")
        assert missing.status_code == 401

        regular_key = await client.get("/admin/upstreams", headers=bearer(token))
        assert regular_key.status_code == 401
        assert regular_key.json()["error"]["code"] == "invalid_admin_key"

        wrong = await client.get("/admin/upstreams", headers=bearer("wrong-admin"))
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "invalid_admin_key"

        authorized = await client.get("/admin/upstreams", headers=bearer(admin_token))
        assert authorized.status_code == 200, authorized.text
        payload = authorized.json()
        assert payload["object"] == "list"
        assert payload["data"][0]["alias"] == "chat"
        assert payload["data"][0]["state"] == "ok"
        assert payload["data"][0]["upstream"] == "http://primary.test"


@pytest.mark.asyncio
async def test_admin_reload_requires_config_path(tmp_path: Path) -> None:
    admin_token = "admin-super-secret"
    config = make_config(
        tmp_path,
        auth_enabled=False,
        admin_enabled=True,
        admin_key_hash=hash_token(admin_token),
    )
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/admin/upstreams/reload", headers=bearer(admin_token)
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "reload_unavailable"


@pytest.mark.asyncio
async def test_admin_reload_from_file(tmp_path: Path) -> None:
    admin_token = "admin-super-secret"
    _token, record = make_key()
    config = make_config(
        tmp_path,
        keys=[record],
        admin_enabled=True,
        admin_key_hash=hash_token(admin_token),
    )
    path = tmp_path / "gateway.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "apiVersion": "pai/v1",
                "kind": "GatewayConfig",
                "metadata": {"name": "reload-test"},
                "spec": config.spec.model_dump(mode="json"),
            },
            sort_keys=False,
        )
    )
    async with gateway_context(config, config_path=path) as (client, _):
        response = await client.post(
            "/admin/upstreams/reload", headers=bearer(admin_token)
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["model_aliases"] == ["chat"]
        assert "restart for other changes" in payload["note"]

        # The endpoint remains usable after reload.
        listed = await client.get("/admin/upstreams", headers=bearer(admin_token))
        assert listed.status_code == 200

    path.write_text(
        """
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: reload-test
spec:
  auth:
    enabled: false
  server:
    mystery: true
  models:
    - alias: chat
      upstream: http://primary.test
"""
    )
    async with gateway_context(config, config_path=path) as (client, _):
        invalid = await client.post(
            "/admin/upstreams/reload", headers=bearer(admin_token)
        )
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "config_invalid"
        assert "mystery" in invalid.json()["error"]["message"]