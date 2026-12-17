import re
from ipaddress import ip_address
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

Alias = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
EnvName = Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")]
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def canonical_authority(value: str) -> str:
    if not value or len(value) > 259 or any(ch.isspace() for ch in value):
        raise ValueError("invalid HTTP host")
    if value.startswith("["):
        address, sep, suffix = value[1:].partition("]")
        if not sep or "%" in address:
            raise ValueError("invalid HTTP host")
        parsed = ip_address(address)
        if parsed.version != 6 or (suffix and not suffix.startswith(":")):
            raise ValueError("invalid HTTP host")
        host, port = f"[{parsed}]", suffix[1:] if suffix else None
    else:
        hostname, sep, suffix = value.lower().partition(":")
        if not all(_DNS_LABEL.fullmatch(label) for label in hostname.split(".")):
            raise ValueError("invalid HTTP host")
        host, port = hostname, suffix if sep else None
    if port is None:
        return host
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("invalid HTTP host port")
    return f"{host}:{int(port)}"


def canonical_origin(value: str) -> str:
    if any(not 33 <= ord(ch) <= 126 or ch in "?#" for ch in value):
        raise ValueError("invalid HTTP origin")
    url = urlsplit(value)
    if url.scheme not in {"https", "http"} or url.path:
        raise ValueError("invalid HTTP origin")
    origin = canonical_authority(url.netloc)
    if url.scheme == "http" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("HTTP origins are limited to loopback")
    return f"{url.scheme}://{origin}"


class RemoteClientConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token_env: EnvName
    workspaces: list[Alias] = Field(min_length=1, max_length=128)
    can_submit: bool = False
    can_cancel: bool = False

    @model_validator(mode="after")
    def check_workspaces(self) -> "RemoteClientConfig":
        if len(set(self.workspaces)) != len(self.workspaces):
            raise ValueError("remote client workspaces must be unique")
        return self


class RemoteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    tls_cert: str | None = Field(default=None, min_length=1)
    tls_key: str | None = Field(default=None, min_length=1)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=32)
    allowed_origins: list[str] = Field(default_factory=list, max_length=32)
    max_request_bytes: int = Field(default=4_194_304, ge=1024, le=4_194_304)
    body_timeout_s: int = Field(default=10, ge=1, le=60)
    concurrency: int = Field(default=16, ge=2, le=128)
    clients: dict[Alias, RemoteClientConfig] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def check_listener(self) -> "RemoteConfig":
        address = ip_address(self.host)
        if "%" in self.host:
            raise ValueError("remote host must be an unscoped IP address")
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ValueError("remote TLS requires both tls_cert and tls_key")
        if not address.is_loopback and (not self.tls_cert or not self.allowed_hosts):
            raise ValueError("non-loopback remote listeners require TLS and explicit allowed_hosts")
        for host in self.allowed_hosts:
            canonical_authority(host)
        for origin in self.allowed_origins:
            canonical_origin(origin)
        if len({client.token_env for client in self.clients.values()}) != len(self.clients):
            raise ValueError("remote client token environment variables must be unique")
        return self

    def host_allowlist(self) -> frozenset[str]:
        if self.allowed_hosts:
            return frozenset(map(canonical_authority, self.allowed_hosts))
        address = ip_address(self.host)
        configured = f"[{address}]" if address.version == 6 else str(address)
        addresses = {"localhost", "127.0.0.1", "[::1]", configured}
        return frozenset(addresses | {f"{address}:{self.port}" for address in addresses})
