"""Verify completed walks survive a restart without regressing to older results."""

from __future__ import annotations

from hashlib import sha256
from typing import Any

import pytest
from fakes import PET_ID, FakeCloud
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tryfi.client import client as client_module

ENTITY = "sensor.biscuit_last_completed_walk"
PET_KEY = sha256(PET_ID.encode()).hexdigest()
WALK = {
    "__typename": "Walk",
    "start": "2026-11-10T07:30:00Z",
    "end": "2026-11-10T07:50:00Z",
    "distance": 1030.5,
}
SAVED_WALK = {
    "started_at": "2026-11-10T07:30:00+00:00",
    "ended_at": "2026-11-10T07:50:00+00:00",
    "distance_m": 1030.5,
}


def _storage_key(entry: MockConfigEntry) -> str:
    return f"tryfi.{entry.entry_id}.walk_history"


@pytest.mark.parametrize("initial_feed", ["failure", "empty", "older", "same"])
async def test_cold_start_preserves_saved_walk_without_reobserving_it(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    cloud: FakeCloud,
    hass_storage: dict[str, Any],
    initial_feed: str,
) -> None:
    hass_storage[_storage_key(entry)] = {"version": 1, "data": {PET_KEY: SAVED_WALK}}
    if initial_feed == "failure":
        cloud.walk_history_fails = True
    if initial_feed == "older":
        cloud.walk_activities = [
            {**WALK, "start": "2026-11-10T06:00:00Z", "end": "2026-11-10T06:20:00Z"}
        ]
    if initial_feed == "same":
        cloud.walk_activities = [WALK]

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sensor = hass.states.get(ENTITY)
    assert sensor.state == SAVED_WALK["ended_at"]
    assert sensor.attributes["history_status"] == (
        "current" if initial_feed == "same" else "retained"
    )
    assert sensor.attributes["history_refresh_status"] == (
        "failed" if initial_feed == "failure" else "current"
    )
    assert "first_observed_at" not in sensor.attributes
    assert sensor.attributes["started_at"] == SAVED_WALK["started_at"]
    assert sensor.attributes["distance_m"] == SAVED_WALK["distance_m"]


async def test_newer_walk_is_saved_on_poll_and_used_after_reload(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    cloud: FakeCloud,
    hass_storage: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage_key = _storage_key(entry)
    cloud.walk_activities = [WALK]
    monkeypatch.setattr(client_module, "monotonic", lambda: 0.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[storage_key]["data"] == {PET_KEY: SAVED_WALK}

    cloud.walk_activities = [{"__typename": "Walk", "end": "2026-11-10T09:00:00Z"}]
    monkeypatch.setattr(client_module, "monotonic", lambda: 1800.0)
    await entry.runtime_data.async_refresh()
    assert "first_observed_at" in hass.states.get(ENTITY).attributes
    assert hass_storage[storage_key]["data"] == {
        PET_KEY: {
            "ended_at": "2026-11-10T09:00:00+00:00",
            "started_at": None,
            "distance_m": None,
        }
    }

    cloud.walk_activities = [WALK]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    sensor = hass.states.get(ENTITY)
    assert sensor.state == "2026-11-10T09:00:00+00:00"
    assert sensor.attributes["history_status"] == "retained"
    assert "started_at" not in sensor.attributes
    assert "distance_m" not in sensor.attributes


async def test_bad_saved_fields_do_not_block_live_results(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    cloud: FakeCloud,
    hass_storage: dict[str, Any],
) -> None:
    storage_key = _storage_key(entry)
    hass_storage[storage_key] = {
        "version": 1,
        "data": {
            PET_KEY: {
                **SAVED_WALK,
                "started_at": "2026-11-10T08:00:00+00:00",
                "distance_m": -1,
            },
            "bad_record": "bad",
            "non_text_timestamp": {"ended_at": 1},
            "out_of_range": {"ended_at": "0001-01-01T00:00:00+23:00"},
            "no_timezone": {"ended_at": "2026-11-10T07:50:00"},
        },
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sensor = hass.states.get(ENTITY)
    assert sensor.state == SAVED_WALK["ended_at"]
    assert "started_at" not in sensor.attributes
    assert "distance_m" not in sensor.attributes

    await hass.config_entries.async_remove(entry.entry_id)
    assert storage_key not in hass_storage


async def test_unsupported_storage_keeps_live_walk_and_does_not_overwrite_cache(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    cloud: FakeCloud,
    hass_storage: dict[str, Any],
) -> None:
    storage_key = _storage_key(entry)
    hass_storage[storage_key] = {"version": 2, "data": {}}
    cloud.walk_activities = [WALK]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == SAVED_WALK["ended_at"]
    assert hass_storage[storage_key]["version"] == 2


async def test_pet_removal_clears_saved_walk_from_complete_listing(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    cloud: FakeCloud,
    hass_storage: dict[str, Any],
) -> None:
    storage_key = _storage_key(entry)
    cloud.walk_activities = [WALK]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[storage_key]["data"] == {PET_KEY: SAVED_WALK}

    cloud.pet_present = False
    await entry.runtime_data.async_refresh()
    assert hass_storage[storage_key]["data"] == {}
