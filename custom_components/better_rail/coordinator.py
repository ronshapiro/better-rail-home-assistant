"""DataUpdateCoordinators for the Better Rail integration."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    ISRAEL_TZ,
    AffectedTrain,
    BetterRailApi,
    BetterRailError,
    Journey,
    ServiceStatus,
    StationDeparture,
)
from .const import (
    DELAY_WATCH_WINDOW,
    DEPARTURES_COUNT,
    DOMAIN,
    SCAN_INTERVAL_FAR,
    SCAN_INTERVAL_IDLE,
    SCAN_INTERVAL_IMMINENT,
    SCAN_INTERVAL_SERVICE_STATUS,
    SCAN_INTERVAL_SOON,
)
from .status import (
    RouteTrainDisruption,
    overlay_service_status,
    route_train_disruptions,
    train_matches_departure,
)

_LOGGER = logging.getLogger(__name__)

type BetterRailConfigEntry = ConfigEntry[BetterRailCoordinator]

# Retain baseline departures long enough to recover vanished trains and attach
# route departure times to in-flight trains that stop early mid-journey.
KNOWN_JOURNEY_RETENTION = timedelta(hours=6)


def is_upcoming(journey: Journey, now: datetime) -> bool:
    """Return whether the train has not left its origin yet.

    A reported delay pushes back the moment the train actually leaves, so the
    journey stays upcoming until its scheduled departure plus that delay. A
    negative delay is ignored so an early running train does not disappear
    before its scheduled time.
    """
    return journey.departure + timedelta(minutes=max(journey.delay, 0)) >= now


# (time before the scheduled departure, polling interval from then on)
_TIERS = (
    (timedelta(hours=3), SCAN_INTERVAL_FAR),
    (timedelta(hours=1), SCAN_INTERVAL_SOON),
    (timedelta(minutes=15), SCAN_INTERVAL_IMMINENT),
)
_MIN_INTERVAL = timedelta(seconds=15)


def next_update_interval(journeys: list[Journey], now: datetime) -> timedelta:
    """Choose how long to wait before the next poll.

    Polling speeds up as the next scheduled departure approaches, and stays
    fast while that train (or any other within the next hour) is delayed,
    cancelled, or still waiting past its scheduled time, so delay changes and
    restorations are picked up promptly. The wait never overshoots the moment
    the next tier begins.
    """
    if not journeys:
        return SCAN_INTERVAL_IDLE

    for journey in journeys:
        until = journey.departure - now
        if (
            journey.delay or journey.cancelled or until <= timedelta(0)
        ) and until <= DELAY_WATCH_WINDOW:
            return SCAN_INTERVAL_IMMINENT

    until_next = journeys[0].departure - now
    interval = SCAN_INTERVAL_IDLE
    for threshold, tier_interval in _TIERS:
        if until_next <= threshold:
            interval = tier_interval
    for threshold, _ in _TIERS:
        if until_next > threshold:
            interval = min(interval, until_next - threshold)
    return max(interval, _MIN_INTERVAL)


class BetterRailServiceStatusCoordinator(DataUpdateCoordinator[ServiceStatus]):
    """Fetch network-wide service status shared across all Better Rail routes."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the shared service-status coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_service_status",
            update_interval=SCAN_INTERVAL_SERVICE_STATUS,
        )
        self._api = BetterRailApi(async_get_clientsession(hass))

    async def _async_update_data(self) -> ServiceStatus:
        """Fetch live service status from Better Rail."""
        try:
            return await self._api.async_get_service_status()
        except BetterRailError as err:
            raise UpdateFailed(
                f"Unable to retrieve service status from the Better Rail API: {err}"
            ) from err


class BetterRailCoordinator(DataUpdateCoordinator[list[Journey]]):
    """Fetch the next departures between two stations."""

    config_entry: BetterRailConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: BetterRailConfigEntry,
        start: str,
        destination: str,
        status_coordinator: BetterRailServiceStatusCoordinator,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL_IMMINENT,
        )
        self._api = BetterRailApi(async_get_clientsession(hass))
        self._start = start
        self._destination = destination
        self.status_coordinator = status_coordinator
        self._raw_journeys: list[Journey] = []
        self._known_journeys: dict[tuple[str, datetime], Journey] = {}
        self._station_departures_cache: list[StationDeparture] = []
        self._missing_lookup_attempted: set[tuple[str, datetime | None]] = set()
        self._has_fetched = False

    @property
    def start(self) -> str:
        """Return the route origin station ID."""
        return self._start

    @property
    def destination(self) -> str:
        """Return the route destination station ID."""
        return self._destination

    def known_departure(self, affected_train: AffectedTrain) -> datetime | None:
        """Return this route's scheduled departure time for a train if known."""
        for baseline in self._known_journeys.values():
            if train_matches_departure(
                affected_train, baseline.train_number, baseline.departure
            ):
                return baseline.departure
        return None

    def async_subscribe_status_updates(self) -> Callable[[], None]:
        """Re-apply service-status overlays whenever network status refreshes."""
        return self.status_coordinator.async_add_listener(self._handle_status_update)

    def _handle_status_update(self) -> None:
        """Immediately reflect newly discovered cancellations or curtailments."""
        if not self._has_fetched:
            return
        now = dt_util.now().astimezone(ISRAEL_TZ)
        result, unresolved = self._compose_upcoming(now)
        self.update_interval = next_update_interval(result, now)
        self.async_set_updated_data(result)

        needs_board_lookup = any(
            (item.train.train_number, item.train.departure_time)
            not in self._missing_lookup_attempted
            for item in unresolved
        )
        if needs_board_lookup and not self.hass.is_stopping:
            self.hass.async_create_task(self.async_request_refresh())

    def _record_known_journeys(
        self, journeys: list[Journey], now: datetime
    ) -> None:
        """Cache baseline departures and expire old entries."""
        cutoff = now - KNOWN_JOURNEY_RETENTION
        self._known_journeys = {
            key: value
            for key, value in self._known_journeys.items()
            if value.departure >= cutoff
        }
        self._missing_lookup_attempted = {
            key
            for key in self._missing_lookup_attempted
            if key[1] is None or key[1] >= cutoff
        }
        for journey in journeys:
            key = (journey.train_number, journey.departure)
            if key not in self._known_journeys or not journey.cancelled:
                self._known_journeys[key] = journey

    def _compose_upcoming(
        self, now: datetime
    ) -> tuple[list[Journey], list[RouteTrainDisruption]]:
        """Overlay active service-status disruptions and select upcoming journeys."""
        disruptions = route_train_disruptions(
            self.status_coordinator.data, self._start, self._destination
        )
        merged, unresolved = overlay_service_status(
            self._raw_journeys,
            list(self._known_journeys.values()),
            disruptions,
            self._station_departures_cache,
        )

        # Remember departure times recovered from the station board so future
        # refreshes and stopped_early attributes keep knowing them.
        for journey in merged:
            key = (journey.train_number, journey.departure)
            if key not in self._known_journeys:
                self._known_journeys[key] = Journey(
                    departure=journey.departure,
                    arrival=journey.arrival,
                    delay=0,
                    platform=journey.platform,
                    train_number=journey.train_number,
                    trains=journey.trains,
                    cancelled=False,
                )

        upcoming = [journey for journey in merged if is_upcoming(journey, now)]
        seen: dict[tuple[str, datetime], Journey] = {}
        for journey in sorted(upcoming, key=lambda item: item.departure):
            key = (journey.train_number, journey.departure)
            existing = seen.get(key)
            if existing is None or (journey.cancelled and not existing.cancelled):
                seen[key] = journey
        result = sorted(seen.values(), key=lambda item: item.departure)[
            :DEPARTURES_COUNT
        ]
        return result, unresolved

    async def _async_update_data(self) -> list[Journey]:
        now = dt_util.now().astimezone(ISRAEL_TZ)
        try:
            journeys = await self._api.async_get_journeys(
                self._start, self._destination, now
            )
        except BetterRailError as err:
            raise UpdateFailed(
                f"Unable to retrieve data from the Better Rail API: {err}"
            ) from err

        upcoming_raw = [journey for journey in journeys if is_upcoming(journey, now)]
        combined_raw = list(journeys)

        # The API returns one service day at a time; near the end of the day
        # continue with the first trains of tomorrow.
        if len(upcoming_raw) < DEPARTURES_COUNT:
            tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0)
            try:
                combined_raw += await self._api.async_get_journeys(
                    self._start, self._destination, tomorrow
                )
            except BetterRailError as err:
                _LOGGER.debug("Could not fetch tomorrow's departures: %s", err)

        deduped_raw: dict[tuple[str, datetime], Journey] = {}
        for journey in combined_raw:
            key = (journey.train_number, journey.departure)
            if key not in deduped_raw:
                deduped_raw[key] = journey
        self._raw_journeys = list(deduped_raw.values())
        self._record_known_journeys(self._raw_journeys, now)
        self._has_fetched = True

        result, unresolved = self._compose_upcoming(now)

        # If service-status reports a cancelled/curtailed train that Israel Railways
        # already dropped from the timetable before we ever saw it, look up its
        # scheduled departure time on the origin station board once.
        unattempted = [
            item
            for item in unresolved
            if (item.train.train_number, item.train.departure_time)
            not in self._missing_lookup_attempted
        ]
        if unattempted:
            for item in unattempted:
                self._missing_lookup_attempted.add(
                    (item.train.train_number, item.train.departure_time)
                )
            try:
                self._station_departures_cache = (
                    await self._api.async_get_station_departures(self._start)
                )
            except BetterRailError as err:
                _LOGGER.debug(
                    "Could not fetch station board departures for %s: %s",
                    self._start,
                    err,
                )
            else:
                # Re-compose now that station board departures are populated.
                result, _ = self._compose_upcoming(now)

        self.update_interval = next_update_interval(result, now)
        return result
