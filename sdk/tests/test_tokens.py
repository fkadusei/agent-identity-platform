"""Token verification: signature, issuer, audience, and issued-to (azp)."""
from __future__ import annotations

import pytest

from agentnhi import Settings, TokenRejected, TokenVerifier
from agentnhi.tokens import Delegation
from tests.constants import AGENT, AUDIENCE, ISSUER, OTHER_AGENT, SPECIALIST


def verifier(resolver, **settings):
    base = dict(keycloak_issuer=ISSUER, audience=AUDIENCE, trusted_workload=AGENT)
    base.update(settings)
    return TokenVerifier(Settings(**base), signing_key_resolver=resolver)


def test_valid_token_yields_delegation(resolver, make_token):
    token = make_token()
    d = verifier(resolver).verify(token)
    assert isinstance(d, Delegation)
    assert d.user == "alice"
    assert d.workload == AGENT
    assert d.audience == AUDIENCE


def test_user_falls_back_to_subject_when_no_username(resolver, make_token):
    token = make_token(preferred_username=None)
    assert verifier(resolver).verify(token).user == "user-123"


def test_roles_are_extracted_from_realm_access(resolver, make_token):
    token = make_token(realm_access={"roles": ["support_rep", "privacy"]})
    assert verifier(resolver).verify(token).roles == ("support_rep", "privacy")


def test_roles_default_to_empty(resolver, make_token):
    assert verifier(resolver).verify(make_token()).roles == ()


def test_tenant_is_extracted_from_the_token(resolver, make_token):
    assert verifier(resolver).verify(make_token(tenant="acme")).tenant == "acme"


def test_tenant_defaults_to_none(resolver, make_token):
    # No tenant claim -> an unscoped identity, which policy denies.
    assert verifier(resolver).verify(make_token()).tenant is None


def test_wrong_audience_is_rejected(resolver, make_token):
    token = make_token(aud="some-other-service")
    with pytest.raises(TokenRejected, match="audience"):
        verifier(resolver).verify(token)


def test_forwarded_token_is_rejected_by_azp(resolver, make_token):
    token = make_token(azp=OTHER_AGENT)
    with pytest.raises(TokenRejected, match="issued to"):
        verifier(resolver).verify(token)


def test_azp_check_is_skipped_when_not_configured(resolver, make_token):
    token = make_token(azp=OTHER_AGENT)
    d = verifier(resolver, trusted_workload=None).verify(token)
    assert d.workload == OTHER_AGENT


def test_expired_token_is_rejected(resolver, make_token):
    token = make_token(exp=1, iat=1)
    with pytest.raises(TokenRejected):
        verifier(resolver).verify(token)


def test_wrong_issuer_is_rejected(resolver, make_token):
    token = make_token(iss="http://evil.example/realms/x")
    with pytest.raises(TokenRejected):
        verifier(resolver).verify(token)


def test_bad_signature_is_rejected(make_token):
    token = make_token()
    from cryptography.hazmat.primitives.asymmetric import ec

    other = ec.generate_private_key(ec.SECP384R1()).public_key()
    with pytest.raises(TokenRejected, match="invalid token"):
        TokenVerifier(
            Settings(keycloak_issuer=ISSUER, audience=AUDIENCE, trusted_workload=AGENT),
            signing_key_resolver=lambda _t: other,
        ).verify(token)


def _declared_alg(alg: str, **claims) -> str:
    """A token whose header names `alg`, with a placeholder signature.

    The allow-list is checked before the signature, so this proves a disallowed
    algorithm is refused without minting a weak key: a P-256 key is itself below
    the P-384 floor the platform now enforces.
    """
    import base64
    import json

    def b64(obj) -> str:
        raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{b64({'alg': alg, 'typ': 'JWT'})}.{b64(claims)}.{b64(b'placeholder')}"


def test_es256_token_is_rejected(resolver):
    with pytest.raises(TokenRejected, match="invalid token"):
        verifier(resolver).verify(_declared_alg("ES256", sub="user-123", aud=AUDIENCE))


def test_rs256_token_is_rejected(resolver):
    with pytest.raises(TokenRejected, match="invalid token"):
        verifier(resolver).verify(_declared_alg("RS256", sub="user-123", aud=AUDIENCE))


def test_missing_audience_config_is_an_error(resolver, make_token):
    with pytest.raises(TokenRejected, match="no expected audience"):
        TokenVerifier(
            Settings(keycloak_issuer=ISSUER, audience="", trusted_workload=AGENT),
            signing_key_resolver=resolver,
        ).verify(make_token())


# --- delegation chain and multiple trusted agents (S37, ADR-0017) -------------


def test_a_direct_call_has_one_actor(resolver, make_token):
    d = verifier(resolver).verify(make_token())
    assert d.actors == (AGENT,)


def test_a_nested_act_chain_is_exposed_as_actors(resolver, make_token):
    token = make_token(
        azp=AGENT,
        act={"sub": SPECIALIST, "act": {"sub": AGENT}},
    )
    d = verifier(resolver).verify(token)
    assert d.workload == SPECIALIST
    assert d.actors == (SPECIALIST, AGENT)


def test_multiple_trusted_workloads_are_accepted(resolver, make_token):
    v = verifier(resolver, trusted_workload=AGENT, trusted_workloads=(SPECIALIST,))
    d = v.verify(make_token(azp=SPECIALIST))
    assert d.workload == SPECIALIST


def test_workloads_outside_the_trusted_set_are_still_rejected(resolver, make_token):
    v = verifier(resolver, trusted_workload=AGENT, trusted_workloads=(SPECIALIST,))
    with pytest.raises(TokenRejected, match="issued to"):
        v.verify(make_token(azp=OTHER_AGENT))
