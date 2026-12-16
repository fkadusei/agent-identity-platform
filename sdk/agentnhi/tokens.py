"""Verify tokens and extract the delegation binding.

A resource server must check three things about an inbound token:

1. **Signature and issuer** — it really came from our authorization server.
2. **Audience (`aud`)** — it was minted for *this* service. This is what makes a
   forwarded token fail.
3. **Issued-to (`azp`)** — it was issued to the workload we expect. Defense in
   depth: even with a matching audience, a token issued to someone else is
   refused.

The result is a :class:`Delegation`: who the human is, and which workload is
acting on their behalf.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

import jwt
from jwt import PyJWKClient

from .config import Settings
from .errors import TokenRejected

SigningKeyResolver = Callable[[str], Any]


@dataclass(frozen=True)
class Delegation:
    """Who is acting, for whom, and within which tenant."""

    user: str
    workload: str
    audience: str
    roles: tuple[str, ...] = ()
    # The tenant the human belongs to. Every data access is scoped to it, and it
    # comes from the identity — never from the caller's request.
    tenant: str | None = None
    # Every workload that acted in this delegation, current actor first, parsed
    # from the RFC 8693 `act` chain (nested `act` claims: S37, ADR-0017). For a
    # direct agent call this is just `(workload,)`; for agent -> specialist it is
    # `(specialist, agent)`. Policy checks every actor is a trusted agent.
    actors: tuple[str, ...] = ()
    claims: dict = field(default_factory=dict)

    @classmethod
    def from_claims(cls, claims: dict, audience: str) -> "Delegation":
        # `sub` is the human; `preferred_username` is their readable name.
        user = claims.get("preferred_username") or claims.get("sub") or "?"
        # `azp` is the workload the token was issued to (the actor). RFC 8693
        # calls this the `act` claim; Keycloak's Standard Token Exchange V2
        # surfaces it as `azp`.
        act = claims.get("act") or {}
        workload = act.get("sub") or claims.get("azp") or "?"
        # Walk the nested `act` claim: RFC 8693 composes delegation by wrapping
        # each new actor around the previous chain. `azp` is included if it is
        # not already the outermost actor (Keycloak's V2 exchange sets azp).
        actors: list[str] = []
        node = claims.get("act")
        while isinstance(node, dict):
            sub = node.get("sub")
            if isinstance(sub, str) and sub and sub not in actors:
                actors.append(sub)
            node = node.get("act")
        azp = claims.get("azp")
        if isinstance(azp, str) and azp and azp not in actors:
            actors.insert(0, azp)
        # Keycloak puts realm roles under realm_access.roles; accept a flat
        # `roles` claim too, so the SDK is not Keycloak-specific.
        roles = (
            (claims.get("realm_access") or {}).get("roles")
            or claims.get("roles")
            or ()
        )
        return cls(
            user=user,
            workload=workload,
            audience=audience,
            roles=tuple(roles),
            tenant=claims.get("tenant"),
            actors=tuple(actors) or ((workload,) if workload and workload != "?" else ()),
            claims=claims,
        )


class TokenVerifier:
    """Verifies inbound tokens against a Keycloak realm.

    The signing-key resolver is injectable so the verifier can be unit-tested
    without a live authorization server.
    """

    def __init__(self, settings: Settings, signing_key_resolver: SigningKeyResolver | None = None):
        self._settings = settings
        self._resolver = signing_key_resolver
        self._jwks_client: PyJWKClient | None = None

    def _resolve(self, token: str) -> Any:
        if self._resolver is not None:
            return self._resolver(token)
        if self._jwks_client is None:
            self._jwks_client = PyJWKClient(self._settings.jwks_url)
        return self._jwks_client.get_signing_key_from_jwt(token).key

    def verify(
        self,
        token: str,
        *,
        expected_audience: str | None = None,
        expected_azp: str | None = None,
    ) -> Delegation:
        """Return the :class:`Delegation` or raise :class:`TokenRejected`."""
        audience = expected_audience if expected_audience is not None else self._settings.audience
        if not audience:
            raise TokenRejected("no expected audience configured")
        if expected_azp is not None:
            allowed_azp = {expected_azp}
        else:
            allowed_azp = set(self._settings.trusted_workloads)
            if self._settings.trusted_workload:
                allowed_azp.add(self._settings.trusted_workload)

        try:
            key = self._resolve(token)
            claims = jwt.decode(
                token,
                key,
                algorithms=["ES384"],
                audience=audience,
                issuer=self._settings.keycloak_issuer,
            )
        except jwt.InvalidAudienceError as exc:
            raise TokenRejected(
                f"token audience is not {audience!r} (refusing a forwarded token)"
            ) from exc
        except jwt.PyJWTError as exc:
            raise TokenRejected(f"invalid token: {exc}") from exc

        if allowed_azp and claims.get("azp") not in allowed_azp:
            expected = (
                repr(next(iter(allowed_azp)))
                if len(allowed_azp) == 1
                else f"one of {sorted(allowed_azp)!r}"
            )
            raise TokenRejected(
                f"token was issued to {claims.get('azp')!r}, not {expected} "
                "(refusing a forwarded token)"
            )

        return Delegation.from_claims(claims, audience)
