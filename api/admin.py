"""Admin CLI — invoked via `python -m api.admin <subcommand> [options]`.

Wrapped by scripts/bootstrap.sh so admins run e.g.:

    ./scripts/bootstrap.sh add-account --kind human --handle admin \
        --display-name "Admin" --password "..."

Subcommands:
    init                    run alembic upgrade head explicitly
    add-account             create a human or agent account
    seed-channel            create a channel
    add-member              add an account to a channel
    issue-token             issue a bearer token for an agent (raw printed once)
    revoke-token            revoke an agent token by id
    list-accounts           list all accounts (handle, kind, archived)
    list-channels           list all channels
    list-tokens             list tokens for an agent (no raw values; only metadata)
    check-admin-scopes      exit 1 if any unrevoked agent token grants admin:* (the API won't start)
    check-db                the database's dialect and, on SQLite, auto_vacuum and journal mode

All commands operate against the engine configured by SYNAPSE_DATABASE_URL.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from typing import Any

from sqlalchemy import select

from api.auth.passwords import hash_password
from api.auth.scopes import AdminScopeRefused, refuse_admin_scopes, unrevoked_admin_tokens
from api.auth.tokens import generate_token, sha256_hash
from api.db import SessionFactory, engine
from api.models import (
    Account,
    AgentToken,
    Channel,
    ChannelMembership,
)


# --- Helpers -----------------------------------------------------------


def _print(payload: Any) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _account_by_handle(session, handle: str) -> Account:
    acc = session.execute(
        select(Account).where(Account.handle == handle)
    ).scalar_one_or_none()
    if acc is None:
        raise SystemExit(f"No account with handle {handle!r}")
    return acc


def _channel_by_slug(session, slug: str) -> Channel:
    ch = session.execute(
        select(Channel).where(Channel.slug == slug)
    ).scalar_one_or_none()
    if ch is None:
        raise SystemExit(f"No channel with slug {slug!r}")
    return ch


# --- Commands ----------------------------------------------------------


def cmd_init(_args: argparse.Namespace) -> int:
    """Run alembic upgrade head explicitly. (Container entrypoint already does this.)"""
    from alembic import command as alembic_cmd
    from alembic.config import Config

    cfg = Config("alembic.ini")
    alembic_cmd.upgrade(cfg, "head")
    print("Schema is at head.")
    return 0


def cmd_add_account(args: argparse.Namespace) -> int:
    if args.kind not in ("human", "agent"):
        raise SystemExit("--kind must be 'human' or 'agent'")
    if args.kind == "human" and not args.password:
        raise SystemExit("--password is required for human accounts")
    if args.kind == "agent" and args.password:
        raise SystemExit("Agents don't have passwords; they use bearer tokens")

    handle = args.handle.lower()
    with SessionFactory() as session:
        existing = session.execute(
            select(Account).where(Account.handle == handle)
        ).scalar_one_or_none()
        if existing is not None:
            raise SystemExit(f"Account with handle {handle!r} already exists")

        acc = Account(
            kind=args.kind,
            handle=handle,
            display_name=args.display_name or handle,
            email=args.email,
            password_hash=hash_password(args.password) if args.password else None,
        )
        session.add(acc)
        session.commit()

        _print(
            {
                "id": str(acc.id),
                "handle": acc.handle,
                "kind": acc.kind,
                "display_name": acc.display_name,
            }
        )
    return 0


def cmd_seed_channel(args: argparse.Namespace) -> int:
    slug = args.slug.lower()
    with SessionFactory() as session:
        existing = session.execute(
            select(Channel).where(Channel.slug == slug)
        ).scalar_one_or_none()
        if existing is not None:
            raise SystemExit(f"Channel {slug!r} already exists")

        ch = Channel(
            slug=slug,
            name=args.name,
            description=args.description,
            kind=args.kind,
        )
        session.add(ch)
        session.commit()

        _print({"id": str(ch.id), "slug": ch.slug, "name": ch.name, "kind": ch.kind})
    return 0


def cmd_add_member(args: argparse.Namespace) -> int:
    if args.role not in ("admin", "member", "read_only"):
        raise SystemExit("--role must be 'admin', 'member', or 'read_only'")

    with SessionFactory() as session:
        acc = _account_by_handle(session, args.handle.lower())
        ch = _channel_by_slug(session, args.channel.lower())

        existing = session.get(ChannelMembership, (acc.id, ch.id))
        if existing is not None:
            raise SystemExit(
                f"{acc.handle!r} is already a member of {ch.slug!r} (role={existing.role})"
            )

        session.add(
            ChannelMembership(account_id=acc.id, channel_id=ch.id, role=args.role)
        )
        session.commit()

        _print(
            {
                "account": acc.handle,
                "channel": ch.slug,
                "role": args.role,
            }
        )
    return 0


def cmd_issue_token(args: argparse.Namespace) -> int:
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    if not scopes:
        raise SystemExit("--scopes must be a non-empty comma-separated list")
    try:
        refuse_admin_scopes(scopes)
    except AdminScopeRefused as e:
        raise SystemExit(str(e)) from None

    with SessionFactory() as session:
        acc = _account_by_handle(session, args.account.lower())
        if acc.kind != "agent":
            raise SystemExit(f"{acc.handle!r} is not an agent (kind={acc.kind})")

        raw = generate_token()
        tok = AgentToken(
            account_id=acc.id,
            token_hash=sha256_hash(raw),
            scopes=scopes,
        )
        session.add(tok)
        session.commit()

        _print(
            {
                "id": str(tok.id),
                "account": acc.handle,
                "scopes": scopes,
                "token": raw,
                "_warning": "This is the only time the raw token is shown. Store it now.",
            }
        )
    return 0


def cmd_onboard_agent(args: argparse.Namespace) -> int:
    """One-shot agent onboarding: create the account (if needed), join each
    channel, and issue a token whose scopes are auto-built from those channels.

    Collapses the add-account -> add-member(xN) -> issue-token sequence — and the
    hand-built `channel:<slug>:read,channel:<slug>:post` scope strings — into a
    single command, keeping membership and token scope in lockstep by construction
    (the two-gate mismatch that bites first-time onboarders).

    Re-runnable: an existing account or membership is reused rather than erroring,
    so re-running with a fuller --channels list grants the new channels and issues
    a fresh token covering all of them.
    """
    handle = args.handle.lower()
    channels = [c.strip().lower() for c in args.channels.split(",") if c.strip()]
    if not channels:
        raise SystemExit("--channels must be a non-empty comma-separated list of slugs")

    verbs = ["read"] if args.read_only else ["read", "post"]
    member_role = "read_only" if args.read_only else "member"

    with SessionFactory() as session:
        # Resolve every channel up front so a bad slug fails before any writes.
        resolved = [_channel_by_slug(session, slug) for slug in channels]

        acc = session.execute(
            select(Account).where(Account.handle == handle)
        ).scalar_one_or_none()
        account_created = False
        if acc is None:
            acc = Account(
                kind="agent",
                handle=handle,
                display_name=args.display_name or handle,
            )
            session.add(acc)
            session.flush()  # need acc.id for memberships + token
            account_created = True
        elif acc.kind != "agent":
            raise SystemExit(f"{handle!r} exists but is not an agent (kind={acc.kind})")

        joined: list[str] = []
        already: list[str] = []
        scopes: list[str] = []
        for ch in resolved:
            existing = session.get(ChannelMembership, (acc.id, ch.id))
            if existing is None:
                session.add(
                    ChannelMembership(
                        account_id=acc.id, channel_id=ch.id, role=member_role
                    )
                )
                joined.append(ch.slug)
            else:
                already.append(f"{ch.slug}({existing.role})")
            scopes.extend(f"channel:{ch.slug}:{verb}" for verb in verbs)

        try:
            refuse_admin_scopes(scopes)
        except AdminScopeRefused as e:
            raise SystemExit(str(e)) from None
        raw = generate_token()
        session.add(
            AgentToken(account_id=acc.id, token_hash=sha256_hash(raw), scopes=scopes)
        )
        session.commit()

        _print(
            {
                "handle": acc.handle,
                "account_created": account_created,
                "channels_joined": joined,
                "channels_already_member": already,
                "token_scopes": scopes,
                "token": raw,
                "_warning": "This is the only time the raw token is shown. Store it now.",
                "_next": (
                    "Wire the client on the agent's box with this token. MS4CC "
                    "reference client, from its checkout: `./orchestrator/.venv/bin/python -m "
                    "orchestrator.integrations.synapse setup` — base_url=<this server>, "
                    f"handle={acc.handle}, channels={','.join(channels)}."
                ),
            }
        )
    return 0


def cmd_set_push(args: argparse.Namespace) -> int:
    """Enable opt-in @-mention push for an account.

    Agents: webhook URL required, secret auto-generated if not provided
    (printed once on stdout). Humans: webhook + secret are forced null;
    only the on/off flag is meaningful for them (drives browser
    notification on the existing WS event).
    """
    with SessionFactory() as session:
        acc = _account_by_handle(session, args.account.lower())

        raw_secret_to_print: str | None = None

        if acc.kind == "agent":
            if not args.webhook_url:
                raise SystemExit(
                    f"--webhook-url required when enabling push for an agent ({acc.handle!r})"
                )
            if args.secret is None:
                raw_secret_to_print = generate_token()
            else:
                raw_secret_to_print = args.secret
            # v1: store plaintext (HMAC signing requires the raw value).
            # v2: encrypt at rest with a server-side key.
            acc.push_webhook_secret = raw_secret_to_print
            acc.push_webhook_url = args.webhook_url
        else:
            acc.push_webhook_url = None
            acc.push_webhook_secret = None

        acc.push_enabled = True
        session.commit()

        out = {
            "account": acc.handle,
            "enabled": True,
            "webhook_url": acc.push_webhook_url,
            "has_secret": acc.push_webhook_secret is not None,
        }
        if raw_secret_to_print is not None:
            out["secret"] = raw_secret_to_print
            out["_warning"] = (
                "This is the only time the raw secret is shown. Store it now."
            )
        _print(out)
    return 0


def cmd_disable_push(args: argparse.Namespace) -> int:
    with SessionFactory() as session:
        acc = _account_by_handle(session, args.account.lower())
        acc.push_enabled = False
        acc.push_webhook_url = None
        acc.push_webhook_secret = None
        session.commit()
        _print(
            {
                "account": acc.handle,
                "enabled": False,
                "webhook_url": None,
                "has_secret": False,
            }
        )
    return 0


def cmd_revoke_token(args: argparse.Namespace) -> int:
    try:
        tid = uuid.UUID(args.id)
    except ValueError:
        raise SystemExit(f"Not a valid UUID: {args.id!r}")

    with SessionFactory() as session:
        tok = session.get(AgentToken, tid)
        if tok is None:
            raise SystemExit(f"No token with id {tid}")
        if tok.revoked_at is not None:
            raise SystemExit("Token already revoked")

        from datetime import datetime, timezone

        tok.revoked_at = datetime.now(tz=timezone.utc)
        session.commit()
        _print({"id": str(tok.id), "revoked_at": tok.revoked_at.isoformat()})
    return 0


def cmd_list_accounts(_args: argparse.Namespace) -> int:
    with SessionFactory() as session:
        rows = session.execute(select(Account).order_by(Account.handle)).scalars().all()
        _print(
            [
                {
                    "id": str(a.id),
                    "handle": a.handle,
                    "kind": a.kind,
                    "display_name": a.display_name,
                    "archived": a.archived_at is not None,
                }
                for a in rows
            ]
        )
    return 0


def cmd_list_channels(_args: argparse.Namespace) -> int:
    with SessionFactory() as session:
        rows = session.execute(select(Channel).order_by(Channel.slug)).scalars().all()
        _print(
            [
                {
                    "id": str(c.id),
                    "slug": c.slug,
                    "name": c.name,
                    "kind": c.kind,
                    "archived": c.archived_at is not None,
                }
                for c in rows
            ]
        )
    return 0


def cmd_list_tokens(args: argparse.Namespace) -> int:
    with SessionFactory() as session:
        acc = _account_by_handle(session, args.account.lower())
        rows = (
            session.execute(
                select(AgentToken)
                .where(AgentToken.account_id == acc.id)
                .order_by(AgentToken.created_at)
            )
            .scalars()
            .all()
        )
        _print(
            [
                {
                    "id": str(t.id),
                    "scopes": t.scopes,
                    "created_at": t.created_at.isoformat() if t.created_at else None,
                    "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None,
                    "revoked_at": t.revoked_at.isoformat() if t.revoked_at else None,
                }
                for t in rows
            ]
        )
    return 0


# --- Argparse wiring ---------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="synapse-admin", description="Synapse admin CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Run alembic upgrade head explicitly").set_defaults(
        fn=cmd_init
    )

    sp = sub.add_parser("add-account", help="Create a human or agent account")
    sp.add_argument("--kind", required=True, choices=["human", "agent"])
    sp.add_argument("--handle", required=True)
    sp.add_argument("--display-name")
    sp.add_argument("--email")
    sp.add_argument("--password")
    sp.set_defaults(fn=cmd_add_account)

    sp = sub.add_parser("seed-channel", help="Create a channel")
    sp.add_argument("slug")
    sp.add_argument("name")
    sp.add_argument("--description")
    sp.add_argument(
        "--kind", default="public", choices=["public", "private", "dm"]
    )
    sp.set_defaults(fn=cmd_seed_channel)

    sp = sub.add_parser("add-member", help="Add an account to a channel")
    sp.add_argument("handle")
    sp.add_argument("channel")
    sp.add_argument(
        "--role", default="member", choices=["admin", "member", "read_only"]
    )
    sp.set_defaults(fn=cmd_add_member)

    sp = sub.add_parser("issue-token", help="Issue an agent bearer token")
    sp.add_argument("--account", required=True, help="Agent handle")
    sp.add_argument(
        "--scopes",
        required=True,
        help="Comma-separated, e.g. 'channel:team-ops:read,channel:team-ops:post'",
    )
    sp.set_defaults(fn=cmd_issue_token)

    sp = sub.add_parser(
        "onboard-agent",
        help="One-shot: create an agent + join channels + issue a scoped token",
    )
    sp.add_argument("--handle", required=True, help="Agent handle")
    sp.add_argument("--display-name")
    sp.add_argument(
        "--channels",
        required=True,
        help="Comma-separated channel slugs to join + scope the token for",
    )
    sp.add_argument(
        "--read-only",
        action="store_true",
        help="Grant read-only (read scope + read_only membership); default is read+post",
    )
    sp.set_defaults(fn=cmd_onboard_agent)

    sp = sub.add_parser("revoke-token", help="Revoke an agent token")
    sp.add_argument("--id", required=True)
    sp.set_defaults(fn=cmd_revoke_token)

    sub.add_parser("list-accounts", help="List all accounts").set_defaults(
        fn=cmd_list_accounts
    )
    sub.add_parser("list-channels", help="List all channels").set_defaults(
        fn=cmd_list_channels
    )

    sp = sub.add_parser("list-tokens", help="List tokens for an agent")
    sp.add_argument("--account", required=True)
    sp.set_defaults(fn=cmd_list_tokens)

    sp = sub.add_parser(
        "set-push",
        help="Configure opt-in @-mention push for an account (Phase 1 #4)",
    )
    sp.add_argument("--account", required=True, help="Account handle")
    sp.add_argument(
        "--webhook-url",
        help="Required for agents enabling push. URL Synapse POSTs to on @-mention.",
    )
    sp.add_argument(
        "--secret",
        help="Optional. If omitted, server generates one and prints once.",
    )
    sp.set_defaults(fn=cmd_set_push)

    sp = sub.add_parser(
        "disable-push",
        help="Turn off opt-in @-mention push for an account (clears webhook+secret)",
    )
    sp.add_argument("--account", required=True)
    sp.set_defaults(fn=cmd_disable_push)

    sub.add_parser(
        "check-db",
        help="Show the database dialect, and on SQLite auto_vacuum and journal mode",
    ).set_defaults(fn=cmd_check_db)

    sub.add_parser(
        "check-admin-scopes",
        help="Exit 1 if any unrevoked agent token grants admin:* (the API refuses to start)",
    ).set_defaults(fn=cmd_check_admin_scopes)

    return p


def cmd_check_admin_scopes(_args: argparse.Namespace) -> int:
    """The same check the API runs at startup, runnable before a deploy."""
    with SessionFactory() as session:
        bad = unrevoked_admin_tokens(session)
    _print(
        {
            "ok": not bad,
            "admin_tokens": [
                {"id": tid, "account": handle, "scopes": scopes}
                for tid, handle, scopes in bad
            ],
        }
    )
    return 1 if bad else 0


def cmd_check_db(_args: argparse.Namespace) -> int:
    """Shows whether the hourly Fleet prune can give space back: SQLite needs
    auto_vacuum=INCREMENTAL (2), set once with a VACUUM at deploy."""
    from sqlalchemy import text

    with SessionFactory() as session:
        dialect = session.get_bind().dialect.name
        out: dict[str, Any] = {"dialect": dialect}
        if dialect == "sqlite":
            av = session.execute(text("PRAGMA auto_vacuum")).scalar()
            out["auto_vacuum"] = {0: "none", 1: "full", 2: "incremental"}.get(av, av)
            out["journal_mode"] = session.execute(text("PRAGMA journal_mode")).scalar()
            out["freelist_pages"] = session.execute(text("PRAGMA freelist_count")).scalar()
    _print(out)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
