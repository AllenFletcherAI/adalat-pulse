"""Operator token authentication and state-scoped authorization (RBAC) for Adalat-Pulse.

Each operator holds a personal bearer token tied to one or more partner states.
Only the SHA-256 hash of a token is stored. Read endpoints stay open; write endpoints
require a token, and the token's states must cover the courtroom being written.
"""

import hashlib
import secrets
from dataclasses import dataclass
from typing import FrozenSet, Optional

from fastapi import Header, HTTPException

from src.database import get_active_operator_by_hash

ALL_STATES = "*"


@dataclass(frozen=True)
class Operator:
    id: int
    name: str
    role: str
    states: FrozenSet[str]

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def can_write_state(self, state: str) -> bool:
        return self.is_admin or ALL_STATES in self.states or state in self.states


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token() -> str:
    return "adp_" + secrets.token_urlsafe(32)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


async def require_operator(authorization: Optional[str] = Header(default=None)) -> Operator:
    """FastAPI dependency: resolves the bearer token to an active operator or raises 401."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise _unauthorized("Operator token required.")
    token = authorization[7:].strip()
    if not token or len(token) > 256:
        raise _unauthorized("Operator token required.")
    row = get_active_operator_by_hash(hash_token(token))
    if not row:
        raise _unauthorized("Operator token is invalid or revoked.")
    states = frozenset(s.strip().upper() for s in row["states"].split(",") if s.strip())
    return Operator(id=row["id"], name=row["name"], role=row["role"], states=states)


def require_state_access(operator: Operator, state: str) -> None:
    if not operator.can_write_state(state):
        raise HTTPException(status_code=403, detail=f"Operator token is not authorized for state {state}.")


def require_admin(operator: Operator) -> None:
    if not operator.is_admin:
        raise HTTPException(status_code=403, detail="Admin operator token required.")
