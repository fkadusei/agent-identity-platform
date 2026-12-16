"""Realm client/mapper reconciliation (S42): creates, updates, idempotent, no deletes."""
from __future__ import annotations

from app.api.realm_reconcile import reconcile_realm

TEMPLATE = {
    "clients": [
        {
            "clientId": "agent",
            "enabled": True,
            "publicClient": False,
            "clientAuthenticatorType": "client-jwt",
            "serviceAccountsEnabled": True,
            "standardFlowEnabled": False,
            "directAccessGrantsEnabled": False,
            "attributes": {"use.jwks.url": "true"},
            "protocolMappers": [
                {
                    "name": "aud-tools",
                    "protocol": "openid-connect",
                    "protocolMapper": "oidc-audience-mapper",
                    "config": {"included.custom.audience": "mcp-tools"},
                },
                {
                    "name": "tenant",
                    "protocol": "openid-connect",
                    "protocolMapper": "oidc-usermodel-attribute-mapper",
                    "config": {"claim.name": "tenant"},
                },
            ],
        },
        {
            "clientId": "portal",
            "enabled": True,
            "publicClient": False,
            "secret": "new-secret",
            "attributes": {"post.logout.redirect.uris": "+"},
        },
    ]
}


class FakeAdmin:
    def __init__(self, clients: dict | None = None, secrets: dict | None = None):
        self.clients: dict[str, dict] = clients or {}
        self.secrets: dict[str, str] = secrets or {}
        self.next_id = 1
        self.created: list[str] = []
        self.updated: list[str] = []
        self.mappers_created: list[str] = []
        self.mappers_updated: list[str] = []

    def find_client(self, client_id: str):
        return self.clients.get(client_id)

    def create_client(self, client: dict) -> None:
        cid = f"id-{self.next_id}"
        self.next_id += 1
        stored = {**client, "id": cid, "_mappers": list(client.get("protocolMappers") or [])}
        # Keycloak does not keep the plaintext secret in the client representation.
        if stored.get("secret"):
            self.secrets[cid] = stored.pop("secret")
        for m in stored["_mappers"]:
            if "id" not in m:
                m["id"] = f"m-{self.next_id}"
                self.next_id += 1
        stored.pop("protocolMappers", None)
        self.clients[client["clientId"]] = stored
        self.created.append(client["clientId"])

    def update_client(self, representation: dict) -> None:
        client_id = representation["clientId"]
        stored = self.clients[client_id]
        secret = representation.pop("secret", None)
        if secret:
            self.secrets[stored["id"]] = secret
        stored.update(representation)
        self.updated.append(client_id)

    def client_secret(self, internal_id: str):
        return self.secrets.get(internal_id)

    def mappers(self, internal_id: str):
        for c in self.clients.values():
            if c["id"] == internal_id:
                return c["_mappers"]
        return []

    def create_mapper(self, internal_id: str, mapper: dict) -> None:
        for c in self.clients.values():
            if c["id"] == internal_id:
                stored = {**mapper, "id": f"m-{self.next_id}"}
                self.next_id += 1
                c["_mappers"].append(stored)
                self.mappers_created.append(mapper["name"])
                return

    def update_mapper(self, internal_id: str, mapper: dict) -> None:
        for c in self.clients.values():
            if c["id"] == internal_id:
                c["_mappers"] = [
                    mapper if m["id"] == mapper["id"] else m for m in c["_mappers"]
                ]
                self.mappers_updated.append(mapper["name"])
                return


def test_missing_clients_and_their_mappers_are_created():
    admin = FakeAdmin()
    summary = reconcile_realm(TEMPLATE, admin)
    assert summary["clients_created"] == ["agent", "portal"]
    assert set(admin.clients) == {"agent", "portal"}
    # The new client has its mappers too.
    assert {m["name"] for m in admin.mappers(admin.clients["agent"]["id"])} == {
        "aud-tools",
        "tenant",
    }
    assert admin.secrets[admin.clients["portal"]["id"]] == "new-secret"


def test_a_second_run_is_a_no_op():
    admin = FakeAdmin()
    reconcile_realm(TEMPLATE, admin)
    admin.created.clear()
    admin.updated.clear()
    admin.mappers_created.clear()
    admin.mappers_updated.clear()
    summary = reconcile_realm(TEMPLATE, admin)
    assert summary == {
        "clients_created": [],
        "clients_updated": [],
        "mappers_created": [],
        "mappers_updated": [],
    }


def test_a_changed_client_setting_is_updated():
    admin = FakeAdmin(
        clients={
            "agent": {
                "id": "id-1",
                "clientId": "agent",
                "enabled": False,
                "publicClient": False,
                "attributes": {},
                "_mappers": [],
            }
        }
    )
    summary = reconcile_realm({"clients": [TEMPLATE["clients"][0]]}, admin)
    assert summary["clients_updated"] == ["agent"]
    assert admin.clients["agent"]["enabled"] is True
    assert admin.clients["agent"]["attributes"]["use.jwks.url"] == "true"
    assert set(summary["mappers_created"]) == {"agent:aud-tools", "agent:tenant"}


def test_a_changed_mapper_is_updated():
    admin = FakeAdmin(
        clients={
            "agent": {
                "id": "id-1",
                "clientId": "agent",
                "enabled": True,
                "publicClient": False,
                "clientAuthenticatorType": "client-jwt",
                "serviceAccountsEnabled": True,
                "standardFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "attributes": {"use.jwks.url": "true"},
                "_mappers": [
                    {
                        "id": "m-1",
                        "name": "tenant",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-usermodel-attribute-mapper",
                        "config": {"claim.name": "old"},
                    }
                ],
            }
        }
    )
    summary = reconcile_realm({"clients": [TEMPLATE["clients"][0]]}, admin)
    assert summary["mappers_updated"] == ["agent:tenant"]
    tenant = [m for m in admin.mappers("id-1") if m["name"] == "tenant"][0]
    assert tenant["config"]["claim.name"] == "tenant"


def test_a_rotated_client_secret_is_reconciled():
    admin = FakeAdmin(
        clients={
            "portal": {
                "id": "id-9",
                "clientId": "portal",
                "enabled": True,
                "publicClient": False,
                "attributes": {"post.logout.redirect.uris": "+"},
                "_mappers": [],
            }
        },
        secrets={"id-9": "old-secret"},
    )
    summary = reconcile_realm({"clients": [TEMPLATE["clients"][1]]}, admin)
    assert summary["clients_updated"] == ["portal"]
    assert admin.secrets["id-9"] == "new-secret"


def test_extra_keycloak_mapper_defaults_do_not_cause_churn():
    admin = FakeAdmin(
        clients={
            "agent": {
                "id": "id-1",
                "clientId": "agent",
                "enabled": True,
                "publicClient": False,
                "clientAuthenticatorType": "client-jwt",
                "serviceAccountsEnabled": True,
                "standardFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "attributes": {"use.jwks.url": "true"},
                "_mappers": [
                    {
                        "id": "m-a",
                        "name": "aud-tools",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-audience-mapper",
                        "config": {
                            "included.custom.audience": "mcp-tools",
                            "introspection.token.claim": "true",  # added by Keycloak
                        },
                    },
                    {
                        "id": "m-t",
                        "name": "tenant",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-usermodel-attribute-mapper",
                        "config": {"claim.name": "tenant", "introspection.token.claim": "true"},
                    },
                ],
            }
        }
    )
    summary = reconcile_realm({"clients": [TEMPLATE["clients"][0]]}, admin)
    assert summary["mappers_updated"] == []
    assert summary["mappers_created"] == []
