"""The Better Rail integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import CONF_DESTINATION, CONF_START, DOMAIN
from .coordinator import (
    BetterRailConfigEntry,
    BetterRailCoordinator,
    BetterRailServiceStatusCoordinator,
)
from .stations import get_stations

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]


@dataclass
class _SharedRuntime:
    """Domain-wide state shared across Better Rail route entries."""

    status_coordinator: BetterRailServiceStatusCoordinator
    entry_ids: set[str] = field(default_factory=set)
    initial_refresh: asyncio.Task[None] | None = None


async def _async_acquire_status_coordinator(
    hass: HomeAssistant, entry_id: str
) -> BetterRailServiceStatusCoordinator:
    """Return the shared service-status coordinator, starting it on first entry."""
    shared: _SharedRuntime | None = hass.data.get(DOMAIN)
    if shared is None:
        status_coordinator = BetterRailServiceStatusCoordinator(hass)
        shared = _SharedRuntime(
            status_coordinator=status_coordinator,
            # Use async_refresh rather than async_config_entry_first_refresh so a
            # transient /service-status outage never blocks route timetables from loading.
            initial_refresh=hass.async_create_task(status_coordinator.async_refresh()),
        )
        hass.data[DOMAIN] = shared
    shared.entry_ids.add(entry_id)
    if shared.initial_refresh is not None:
        await shared.initial_refresh
        shared.initial_refresh = None
    return shared.status_coordinator


async def _async_release_status_coordinator(
    hass: HomeAssistant, entry_id: str
) -> None:
    """Release the shared service-status coordinator when the last entry unloads."""
    shared: _SharedRuntime | None = hass.data.get(DOMAIN)
    if shared is None:
        return
    shared.entry_ids.discard(entry_id)
    if not shared.entry_ids:
        hass.data.pop(DOMAIN, None)
        await shared.status_coordinator.async_shutdown()


async def async_setup_entry(hass: HomeAssistant, entry: BetterRailConfigEntry) -> bool:
    """Set up Better Rail from a config entry."""
    await hass.async_add_executor_job(get_stations)
    status_coordinator = await _async_acquire_status_coordinator(hass, entry.entry_id)
    coordinator = BetterRailCoordinator(
        hass,
        entry,
        entry.data[CONF_START],
        entry.data[CONF_DESTINATION],
        status_coordinator,
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await _async_release_status_coordinator(hass, entry.entry_id)
        raise

    entry.async_on_unload(coordinator.async_subscribe_status_updates())
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BetterRailConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await _async_release_status_coordinator(hass, entry.entry_id)
    return unloaded
