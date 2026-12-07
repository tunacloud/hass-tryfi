"""Preserve the most recent completed walk for each collar across reloads."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from hashlib import sha256

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.dt import parse_datetime

from .client import TryFiClient
from .client.models import CompletedWalk
from .const import DOMAIN

LOGGER = logging.getLogger(__name__)


def _key(pet_id: str) -> str:
    return sha256(pet_id.encode()).hexdigest()


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_datetime(value)
        if parsed is not None and parsed.tzinfo is not None:
            return parsed.astimezone(UTC)
    except (OverflowError, ValueError):
        return None
    return None


def _decode_walk(value: object) -> CompletedWalk | None:
    if not isinstance(value, dict):
        return None
    end = _timestamp(value.get("ended_at"))
    if end is None:
        return None
    start = _timestamp(value.get("started_at"))
    if start is not None and start > end:
        start = None
    distance = value.get("distance_m")
    if (
        not isinstance(distance, (int, float))
        or isinstance(distance, bool)
        or not 0 <= distance < float("inf")
    ):
        distance = None
    return CompletedWalk(start, end, distance)


class WalkHistoryStore:
    """Keep a local copy without storing a collar's coordinates or account data."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = Store[dict[str, dict[str, str | float | None]]](
            hass,
            1,
            f"{DOMAIN}.{entry_id}.walk_history",
            private=True,
            atomic_writes=True,
        )
        self._walks: dict[str, CompletedWalk] = {}
        self._save_enabled = True

    async def async_restore(self, client: TryFiClient) -> None:
        """Reconcile stored history before the coordinator publishes its data."""
        try:
            stored = await self._store.async_load()
        except (HomeAssistantError, KeyError, OSError, TypeError):
            # Live readings still work if the optional local cache is unreadable.
            LOGGER.warning("Unable to read saved TryFi walk history")
            self._save_enabled = False
            return
        if isinstance(stored, dict):
            self._walks = {
                key: walk
                for key, value in stored.items()
                if (walk := _decode_walk(value)) is not None
            }
        await self.async_update(client, restoring=True)

    async def async_update(
        self, client: TryFiClient, *, restoring: bool = False
    ) -> None:
        """Prefer live results at least as recent as the last known walk."""
        # An empty or partial account listing cannot prove that a collar is gone.
        walks = self._walks.copy()
        if client.listing_complete and (
            client.listed_pet_ids or client.listed_base_ids
        ):
            listed = {_key(pet_id) for pet_id in client.listed_pet_ids}
            walks = {key: walk for key, walk in walks.items() if key in listed}

        for pet in client.pets:
            key = _key(pet.pet_id)
            saved = walks.get(key)
            walk = pet.last_walk
            if saved is not None and (walk is None or saved.ended_at > walk.ended_at):
                walk = pet.last_walk = saved
                pet.walk_history_status = "retained"
                pet.walk_first_observed_at = None
            elif (
                restoring
                and saved is not None
                and walk is not None
                and saved.ended_at == walk.ended_at
            ):
                # Reconfirming a known completion at startup is not a new observation.
                pet.walk_first_observed_at = None
            if walk is not None:
                walks[key] = walk

        if walks == self._walks or not self._save_enabled:
            return
        self._walks = walks
        await self._store.async_save(
            {
                key: {
                    "ended_at": walk.ended_at.isoformat(),
                    "started_at": (
                        walk.started_at.isoformat() if walk.started_at else None
                    ),
                    "distance_m": walk.distance_m,
                }
                for key, walk in walks.items()
            }
        )

    async def async_remove(self) -> None:
        """Remove the saved walks when the account is removed from Home Assistant."""
        await self._store.async_remove()
