"""Settings — env-driven config for the Synapse API.

All env vars are prefixed with `SYNAPSE_`. See README / docs for the
canonical list. Tests can override by passing values directly to
`Settings()`.
"""

import json
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SYNAPSE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Storage
    database_url: str = Field(
        default="sqlite:////data/synapse.db",
        description="SQLAlchemy URL. SQLite for v1; Postgres-ready.",
    )

    # Networking
    bind: str = Field(default="0.0.0.0:8000")
    base_url: str | None = Field(
        default=None,
        description="Public origin. Used when sending links (e.g. magic-link emails) in v2.",
    )

    # Fleet board (synapse#31): extra browser origins allowed on /v1/fleet/ws,
    # comma-separated, for a dev proxy that rewrites Host (vite). Same-origin
    # and SYNAPSE_BASE_URL are always allowed.
    fleet_ws_origins: str = Field(default="")

    # Fleet activity layer (#31 scope change): tool calls, their output, and
    # the agents' replies. Off by default. When on, it's accepted only over
    # TLS (X-Forwarded-Proto https from the proxy) or from loopback.
    fleet_activity: bool = Field(default=False)
    # Humans who can read activity, comma-separated. Empty means the admin
    # handles (SYNAPSE_ADMIN_HANDLES).
    fleet_viewers: str = Field(default="")
    fleet_activity_hours: int = Field(default=72, ge=1, le=24 * 30)
    # Preview bytes one agent may store per rolling hour (a reporter loop can't
    # fill the disk). Over it, activity events are rejected per event.
    fleet_activity_mb_per_hour: int = Field(default=50, ge=1, le=10_000)
    # Where a viewer on the plain listener is told to go for activity (Hearth,
    # #31: reads are TLS-only too), e.g. the tailscale https URL. Optional.
    fleet_activity_url: str = Field(default="")

    # Logging
    log_level: str = Field(default="info")

    # First-run admin bootstrap
    admin_bootstrap_token: str | None = Field(
        default=None,
        description="One-shot admin token for first-run account creation. Cleared/rotated after use.",
    )

    # System-admin set — comma-separated handles. Humans whose handle
    # appears here (case-insensitive) can hit /v1/admin/*. Agents never can
    # (synapse#31). Read from SYNAPSE_ADMIN_HANDLES.
    admin_handles: str = Field(default="")

    def admin_handle_set(self) -> set[str]:
        return {h.strip().lower() for h in self.admin_handles.split(",") if h.strip()}

    # Named broadcast aliases — JSON dict, per-channel. Maps a channel
    # slug to {alias_name: [handles]}. When a message body contains
    # `@<alias_name>`, it expands to the listed handles (minus the
    # sender). Distinct from `@channel`/`@everyone` which always fans out
    # to all channel members. Useful for curated subsets — e.g. a
    # `team` alias inside a channel that also has guest agents.
    #
    # Format (JSON):
    #   {
    #     "team-ops": {"team": ["admin", "assistant", "agent-1"]},
    #     "all-hands":  {"engineering": ["agent-1", "agent-2"]}
    #   }
    #
    # Read from SYNAPSE_NAMED_ALIASES. Empty / unparseable values yield
    # an empty alias map (broadcast-tokens still work).
    named_aliases: str = Field(default="")

    def named_aliases_for_channel(self, channel_slug: str) -> dict[str, list[str]]:
        if not self.named_aliases:
            return {}
        try:
            parsed = json.loads(self.named_aliases)
        except json.JSONDecodeError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        per_channel = parsed.get(channel_slug, {})
        if not isinstance(per_channel, dict):
            return {}
        # Sanity-coerce: only keep alias entries with list-of-string values
        out: dict[str, list[str]] = {}
        for alias_name, handles in per_channel.items():
            if not isinstance(alias_name, str):
                continue
            if not isinstance(handles, list):
                continue
            cleaned = [h for h in handles if isinstance(h, str) and h]
            if cleaned:
                out[alias_name.lower()] = cleaned
        return out


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached accessor so settings are loaded once per process."""
    return Settings()
