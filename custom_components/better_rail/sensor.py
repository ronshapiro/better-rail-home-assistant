"""Sensors for Better Rail."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .api import Journey
from .const import DEPARTURES_COUNT, SERVICE_STATUS_LEVELS
from .coordinator import BetterRailConfigEntry, BetterRailCoordinator
from .entity import BetterRailEntity, BetterRailRouteStatusEntity
from .stations import station_name, station_name_he
from .status import lines_for_route, route_service_level


@dataclass(kw_only=True, frozen=True)
class BetterRailSensorEntityDescription(SensorEntityDescription):
    """Describes a Better Rail sensor."""

    value_fn: Callable[[Journey], StateType | datetime]


SENSORS: tuple[BetterRailSensorEntityDescription, ...] = (
    BetterRailSensorEntityDescription(
        key="departure",
        translation_key="departure",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda j: j.departure,
    ),
    BetterRailSensorEntityDescription(
        key="expected_departure",
        translation_key="expected_departure",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda j: j.expected_departure,
    ),
    BetterRailSensorEntityDescription(
        key="arrival",
        translation_key="arrival",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda j: j.arrival,
    ),
    BetterRailSensorEntityDescription(
        key="departure_delay",
        translation_key="departure_delay",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda j: j.delay,
    ),
    BetterRailSensorEntityDescription(
        key="platform",
        translation_key="platform",
        value_fn=lambda j: j.platform,
    ),
    BetterRailSensorEntityDescription(
        key="trains",
        translation_key="trains",
        value_fn=lambda j: j.trains,
    ),
    BetterRailSensorEntityDescription(
        key="train_number",
        translation_key="train_number",
        value_fn=lambda j: j.train_number,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BetterRailConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors from a config entry."""
    unique_id = entry.unique_id or entry.entry_id
    entities: list[SensorEntity] = [
        BetterRailSensor(
            entry.runtime_data, description, i, unique_id, entry.title
        )
        for description in SENSORS
        for i in range(DEPARTURES_COUNT)
    ]
    entities.append(
        BetterRailServiceStatusSensor(entry.runtime_data, unique_id, entry.title)
    )
    async_add_entities(entities)


class BetterRailSensor(BetterRailEntity, SensorEntity):
    """A Better Rail sensor."""

    entity_description: BetterRailSensorEntityDescription

    def __init__(
        self,
        coordinator: BetterRailCoordinator,
        description: BetterRailSensorEntityDescription,
        index: int,
        unique_id: str,
        title: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key, index, unique_id, title)
        self.entity_description = description

    @property
    def native_value(self) -> StateType | datetime:
        """Return the state of the sensor."""
        journey = self.journey
        return self.entity_description.value_fn(journey) if journey else None


class BetterRailServiceStatusSensor(BetterRailRouteStatusEntity, SensorEntity):
    """Live network service status for the line(s) serving this route."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(SERVICE_STATUS_LEVELS)

    def __init__(
        self,
        route_coordinator: BetterRailCoordinator,
        unique_id: str,
        title: str,
    ) -> None:
        """Initialize the service-status sensor."""
        super().__init__(route_coordinator, "service_status", unique_id, title)

    @property
    def native_value(self) -> str:
        """Return the worst active service level across matching lines."""
        lines = lines_for_route(
            self.coordinator.data,
            self._route_coordinator.start,
            self._route_coordinator.destination,
        )
        return route_service_level(lines)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return matching line metrics and active disruptions."""
        status = self.coordinator.data
        if status is None:
            return {}
        lines = lines_for_route(
            status,
            self._route_coordinator.start,
            self._route_coordinator.destination,
        )
        line_summaries = [
            {
                "id": line.line_id,
                "badge": line.badge,
                "name": line.name_en,
                "name_he": line.name_he,
                "level": line.level,
                "active_trains": line.active_trains,
                "delayed_trains": line.delayed_trains,
                "cancelled_trains": line.cancelled_trains,
                "max_delay_minutes": line.max_delay_minutes,
            }
            for line in lines
        ]
        disruption_summaries: list[dict[str, Any]] = []
        for line in lines:
            for disruption in line.disruptions:
                summary: dict[str, Any] = {
                    "line_id": line.line_id,
                    "id": disruption.disruption_id,
                    "kind": disruption.kind,
                    "level": disruption.level,
                    "source": disruption.source,
                    "partly_cancelled": disruption.partly_cancelled,
                    "affected_trains": len(disruption.trains),
                }
                if disruption.section is not None:
                    summary["from_station"] = station_name(
                        disruption.section.from_station_id
                    )
                    summary["from_station_he"] = station_name_he(
                        disruption.section.from_station_id
                    )
                    summary["from_station_id"] = disruption.section.from_station_id
                    summary["to_station"] = station_name(
                        disruption.section.to_station_id
                    )
                    summary["to_station_he"] = station_name_he(
                        disruption.section.to_station_id
                    )
                    summary["to_station_id"] = disruption.section.to_station_id
                    summary["section_station_ids"] = list(
                        disruption.section.station_ids
                    )
                if disruption.reason_en is not None:
                    summary["reason"] = disruption.reason_en
                if disruption.reason_he is not None:
                    summary["reason_he"] = disruption.reason_he
                disruption_summaries.append(summary)

        return {
            "lines": line_summaries,
            "disruptions": disruption_summaries,
            "realtime_available": status.realtime_available,
            "timetable_available": status.timetable_available,
        }
