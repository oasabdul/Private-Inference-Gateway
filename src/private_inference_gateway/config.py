"""Validated YAML configuration for the private inference gateway."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from argon2 import extract_parameters
from argon2.exceptions import InvalidHashError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .ids import KEY_ID_RE, MODEL_ALIAS_RE, TENANT_ID_RE

MAX_CONFIG_BYTES = 2 * 1024 * 1024
MAX_KEYS_BYTES = 4 * 1024 * 1024

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


class ConfigError(ValueError):
    """A configuration problem that is safe to show to an operator."""

    def __init__(self, message: str, issues: list[str] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.issues = issues or [message]

    def __str__(self) -> str:
        if not self.issues or self.issues == [self.message]:
            return self.message
        if len(self.issues) == 1:
            return f"{self.message}: {self.issues[0]}"
        return self.message + "\n" + "\n".join(f"- {issue}" for issue in self.issues)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


def _safe_validation_error(exc: ValidationError) -> ConfigError:
    issues: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = str(error.get("msg", "invalid value"))
        issues.append(f"{location}: {message}" if location else message)
    message = "Configuration validation failed"
    return ConfigError(message, issues or [message])


def _validate_http_url(value: str, *, field_name: str, allow_path: bool = True) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty http(s) URL")
    value = value.strip()
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"{field_name} must use http or https")
    if not parsed.hostname:
        raise ValueError(f"{field_name} must include a host")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} contains an invalid port") from exc
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{field_name} must not contain a query string or fragment")
    if not allow_path and parsed.path not in {"", "/"}:
        raise ValueError(f"{field_name} must not include a path")
    return value.rstrip("/")


def _validate_argon2id_hash(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("$argon2id$"):
        raise ValueError("must be an Argon2id hash beginning with $argon2id$")
    try:
        parameters = extract_parameters(value)
    except InvalidHashError as exc:
        raise ValueError("must be a valid Argon2id hash") from exc
    if parameters.type.name.lower() != "id":
        raise ValueError("must be an Argon2id hash")
    return value


class ServerSettings(_StrictModel):
    host: str = Field(default="0.0.0.0", min_length=1, max_length=255)
    port: int = Field(default=8080, ge=1, le=65535)
    max_body_bytes: int = Field(default=1_048_576, ge=256, le=64 * 1024 * 1024)
    request_timeout_seconds: float = Field(default=120.0, gt=0, le=3600)
    shutdown_grace_seconds: int = Field(default=30, ge=0, le=300)

    @field_validator("host")
    @classmethod
    def _host_not_url(cls, value: str) -> str:
        if "://" in value or "/" in value:
            raise ValueError("host must be a hostname or IP address, not a URL")
        return value


class AuthSettings(_StrictModel):
    enabled: bool = True
    mode: Literal["local", "security-service"] = "local"
    keys_file: str | None = Field(default=None, max_length=4096)
    security_service_url: str | None = Field(default=None, max_length=2048)
    security_service_timeout_seconds: float = Field(default=3.0, gt=0, le=60)
    cache_ttl_seconds: int = Field(default=30, ge=0, le=3600)
    admin_enabled: bool = False
    admin_key_hash: str | None = Field(default=None, max_length=1024, repr=False)

    @field_validator("security_service_url")
    @classmethod
    def _security_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_http_url(value, field_name="auth.security_service_url")

    @field_validator("admin_key_hash")
    @classmethod
    def _admin_hash(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_argon2id_hash(value)

    @model_validator(mode="after")
    def _requirements(self) -> AuthSettings:
        if self.enabled and self.mode == "local" and not self.keys_file:
            raise ValueError("auth.keys_file is required when auth.mode is local")
        if self.enabled and self.mode == "security-service" and not self.security_service_url:
            raise ValueError(
                "auth.security_service_url is required when auth.mode is security-service"
            )
        if self.admin_enabled and not self.admin_key_hash:
            raise ValueError("auth.admin_key_hash is required when admin is enabled")
        return self


class RoutingSettings(_StrictModel):
    strategy: Literal["priority", "weighted", "least-errors"] = "priority"
    health_check_interval_seconds: float = Field(default=10.0, ge=0.25, le=3600)
    unhealthy_cooldown_seconds: float = Field(default=30.0, ge=0, le=3600)
    health_check_timeout_seconds: float = Field(default=3.0, gt=0, le=60)
    failure_threshold: int = Field(default=2, ge=1, le=20)
    least_errors_window: int = Field(default=50, ge=1, le=1000)


class LimitsSettings(_StrictModel):
    default_rate_limit_per_minute: int = Field(default=60, ge=1, le=1_000_000)
    default_tenant_rate_limit_per_minute: int = Field(default=0, ge=0, le=10_000_000)
    default_max_input_chars: int = Field(default=100_000, ge=1, le=100_000_000)
    default_max_output_tokens: int = Field(default=8192, ge=1, le=10_000_000)
    max_messages: int = Field(default=256, ge=1, le=10_000)
    max_choices: int = Field(default=16, ge=1, le=256)
    rate_limit_backend: Literal["memory", "redis"] = "memory"
    redis_url: str | None = Field(default=None, max_length=2048, repr=False)
    collect_stream_usage: bool = True

    @field_validator("redis_url")
    @classmethod
    def _redis_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
            raise ValueError("limits.redis_url must be a redis:// or rediss:// URL")
        return value

    @model_validator(mode="after")
    def _redis_requirements(self) -> LimitsSettings:
        if self.rate_limit_backend == "redis" and not (self.redis_url or os.environ.get("REDIS_URL")):
            raise ValueError(
                "limits.redis_url or the REDIS_URL environment variable is required "
                "when limits.rate_limit_backend is redis"
            )
        return self

    @property
    def effective_redis_url(self) -> str | None:
        # Environment values take precedence over configuration files.
        return os.environ.get("REDIS_URL") or self.redis_url


class MeteringSettings(_StrictModel):
    enabled: bool = False
    url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, repr=False, max_length=4096)
    timeout_seconds: float = Field(default=2.0, gt=0, le=60)
    retry_attempts: int = Field(default=2, ge=0, le=5)
    queue_size: int = Field(default=1000, ge=1, le=100_000)
    emit_usage_unavailable: bool = True

    @field_validator("url")
    @classmethod
    def _metering_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_http_url(value, field_name="metering.url")

    @model_validator(mode="after")
    def _requirements(self) -> MeteringSettings:
        if self.enabled and not self.url:
            raise ValueError("metering.url is required when metering.enabled is true")
        return self


class ObservabilitySettings(_StrictModel):
    otel_enabled: bool = False
    otlp_endpoint: str | None = Field(default=None, max_length=2048)

    @field_validator("otlp_endpoint")
    @classmethod
    def _otlp_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_http_url(value, field_name="observability.otlp_endpoint")

    @model_validator(mode="after")
    def _requirements(self) -> ObservabilitySettings:
        if self.otel_enabled and not self.otlp_endpoint:
            raise ValueError("observability.otlp_endpoint is required when otel is enabled")
        return self


class ModelMetadata(_StrictModel):
    alias: str = Field(min_length=1, max_length=128)
    display_name: str | None = Field(default=None, max_length=256)
    owned_by: str = Field(default="private-inference", min_length=1, max_length=128)
    created: int = Field(default=0, ge=0, le=4_102_444_800)
    max_context_tokens: int | None = Field(default=None, ge=1)
    capabilities: list[str] = Field(default_factory=list)

    @field_validator("alias")
    @classmethod
    def _alias(cls, value: str) -> str:
        if not MODEL_ALIAS_RE.fullmatch(value):
            raise ValueError(
                "alias must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"
            )
        return value

    @field_validator("capabilities")
    @classmethod
    def _capabilities(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("capabilities must not contain duplicates")
        return value


class UpstreamSettings(_StrictModel):
    alias: str = Field(min_length=1, max_length=128)
    backend: Literal["openai", "litellm", "triton", "mock"] = "openai"
    upstream: str = Field(min_length=1, max_length=2048)
    health_path: str = Field(default="/health", min_length=1, max_length=1024)
    priority: int = Field(default=100, ge=0, le=100_000)
    weight: int = Field(default=1, ge=1, le=10_000)
    timeout_seconds: float | None = Field(default=None, gt=0, le=86_400)
    connect_timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    read_timeout_seconds: float | None = Field(default=None, gt=0, le=86_400)
    write_timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    pool_timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    max_retries: int = Field(default=0, ge=0, le=5)
    headers: dict[str, str] = Field(default_factory=dict, repr=False)
    upstream_model: str | None = Field(default=None, min_length=1, max_length=512)
    runtime: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("alias")
    @classmethod
    def _alias(cls, value: str) -> str:
        if not MODEL_ALIAS_RE.fullmatch(value):
            raise ValueError(
                "alias must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"
            )
        return value

    @field_validator("upstream")
    @classmethod
    def _upstream_url(cls, value: str) -> str:
        return _validate_http_url(value, field_name="upstream")

    @field_validator("health_path")
    @classmethod
    def _health_path(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("health_path must start with /")
        if "://" in value or "?" in value or "#" in value:
            raise ValueError("health_path must be a path without a query or fragment")
        return value

    @field_validator("headers")
    @classmethod
    def _headers(cls, value: dict[str, str]) -> dict[str, str]:
        seen: set[str] = set()
        for name, header_value in value.items():
            if not _HEADER_NAME_RE.fullmatch(name):
                raise ValueError(f"invalid header name: {name!r}")
            lower = name.lower()
            if lower in _HOP_BY_HOP_HEADERS:
                raise ValueError(f"header {name!r} is not allowed")
            if lower in seen:
                raise ValueError(f"duplicate header differing only by case: {name!r}")
            if not isinstance(header_value, str) or len(header_value) > 8192:
                raise ValueError(f"header {name!r} must be a string of at most 8192 characters")
            if "\r" in header_value or "\n" in header_value:
                raise ValueError(f"header {name!r} must not contain newlines")
            seen.add(lower)
        return value

    def timeout_for(self, default_seconds: float) -> dict[str, float]:
        total = self.timeout_seconds or default_seconds
        return {
            "connect": self.connect_timeout_seconds or min(10.0, total),
            "read": self.read_timeout_seconds or total,
            "write": self.write_timeout_seconds or total,
            "pool": self.pool_timeout_seconds or min(10.0, total),
        }

    @property
    def label(self) -> str:
        return self.upstream


class GatewaySpec(_StrictModel):
    server: ServerSettings = Field(default_factory=ServerSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    routing: RoutingSettings = Field(default_factory=RoutingSettings)
    limits: LimitsSettings = Field(default_factory=LimitsSettings)
    metering: MeteringSettings = Field(default_factory=MeteringSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)
    model_metadata: list[ModelMetadata] = Field(default_factory=list)
    models: list[UpstreamSettings] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _cross_checks(self) -> GatewaySpec:
        aliases = {model.alias for model in self.models}
        seen_pairs: set[tuple[str, str]] = set()
        for model in self.models:
            pair = (model.alias, model.label)
            if pair in seen_pairs:
                raise ValueError(
                    f"duplicate alias/upstream pair for alias {model.alias!r}"
                )
            seen_pairs.add(pair)
        metadata_aliases: set[str] = set()
        for metadata in self.model_metadata:
            if metadata.alias not in aliases:
                raise ValueError(
                    f"model_metadata alias {metadata.alias!r} has no configured upstream"
                )
            if metadata.alias in metadata_aliases:
                raise ValueError(f"duplicate model_metadata alias {metadata.alias!r}")
            metadata_aliases.add(metadata.alias)
        return self

    @property
    def aliases(self) -> list[str]:
        return sorted({model.alias for model in self.models})


class GatewayMetadata(_StrictModel):
    name: str = Field(min_length=1, max_length=128)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$", value):
            raise ValueError("metadata.name contains unsupported characters")
        return value


class GatewayConfig(_StrictModel):
    apiVersion: Literal["pai/v1"]
    kind: Literal["GatewayConfig"]
    metadata: GatewayMetadata
    spec: GatewaySpec


class APIKeyRecord(_StrictModel):
    key_id: str
    tenant_id: str
    key_hash: str = Field(repr=False, max_length=1024)
    expires_at: datetime | None = None
    revoked: bool = False
    models: list[str] | None = None
    rate_limit_per_minute: int | None = Field(default=None, ge=1, le=1_000_000)

    @field_validator("key_id")
    @classmethod
    def _key_id(cls, value: str) -> str:
        if not KEY_ID_RE.fullmatch(value):
            raise ValueError("key_id must match key_<32 lowercase hex>")
        return value

    @field_validator("tenant_id")
    @classmethod
    def _tenant_id(cls, value: str) -> str:
        if not TENANT_ID_RE.fullmatch(value):
            raise ValueError(
                "tenant_id must match ^tenant_[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$"
            )
        return value

    @field_validator("key_hash")
    @classmethod
    def _key_hash(cls, value: str) -> str:
        return _validate_argon2id_hash(value)

    @field_validator("expires_at")
    @classmethod
    def _expiry(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @field_validator("models")
    @classmethod
    def _models(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(set(value)) != len(value):
            raise ValueError("models must not contain duplicates")
        for alias in value:
            if not MODEL_ALIAS_RE.fullmatch(alias):
                raise ValueError(f"invalid model alias in key permissions: {alias!r}")
        return value


class APIKeyFile(_StrictModel):
    apiVersion: Literal["pai/v1"]
    kind: Literal["APIKeyFile"]
    keys: list[APIKeyRecord] = Field(default_factory=list, max_length=10_000)

    @model_validator(mode="after")
    def _unique_ids(self) -> APIKeyFile:
        ids = [key.key_id for key in self.keys]
        if len(ids) != len(set(ids)):
            raise ValueError("key_id values must be unique")
        return self


@dataclass(frozen=True)
class LoadedConfig:
    config: GatewayConfig
    path: Path
    directory: Path

    @property
    def keys_path(self) -> Path | None:
        keys_file = self.config.spec.auth.keys_file
        if keys_file is None:
            return None
        candidate = Path(keys_file)
        if not candidate.is_absolute():
            candidate = self.directory / candidate
        return candidate.resolve()


@dataclass(frozen=True)
class LoadedKeyFile:
    key_file: APIKeyFile
    path: Path


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _interpolate(value: Any) -> Any:
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name in os.environ:
                return os.environ[name]
            if match.group(2) is not None:
                return match.group(2)
            raise ConfigError(f"environment variable {name} is required but is not set")

        return _ENV_PATTERN.sub(replace, value)
    if isinstance(value, dict):
        return {key: _interpolate(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_interpolate(item) for item in value]
    return value


def _read_yaml(path: Path, *, max_bytes: int) -> Any:
    try:
        size = path.stat().st_size
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"configuration file cannot be read: {path}") from exc
    if size > max_bytes:
        raise ConfigError(f"configuration file is too large: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"configuration file is not valid UTF-8: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"configuration file cannot be read: {path}") from exc
    try:
        document = yaml.load(raw, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or "invalid YAML"
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ConfigError(f"invalid YAML{location}: {problem}") from exc
    if not isinstance(document, dict):
        raise ConfigError("configuration must be a YAML mapping")
    return _interpolate(document)


def load_gateway_config(path: str | Path) -> LoadedConfig:
    resolved = Path(path).expanduser().resolve()
    document = _read_yaml(resolved, max_bytes=MAX_CONFIG_BYTES)
    try:
        config = GatewayConfig.model_validate(document)
    except ValidationError as exc:
        raise _safe_validation_error(exc) from exc
    return LoadedConfig(config=config, path=resolved, directory=resolved.parent)


def load_key_file(path: str | Path) -> LoadedKeyFile:
    resolved = Path(path).expanduser().resolve()
    document = _read_yaml(resolved, max_bytes=MAX_KEYS_BYTES)
    try:
        key_file = APIKeyFile.model_validate(document)
    except ValidationError as exc:
        raise _safe_validation_error(exc) from exc
    return LoadedKeyFile(key_file=key_file, path=resolved)


def load_keys_for_config(loaded: LoadedConfig) -> LoadedKeyFile | None:
    if not loaded.config.spec.auth.enabled or loaded.config.spec.auth.mode != "local":
        return None
    keys_path = loaded.keys_path
    if keys_path is None:
        raise ConfigError("auth.keys_file is required")
    return load_key_file(keys_path)


def dump_key_file(key_file: APIKeyFile) -> str:
    """Serialize a key file for CLI output; hashes are present, plaintext never is."""
    payload = key_file.model_dump(mode="json", exclude_none=True)
    return yaml.safe_dump(
        payload,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )