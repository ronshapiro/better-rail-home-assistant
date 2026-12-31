"""Binary sensors for Better Rail."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DEPARTURES_COUNT
from .coordinator import BetterRailConfigEntry, BetterRailCoordinator
from .entity import BetterRailEntity, BetterRailRouteStatusEntity
from .stations import station_name, station_name_he
from .status import route_stopped_early_trains


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BetterRailConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors from a config entry."""
    unique_id = entry.unique_id or entry.entry_id
    entities: list[BinarySensorEntity] = [
        BetterRailCancelledSensor(
            entry.runtime_data, "cancelled", i, unique_id, entry.title
        )
        for i in range(DEPARTURES_COUNT)
    ]
    entities.append(
        BetterRailStoppedEarlySensor(entry.runtime_data, unique_id, entry.title)
    )
    async_add_entities(entities)


class BetterRailCancelledSensor(BetterRailEntity, BinarySensorEntity):
    """Whether a departure has been cancelled or will not reach its destination."""

    @property
    def is_on(self) -> bool | None:
        """Return true if the train is cancelled or cannot complete this leg."""
        journey = self.journey
        return journey.cancelled if journey else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return details explaining why the train is cancelled or curtailed."""
        journey = self.journey
        if journey is None or not journey.cancelled:
            return {}
        attributes: dict[str, Any] = {}
        if journey.cancellation_reason is not None:
            attributes["reason"] = journey.cancellation_reason
        if journey.actual_destination_id is not None:
            attributes["actual_destination"] = station_name(
                journey.actual_destination_id
            )
            attributes["actual_destination_he"] = station_name_he(
                journey.actual_destination_id
            )
            attributes["actual_destination_id"] = journey.actual_destination_id
        if journey.actual_origin_id is not None:
            attributes["actual_origin"] = station_name(journey.actual_origin_id)
            attributes["actual_origin_he"] = station_name_he(journey.actual_origin_id)
            attributes["actual_origin_id"] = journey.actual_origin_id
        if journey.skipped_station_ids:
            attributes["skipped_stations"] = [
                station_name(station_id) for station_id in journey.skipped_station_ids
            ]
            attributes["skipped_station_ids"] = list(journey.skipped_station_ids)
        if journey.replacement_train_number is not None:
            attributes["replacement_train"] = journey.replacement_train_number
        return attributes


class BetterRailStoppedEarlySensor(BetterRailRouteStatusEntity, BinarySensorEntity):
    """Whether an active train on this route stopped early before the destination."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self,
        route_coordinator: BetterRailCoordinator,
        unique_id: str,
        title: str,
    ) -> None:
        """Initialize the early-stop binary sensor."""
        super().__init__(route_coordinator, "stopped_early", unique_id, title)

    @property
    def is_on(self) -> bool | None:
        """Return true if any active train on this route is curtailed before destination."""
        status = self.coordinator.data
        if status is None:
            return None
        early_stops = route_stopped_early_trains(
            status,
            self._route_coordinator.start,
            self._route_coordinator.destination,
        )
        return len(early_stops) > 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return details of active curtailed trains affecting this route."""
        status = self.coordinator.data
        if status is None:
            return {}
        early_stops = route_stopped_early_trains(
            status,
            self._route_coordinator.start,
            self._route_coordinator.destination,
        )
        trains: list[dict[str, Any]] = []
        for item in early_stops:
            train = item.train
            actual_destination_id = train.actual_destination_id or ""
            route_departure = self._route_coordinator.known_departure(train)
            entry: dict[str, Any] = {
                "train_number": train.train_number,
                "line_id": item.line_id,
                "origin": station_name(train.origin_station_id),
                "origin_he": station_name_he(train.origin_station_id),
                "origin_id": train.origin_station_id,
                "scheduled_destination": station_name(train.destination_station_id),
                "scheduled_destination_he": station_name_he(
                    train.destination_station_id
                ),
                "scheduled_destination_id": train.destination_station_id,
                "actual_destination": station_name(actual_destination_id),
                "actual_destination_he": station_name_he(actual_destination_id),
                "actual_destination_id": actual_destination_id,
                "origin_departure": (
                    train.departure_time.isoformat()
                    if train.departure_time is not None
                    else None
                ),
                "route_departure": (
                    route_departure.isoformat()
                    if route_departure is not None
                    else None
                ),
                "delay_minutes": train.delay_minutes,
                "next_station": (
                    station_name(train.next_station_id)
                    if train.next_station_id is not None
                    else None
                ),
                "next_station_he": (
                    station_name_he(train.next_station_id)
                    if train.next_station_id is not None
                    else None
                ),
                "next_station_id": train.next_station_id,
                "replacement_train": (
                    train.replacement.train_number
                    if train.replacement is not None
                    else None
                ),
            }
            trains.append(entry)

        attributes: dict[str, Any] = {
            "count": len(trains),
            "train_numbers": [train["train_number"] for train in trains],
            "trains": trains,
        }
        if trains:
            latest = trains[0]
            attributes["latest_train_number"] = latest["train_number"]
            attributes["latest_actual_destination"] = latest["actual_destination"]
            attributes["latest_actual_destination_he"] = latest["actual_destination_he"]
            attributes["latest_actual_destination_id"] = latest["actual_destination_id"]
            if latest["route_departure"] is not None:
                attributes["latest_route_departure"] = latest["route_departure"]
        return attributes
