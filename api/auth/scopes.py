"""The admin:* invariant for agent tokens (synapse#31, from the #30 review).

An agent token holding `admin:*` can reach every /v1/admin/* route, including
resetting human passwords. No agent needs that, so no agent token may carry
it. One validator, used by every token-issuing path (the CLI and the admin
API) and by the startup check, so the rule can't drift between them.

"Grants admin" uses the wildcard rule the request path matches scopes with
(`_scope_matches`), so `*:*`, which that rule lets satisfy `admin:*`, is
refused too. `AuthContext.has_scope` ignores such scopes on agent tokens, so
one that reaches the table some other way still grants nothing.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.auth.dependency import _scope_matches
from api.models import Account, AgentToken

ADMIN_SCOPE = "admin:*"


def grants_admin(scope: str) -> bool:
    """True if `scope` is admin:* or a wildcard that matches it (`*:*`), or a
    bare `*`: it matches no two-part scope today only because of segment
    counting, and would grant any single-segment scope a route ever checks
    (Aegis, #34), so it's refused on intent."""
    return scope in (ADMIN_SCOPE, "*") or _scope_matches(scope, ADMIN_SCOPE)


def admin_scopes(scopes: Iterable[str]) -> list[str]:
    return [s for s in scopes if grants_admin(s)]


class AdminScopeRefused(ValueError):
    pass


def refuse_admin_scopes(scopes: Iterable[str]) -> None:
    """Raise AdminScopeRefused if any scope would grant admin:* to an agent."""
    bad = admin_scopes(scopes)
    if bad:
        raise AdminScopeRefused(
            f"Agent tokens may not carry admin scopes ({', '.join(bad)}); "
            "admin access is for humans in SYNAPSE_ADMIN_HANDLES"
        )


def unrevoked_admin_tokens(db: Session) -> list[tuple[str, str, list[str]]]:
    """Every unrevoked token that grants admin:*, as (token id, handle, scopes).

    Counts tokens on archived accounts too: unarchiving would bring them back.
    """
    rows = db.execute(
        select(AgentToken, Account.handle)
        .join(Account, Account.id == AgentToken.account_id)
        .where(AgentToken.revoked_at.is_(None))
    ).all()
    return [
        (str(tok.id), handle, admin_scopes(tok.scopes or []))
        for tok, handle in rows
        if admin_scopes(tok.scopes or [])
    ]
