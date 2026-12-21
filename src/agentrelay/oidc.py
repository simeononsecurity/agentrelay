import asyncio
import hashlib
import json
import time
from dataclasses import dataclass

import httpx
import jwt

from . import USER_AGENT
from .remote_config import OIDCConfig, OIDCUser


@dataclass(frozen=True)
class OIDCIdentity:
    alias: str
    owner: str
    policy: OIDCUser


class OIDCVerifier:
    def __init__(self, config: OIDCConfig):
        self.config = config
        self.users = {policy.subject: (alias, policy) for alias, policy in config.users.items()}
        self.keys: dict[str, jwt.PyJWK] = {}
        self.refresh_after = self.expires = 0.0
        self.lock = asyncio.Lock()

    async def fetch_keys(self) -> dict[str, jwt.PyJWK]:
        data = bytearray()
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(
                trust_env=False, follow_redirects=False, headers={"User-Agent": USER_AGENT}
            ) as client,
            client.stream("GET", self.config.jwks_url) as response,
        ):
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 65_536:
                    raise ValueError("JWKS exceeds the size limit")
        document = json.loads(data)
        if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
            raise ValueError("invalid JWKS")
        keys = {}
        for item in document["keys"]:
            if not isinstance(item, dict):
                raise ValueError("invalid JWKS entry")
            kid = item.get("kid")
            operations = item.get("key_ops")
            if (
                not isinstance(kid, str)
                or not 1 <= len(kid) <= 200
                or item.get("kty") != "RSA"
                or item.get("use", "sig") != "sig"
                or item.get("alg", "RS256") != "RS256"
                or (
                    "key_ops" in item
                    and (not isinstance(operations, list) or "verify" not in operations)
                )
            ):
                continue
            if kid in keys:
                raise ValueError("duplicate JWKS key ID")
            key = jwt.PyJWK.from_dict(item, algorithm="RS256")
            if key.key.key_size >= 2048:
                keys[kid] = key
        return keys

    async def key_for(self, kid: str) -> jwt.PyJWK | None:
        async with self.lock:
            now = time.monotonic()
            if now < self.expires and kid in self.keys:
                return self.keys[kid]
            if now >= self.refresh_after:
                self.refresh_after = now + 5
                self.keys = await self.fetch_keys()
                self.expires = time.monotonic() + 300
            return self.keys.get(kid) if now < self.expires else None

    async def authenticate(self, token: bytes) -> OIDCIdentity | None:
        if not 1 <= len(token) <= 8192 or token.count(b".") != 2:
            return None
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            typ = header.get("typ")
            if (
                header.get("alg") != "RS256"
                or not isinstance(typ, str)
                or typ.lower() not in {"jwt", "at+jwt", "application/at+jwt"}
                or not isinstance(kid, str)
                or not 1 <= len(kid) <= 200
            ):
                return None
            key = await self.key_for(kid)
            if key is None:
                return None
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=self.config.issuer,
                audience=self.config.resource,
                options={"require": ["exp", "iat", "sub"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError, httpx.HTTPError, TimeoutError):
            return None
        scopes = claims.get("scope")
        if not isinstance(scopes, str) or self.config.scope not in scopes.split():
            return None
        subject = claims["sub"]
        allowed = self.users.get(subject)
        if allowed is None:
            return None
        alias, policy = allowed
        owner = hashlib.sha256(f"{self.config.issuer}\0{subject}".encode()).hexdigest()
        return OIDCIdentity(alias, owner, policy)
