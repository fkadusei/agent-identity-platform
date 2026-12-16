"""Reconcile the live Keycloak realm's clients with the rendered realm template (S42).

The realm import is non-destructive (`--override=false`), which is what keeps
enrolled accounts across a `setup.sh` re-run — but it also means a change to
`realm.json.tmpl` never reaches an existing realm: a new client (S37's
`agent-specialist`), an updated mapper, or a rotated client secret is skipped
until the realm is deleted. This module closes that gap for **clients and their
protocol mappers**:

* a client in the template but not the realm is created;
* a client that exists is updated when its settings, attributes, mappers, or
  secret differ from the template;
* users, extra clients/mappers, roles and realm key providers are left alone.

It runs inside the API pod (`kubectl exec`, see `scripts/reconcile-realm.sh`)
using the least-privilege `platform-admin` service account (`manage-clients`),
with the rendered realm JSON on stdin. Idempotent: a second run reports no
changes and makes no writes. Prints one JSON summary line.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

import httpx

# Client fields copied from the template. `protocolMappers` and `secret` are
# handled separately; `id` belongs to the live realm.
_CLIENT_FIELDS = (
    "enabled",
    "protocol",
    "publicClient",
    "clientAuthenticatorType",
    "serviceAccountsEnabled",
    "standardFlowEnabled",
    "directAccessGrantsEnabled",
    "attributes",
    "description",
    "redirectUris",
    "webOrigins",
    "fullScopeAllowed",
)


class RealmAdmin:
    """Small Admin API wrapper (platform-admin client-credentials token)."""

    def __init__(
        self,
        *,
        issuer: str,
        admin_url: str,
        client_id: str,
        client_secret: str,
        client: Any | None = None,
    ) -> None:
        self._issuer = issuer.rstrip("/")
        self._admin_url = admin_url.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._client = client or httpx.Client()
        self._token: str | None = None

    def _headers(self) -> dict:
        if self._token is None:
            resp = self._client.post(
                f"{self._issuer}/protocol/openid-connect/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
                timeout=10,
            )
            resp.raise_for_status()
            self._token = resp.json()["access_token"]
        return {"Authorization": f"Bearer {self._token}"}

    def request(self, method: str, path: str, **kwargs) -> Any:
        resp = self._client.request(
            method,
            f"{self._admin_url}{path}",
            headers=self._headers(),
            timeout=15,
            **kwargs,
        )
        resp.raise_for_status()
        return resp

    def find_client(self, client_id: str) -> dict | None:
        clients = self.request("GET", "/clients", params={"clientId": client_id}).json()
        for client in clients:
            if client.get("clientId") == client_id:
                return client
        return None

    def create_client(self, client: dict) -> None:
        self.request("POST", "/clients", json=client)

    def update_client(self, representation: dict) -> None:
        self.request("PUT", f"/clients/{representation['id']}", json=representation)

    def client_secret(self, internal_id: str) -> str | None:
        try:
            body = self.request("GET", f"/clients/{internal_id}/client-secret").json()
        except Exception:  # noqa: BLE001 - not every client (or permission) reports it
            return None
        return body.get("value")

    def mappers(self, internal_id: str) -> list[dict]:
        return self.request("GET", f"/clients/{internal_id}/protocol-mappers/models").json()

    def create_mapper(self, internal_id: str, mapper: dict) -> None:
        self.request("POST", f"/clients/{internal_id}/protocol-mappers/models", json=mapper)

    def update_mapper(self, internal_id: str, mapper: dict) -> None:
        self.request(
            "PUT",
            f"/clients/{internal_id}/protocol-mappers/models/{mapper['id']}",
            json=mapper,
        )


def _desired_client(existing: dict, template: dict, current_secret: str | None) -> dict | None:
    """Return the merged client representation to PUT, or None if unchanged."""
    merged = dict(existing)
    changed = False
    for field in _CLIENT_FIELDS:
        if field not in template:
            continue
        if field == "attributes":
            desired = {**(existing.get("attributes") or {}), **(template.get("attributes") or {})}
        else:
            desired = template[field]
        if merged.get(field) != desired:
            merged[field] = desired
            changed = True
    template_secret = template.get("secret")
    if template_secret and current_secret is not None and current_secret != template_secret:
        merged["secret"] = template_secret
        changed = True
    return merged if changed else None


def _mapper_changed(existing: dict, template: dict) -> bool:
    """Compare only what the template specifies.

    Keycloak adds default keys to a mapper's config (e.g.
    `introspection.token.claim`), so an exact-dict comparison would rewrite every
    mapper on every run and never be idempotent.
    """
    if existing.get("protocolMapper") != template.get("protocolMapper"):
        return True
    if bool(existing.get("consentRequired")) != bool(template.get("consentRequired")):
        return True
    current = existing.get("config") or {}
    for key, value in (template.get("config") or {}).items():
        if key not in current or str(current[key]) != str(value):
            return True
    return False


def reconcile_realm(template: dict, admin: RealmAdmin) -> dict:
    """Ensure every template client + mapper exists and matches; never delete."""
    summary = {
        "clients_created": [],
        "clients_updated": [],
        "mappers_created": [],
        "mappers_updated": [],
    }
    for template_client in template.get("clients", []):
        client_id = template_client.get("clientId")
        if not client_id:
            continue
        existing = admin.find_client(client_id)
        if existing is None:
            admin.create_client(template_client)
            summary["clients_created"].append(client_id)
            existing = admin.find_client(client_id)
            if existing is None:
                raise RuntimeError(f"client {client_id} was created but cannot be read back")
        else:
            current_secret = (
                admin.client_secret(existing["id"]) if template_client.get("secret") else None
            )
            desired = _desired_client(existing, template_client, current_secret)
            if desired is not None:
                admin.update_client(desired)
                summary["clients_updated"].append(client_id)

        # Protocol mappers: ensure each template mapper exists and matches.
        current_mappers = {m.get("name"): m for m in admin.mappers(existing["id"])}
        template_mappers = template_client.get("protocolMappers") or []
        for template_mapper in template_mappers:
            name = template_mapper.get("name")
            current = current_mappers.get(name)
            if current is None:
                admin.create_mapper(existing["id"], template_mapper)
                summary["mappers_created"].append(f"{client_id}:{name}")
            elif _mapper_changed(current, template_mapper):
                updated = {**current, **template_mapper, "id": current["id"]}
                admin.update_mapper(existing["id"], updated)
                summary["mappers_updated"].append(f"{client_id}:{name}")
    return summary


def main(argv: list[str] | None = None) -> int:
    raw = sys.stdin.read()
    try:
        template = json.loads(raw)
    except ValueError as exc:
        print(f"realm JSON on stdin is invalid: {exc}", file=sys.stderr)
        return 2
    issuer = os.environ.get("KC_ISSUER", "http://keycloak:8080/realms/agent-platform").rstrip("/")
    realm = issuer.rsplit("/realms/", 1)[-1]
    admin_url = os.environ.get(
        "KEYCLOAK_ADMIN_URL",
        issuer.replace("/realms/", "/admin/realms/"),
    ).rstrip("/")
    # The Admin API URL in the deployment points at the realm URL; derive the
    # realm-scoped admin base from it + the realm name.
    if not admin_url.endswith(f"/{realm}"):
        admin_url = f"{admin_url}/{realm}"
    admin = RealmAdmin(
        issuer=issuer,
        admin_url=admin_url,
        client_id=os.environ.get("ADMIN_CLIENT_ID", "platform-admin"),
        client_secret=os.environ.get("ADMIN_CLIENT_SECRET", ""),
    )
    try:
        summary = reconcile_realm(template, admin)
    except Exception as exc:  # noqa: BLE001 - clear one-line failure for the operator
        print(f"realm reconciliation failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
