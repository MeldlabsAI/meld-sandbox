"""Community Edition authentication: bearer API keys mapped to workspaces/orgs."""
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException

from . import config

DEFAULT_SCOPES = frozenset({
    "environments:read", "environments:write", "toolbox",
    "snapshots:read", "snapshots:write",
    "images:read", "images:write",
    "volumes:read", "volumes:write",
    "secrets:read", "secrets:write",
    "pools:write",
})


@dataclass
class Principal:
    org: str
    scopes: frozenset = DEFAULT_SCOPES
    auth: str = "api_key"

    def require(self, scope: str):
        if scope not in self.scopes:
            raise HTTPException(403, f"missing scope {scope}")

    def public(self):
        return {
            "org_id": self.org,
            "auth": self.auth,
            "scopes": sorted(self.scopes),
        }


class Identity:
    def __init__(self, db=None):
        self.db = db

    def cached(self, authorization: str) -> Optional[Principal]:
        if not authorization.startswith("Bearer "):
            return None
        token = authorization[7:].strip()
        org = config.API_KEYS.get(token)
        if not org:
            return None
        return Principal(org=org)

    def authenticate(self, authorization: str) -> Principal:
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer credential")
        token = authorization[7:].strip()
        org = config.API_KEYS.get(token)
        if not org:
            raise HTTPException(401, "invalid credential")
        return Principal(org=org)
