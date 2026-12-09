"""Command-line interface for the private inference gateway."""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

import click
import httpx
import uvicorn
from pydantic import ValidationError

from . import __version__
from .api.app import create_app
from .config import (
    APIKeyFile,
    ConfigError,
    dump_key_file,
    load_gateway_config,
    load_keys_for_config,
)
from .ids import new_key_id, utc_now
from .logging import configure_logging
from .routing.backends import join_upstream_url
from .security.keys import hash_api_key


def _config_path_option(function):
    return click.option(
        "--config",
        "config_path",
        type=click.Path(path_type=Path),
        envvar="PAI_CONFIG_FILE",
        default=None,
        help="YAML gateway configuration. Defaults to PAI_CONFIG_FILE.",
    )(function)


def _fail(message: str, *, as_json: bool = False) -> NoReturn:
    if as_json:
        click.echo(json.dumps({"valid": False, "error": message}, indent=2))
    else:
        click.echo(f"Error: {message}", err=True)
    raise click.exceptions.Exit(1)


def _format_validation_error(exc: ValidationError) -> str:
    issues = []
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = str(error.get("msg", "invalid value"))
        issues.append(f"{location}: {message}" if location else message)
    return "; ".join(issues)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=__version__, prog_name="inference-gateway")
def cli() -> None:
    """Private inference gateway command line."""


@cli.command("serve")
@_config_path_option
@click.option("--host", default=None, envvar="GATEWAY_HOST", help="Bind host override.")
@click.option(
    "--port",
    type=click.IntRange(1, 65535),
    default=None,
    envvar="GATEWAY_PORT",
    help="Bind port override.",
)
@click.option(
    "--workers",
    type=click.IntRange(1, 8),
    default=1,
    envvar="GATEWAY_WORKERS",
    show_default=True,
    help="Uvicorn worker processes. Prefer Redis rate limiting for more than one.",
)
@click.option(
    "--log-level",
    type=click.Choice(["debug", "info", "warning", "error", "critical"]),
    default=None,
    help="Structured log level. Defaults to PAI_LOG_LEVEL or info.",
)
@click.option(
    "--log-format",
    type=click.Choice(["json", "text"]),
    default=None,
    help="Structured JSON (default) or human-readable text.",
)
def serve(
    config_path: Path | None,
    host: str | None,
    port: int | None,
    workers: int,
    log_level: str | None,
    log_format: str | None,
) -> None:
    """Start the HTTP gateway with graceful SIGTERM/SIGINT shutdown."""
    if config_path is None:
        _fail("a configuration file is required (--config or PAI_CONFIG_FILE)")
    try:
        loaded = load_gateway_config(config_path)
        if loaded.config.spec.auth.enabled and loaded.config.spec.auth.mode == "local":
            load_keys_for_config(loaded)
    except ConfigError as exc:
        _fail(str(exc))

    configure_logging(level=log_level, log_format=log_format)
    configured = loaded.config
    bind_host = host or configured.spec.server.host
    bind_port = port or configured.spec.server.port
    resolved_config = str(loaded.path)
    os.environ["PAI_CONFIG_FILE"] = resolved_config

    try:
        if workers > 1:
            uvicorn.run(
                "private_inference_gateway.api.app:create_app_from_env",
                factory=True,
                workers=workers,
                host=bind_host,
                port=bind_port,
                log_config=None,
                access_log=False,
                server_header=False,
                timeout_graceful_shutdown=configured.spec.server.shutdown_grace_seconds,
                log_level="info",
            )
        else:
            try:
                app = create_app(configured, config_path=loaded.path)
            except (ConfigError, RuntimeError) as exc:
                _fail(str(exc))
            uvicorn.run(
                app,
                host=bind_host,
                port=bind_port,
                log_config=None,
                access_log=False,
                server_header=False,
                timeout_graceful_shutdown=configured.spec.server.shutdown_grace_seconds,
                log_level="info",
            )
    except KeyboardInterrupt:  # pragma: no cover - interactive
        pass


@cli.command("validate")
@_config_path_option
@click.option("--json", "as_json", is_flag=True, help="Emit a machine-readable summary.")
def validate(config_path: Path | None, as_json: bool) -> None:
    """Validate configuration and the referenced local key file."""
    if config_path is None:
        _fail("a configuration file is required (--config or PAI_CONFIG_FILE)", as_json=as_json)
    try:
        loaded = load_gateway_config(config_path)
        keys = load_keys_for_config(loaded)
    except ConfigError as exc:
        _fail(str(exc), as_json=as_json)

    config = loaded.config
    auth = config.spec.auth
    summary: dict[str, Any] = {
        "valid": True,
        "path": str(loaded.path),
        "metadata": {"name": config.metadata.name},
        "models": list(config.spec.aliases),
        "upstreams": len(config.spec.models),
        "routing": {"strategy": config.spec.routing.strategy},
        "auth": {
            "enabled": auth.enabled,
            "mode": auth.mode if auth.enabled else "disabled",
            "keys": len(keys.key_file.keys) if keys is not None else 0,
            "admin_enabled": auth.admin_enabled,
        },
        "limits": {
            "max_body_bytes": config.spec.server.max_body_bytes,
            "rate_limit_backend": config.spec.limits.rate_limit_backend,
            "default_rate_limit_per_minute": config.spec.limits.default_rate_limit_per_minute,
            "default_max_input_chars": config.spec.limits.default_max_input_chars,
        },
        "metering": {"enabled": config.spec.metering.enabled},
        "observability": {"otel_enabled": config.spec.observability.otel_enabled},
    }
    if as_json:
        click.echo(json.dumps(summary, indent=2))
        return
    click.echo(f"Configuration valid: {loaded.path}")
    click.echo(f"Name: {config.metadata.name}")
    click.echo(
        f"Models: {', '.join(config.spec.aliases)} "
        f"({len(config.spec.aliases)} aliases, {len(config.spec.models)} upstreams)"
    )
    click.echo(f"Routing strategy: {config.spec.routing.strategy}")
    if auth.enabled:
        mode = auth.mode
        suffix = (
            f" ({len(keys.key_file.keys)} keys)" if keys is not None else ""
        )
        click.echo(f"Auth: {mode}{suffix}")
    else:
        click.echo("Auth: disabled (local development only)")


def _read_key_from_stdin() -> str:
    if sys.stdin.isatty():
        key = getpass.getpass("API key (input hidden): ")
    else:
        key = sys.stdin.readline()
    return key.rstrip("\r\n")


def _parse_expiry(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise click.ClickException(
            "--expires-at must be an ISO 8601 timestamp (for example 2027-01-01T00:00:00Z)"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _write_key_file(path: Path, payload: str, *, force: bool) -> None:
    path = path.expanduser()
    if path.exists() and not force:
        raise click.ClickException(
            f"refusing to overwrite existing file {path}; pass --force to replace it"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.chmod(path, 0o600)
    except OSError as exc:
        raise click.ClickException(f"could not write key file {path}: {exc.strerror}") from exc


@cli.command("hash-key")
@click.option("--key", "plaintext_key", default=None, help="Key value. Omit to read stdin.")
@click.option(
    "--output",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Write a complete APIKeyFile YAML document to this path (mode 0600).",
)
@click.option(
    "--tenant-id",
    default="tenant_default",
    show_default=True,
    help="Tenant identifier in tenant_<lowercase-slug> form.",
)
@click.option("--key-id", default=None, help="Defaults to a generated key_<32 hex> id.")
@click.option(
    "--models",
    "models_csv",
    default=None,
    help="Comma-separated model aliases allowed for this key. Omit for all.",
)
@click.option(
    "--expires-at",
    default=None,
    help="ISO 8601 expiry timestamp, for example 2027-01-01T00:00:00Z.",
)
@click.option(
    "--rate-limit-per-minute",
    type=click.IntRange(1, 1_000_000),
    default=None,
    help="Per-key request limit; overrides the gateway default when set.",
)
@click.option("--force", is_flag=True, help="Overwrite --output if it exists.")
def hash_key(
    plaintext_key: str | None,
    output: Path | None,
    tenant_id: str,
    key_id: str | None,
    models_csv: str | None,
    expires_at: str | None,
    rate_limit_per_minute: int | None,
    force: bool,
) -> None:
    """Create an Argon2id key record without ever echoing the plaintext key."""
    key = plaintext_key if plaintext_key is not None else _read_key_from_stdin()
    if not key:
        raise click.ClickException("API key must not be empty")
    models = None
    if models_csv is not None:
        models = [item.strip() for item in models_csv.split(",") if item.strip()]
    expiry = _parse_expiry(expires_at)
    try:
        record = hash_api_key(
            key,
            key_id=key_id or new_key_id(),
            tenant_id=tenant_id,
            expires_at=expiry,
            models=models,
            rate_limit_per_minute=rate_limit_per_minute,
        )
        key_file = APIKeyFile(apiVersion="pai/v1", kind="APIKeyFile", keys=[record])
    except (ValueError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            raise click.ClickException(_format_validation_error(exc)) from exc
        raise click.ClickException(str(exc)) from exc
    payload = dump_key_file(key_file)
    if output is not None:
        _write_key_file(output, payload, force=force)
        click.echo(f"Wrote API key file to {output.expanduser()} (mode 0600)")
        return
    click.echo(payload, nl=False)


@cli.command("check-upstreams")
@_config_path_option
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable health results.")
def check_upstreams(config_path: Path | None, as_json: bool) -> None:
    """Probe every configured upstream health path once."""
    if config_path is None:
        _fail("a configuration file is required (--config or PAI_CONFIG_FILE)", as_json=as_json)
    try:
        loaded = load_gateway_config(config_path)
    except ConfigError as exc:
        _fail(str(exc), as_json=as_json)
    config = loaded.config

    async def probe_all() -> dict[str, Any]:
        timeout_seconds = config.spec.routing.health_check_timeout_seconds
        timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 2.0))
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False
        ) as client:
            async def probe(entry) -> dict[str, Any]:
                url = join_upstream_url(entry.upstream, entry.health_path)
                start = asyncio.get_running_loop().time()
                status_code: int | None = None
                error_type: str | None = None
                try:
                    response = await client.get(url, headers=dict(entry.headers))
                    status_code = response.status_code
                    healthy = 200 <= response.status_code < 300
                except httpx.HTTPError as exc:
                    healthy = False
                    error_type = type(exc).__name__
                latency_ms = (asyncio.get_running_loop().time() - start) * 1000.0
                return {
                    "alias": entry.alias,
                    "backend": entry.backend,
                    "upstream": entry.upstream,
                    "healthy": healthy,
                    "status_code": status_code,
                    "latency_ms": round(latency_ms, 3),
                    "error_type": error_type,
                }

            results = await asyncio.gather(*(probe(entry) for entry in config.spec.models))
        aliases: dict[str, Any] = {}
        for alias in config.spec.aliases:
            alias_results = [item for item in results if item["alias"] == alias]
            ready = any(item["healthy"] for item in alias_results)
            aliases[alias] = {
                "ready": ready,
                "healthy_upstreams": sum(1 for item in alias_results if item["healthy"]),
                "total_upstreams": len(alias_results),
            }
        return {
            "checked_at": utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "ready": all(item["ready"] for item in aliases.values()),
            "aliases": aliases,
            "upstreams": results,
        }

    result = asyncio.run(probe_all())
    if as_json:
        click.echo(json.dumps(result, indent=2))
    else:
        click.echo(f"Checked {len(result['upstreams'])} upstream(s)")
        for item in result["upstreams"]:
            state = "ok" if item["healthy"] else "error"
            detail = (
                f"HTTP {item['status_code']}"
                if item["status_code"] is not None
                else item["error_type"] or "unreachable"
            )
            click.echo(
                f"  {item['alias']:<24} {item['upstream']:<40} {state:<5} "
                f"{detail:<20} {item['latency_ms']:.1f} ms"
            )
        for alias, detail in result["aliases"].items():
            click.echo(
                f"Alias {alias}: {'ready' if detail['ready'] else 'not ready'} "
                f"({detail['healthy_upstreams']}/{detail['total_upstreams']} healthy)"
            )
    if not result["ready"]:
        raise click.exceptions.Exit(1)


@cli.command("version")
def version() -> None:
    """Print the gateway version."""
    click.echo(f"inference-gateway {__version__}")


def main() -> None:
    cli()


if __name__ == "__main__":  # pragma: no cover
    main()