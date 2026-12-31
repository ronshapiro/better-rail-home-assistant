"""Client for the Better Rail timetable and service-status API."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

import aiohttp

from .const import (
    API_TIMEOUT,
    API_URL,
    SERVICE_STATUS_URL,
    STATION_DEPARTURES_URL_TEMPLATE,
)

ISRAEL_TZ = ZoneInfo("Asia/Jerusalem")

SERVICE_STATUS_LEVEL_MAP: Final[dict[str, str]] = {
    "goodService": "good_service",
    "minorDelays": "minor_delays",
    "severeDelays": "severe_delays",
    "partSuspended": "part_suspended",
    "suspended": "suspended",
    "noService": "no_service",
    "unknown": "unknown",
}


class BetterRailError(Exception):
    """Raised when the Better Rail API cannot be queried."""


@dataclass
class Journey:
    """One itinerary between the configured stations."""

    departure: datetime
    arrival: datetime | None
    delay: int
    platform: str | None
    train_number: str
    trains: int
    cancelled: bool
    cancellation_reason: str | None = None
    actual_destination_id: str | None = None
    actual_origin_id: str | None = None
    skipped_station_ids: tuple[str, ...] = ()
    replacement_train_number: str | None = None

    @property
    def expected_departure(self) -> datetime:
        """Scheduled departure shifted by the live delay."""
        return self.departure + timedelta(minutes=self.delay)


@dataclass(frozen=True)
class ReplacementTrain:
    """An extra train replacing part of a cancelled or curtailed run."""

    train_number: str
    origin_station_id: str
    destination_station_id: str
    departure_time: datetime | None


@dataclass(frozen=True)
class AffectedTrain:
    """One disrupted train reported by /service-status."""

    train_number: str
    status: str
    origin_station_id: str
    destination_station_id: str
    departure_time: datetime | None
    arrival_time: datetime | None
    delay_minutes: int
    next_station_id: str | None = None
    actual_destination_id: str | None = None
    actual_origin_id: str | None = None
    actual_departure_time: datetime | None = None
    skipped_station_ids: tuple[str, ...] = ()
    not_running_from: str | None = None
    not_running_to: str | None = None
    replacement: ReplacementTrain | None = None


@dataclass(frozen=True)
class DisruptionSection:
    """Stations affected by a disruption."""

    from_station_id: str
    to_station_id: str
    station_ids: tuple[str, ...]


@dataclass(frozen=True)
class LineDisruption:
    """One active disruption on a rail line."""

    disruption_id: str
    kind: str
    level: str
    source: str
    partly_cancelled: bool
    section: DisruptionSection | None
    trains: tuple[AffectedTrain, ...]
    reason_en: str | None = None
    reason_he: str | None = None


@dataclass(frozen=True)
class LineStatus:
    """Health and active disruptions of one rail line."""

    line_id: str
    badge: str
    name_en: str
    name_he: str
    level: str
    station_ids: tuple[str, ...]
    active_trains: int
    delayed_trains: int
    cancelled_trains: int
    max_delay_minutes: int
    disruptions: tuple[LineDisruption, ...]


@dataclass(frozen=True)
class ServiceStatus:
    """Network-wide service status snapshot from /service-status."""

    generated_at: str | None
    service_date: str | None
    realtime_available: bool
    timetable_available: bool
    lines: tuple[LineStatus, ...]


@dataclass(frozen=True)
class StationDeparture:
    """One train departure from /stations/{id}/departures."""

    train_number: str
    departure: datetime
    delay_minutes: int
    platform: str | None
    destination_station_id: str
    cancelled: bool
    partly_cancelled: bool
    line_id: str
    towards_station_id: str


def _parse_time(value: str | None) -> datetime | None:
    """Parse the API's naive Israel wall-clock timestamps."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=ISRAEL_TZ)
    return parsed.astimezone(ISRAEL_TZ)


def _normalize_level(value: Any) -> str:
    """Map an API ServiceStatusLevel string to HA snake_case enum value."""
    if isinstance(value, str):
        return SERVICE_STATUS_LEVEL_MAP.get(value, "unknown")
    return "unknown"


def _string_or_none(value: Any) -> str | None:
    """Return a non-empty string representation, or None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int_or_zero(value: Any) -> int:
    """Return an integer value, defaulting to 0 on invalid input."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def parse_journeys(payload: dict[str, Any]) -> list[Journey]:
    """Convert a searchTrainLuzForDateTime response into journeys."""
    journeys: list[Journey] = []
    for travel in (payload.get("result") or {}).get("travels") or []:
        trains = travel.get("trains") or []
        if not trains:
            continue
        first = trains[0]
        departure = _parse_time(
            first.get("departureTime") or travel.get("departureTime")
        )
        if departure is None:
            continue
        position = first.get("trainPosition") or {}
        platform = first.get("originPlatform")
        origin_station = _string_or_none(first.get("orignStation"))
        destination_station = _string_or_none(first.get("destinationStation"))
        route_stations = first.get("routeStations") or []
        route_station_ids = [
            station_id
            for stop in route_stations
            if isinstance(stop, dict)
            and (station_id := _string_or_none(stop.get("stationId"))) is not None
        ]
        cancelled_route_stops = tuple(
            station_id
            for stop in route_stations
            if isinstance(stop, dict)
            and stop.get("cancelled")
            and (station_id := _string_or_none(stop.get("stationId"))) is not None
        )
        actual_last_id = _string_or_none(first.get("actualLastStationId"))

        cancelled = first.get("isCancelled") is True
        cancellation_reason: str | None = "cancelled" if cancelled else None
        actual_destination_id: str | None = None
        skipped_station_ids: tuple[str, ...] = ()

        if (
            not cancelled
            and actual_last_id is not None
            and destination_station is not None
            and actual_last_id in route_station_ids
            and destination_station in route_station_ids
            and route_station_ids.index(actual_last_id)
            < route_station_ids.index(destination_station)
        ):
            cancelled = True
            cancellation_reason = "curtailed"
            actual_destination_id = actual_last_id
        elif not cancelled and (
            (origin_station is not None and origin_station in cancelled_route_stops)
            or (
                destination_station is not None
                and destination_station in cancelled_route_stops
            )
        ):
            cancelled = True
            cancellation_reason = "skipped_stop"
            skipped_station_ids = cancelled_route_stops

        journeys.append(
            Journey(
                departure=departure,
                arrival=_parse_time(
                    trains[-1].get("arrivalTime") or travel.get("arrivalTime")
                ),
                delay=_int_or_zero(position.get("calcDiffMinutes")),
                platform=str(platform) if platform else None,
                train_number=str(first.get("trainNumber")),
                trains=len(trains),
                cancelled=cancelled,
                cancellation_reason=cancellation_reason,
                actual_destination_id=actual_destination_id,
                skipped_station_ids=skipped_station_ids,
            )
        )
    return journeys


def _parse_replacement(raw: Any) -> ReplacementTrain | None:
    """Parse an AffectedTrain.replacement object."""
    if not isinstance(raw, dict):
        return None
    train_number = _string_or_none(raw.get("trainNumber"))
    origin_station_id = _string_or_none(raw.get("originStationId"))
    destination_station_id = _string_or_none(raw.get("destinationStationId"))
    if not (train_number and origin_station_id and destination_station_id):
        return None
    return ReplacementTrain(
        train_number=train_number,
        origin_station_id=origin_station_id,
        destination_station_id=destination_station_id,
        departure_time=_parse_time(raw.get("departureTime")),
    )


def _parse_affected_train(raw: Any) -> AffectedTrain | None:
    """Parse one AffectedTrain entry from /service-status."""
    if not isinstance(raw, dict):
        return None
    train_number = _string_or_none(raw.get("trainNumber"))
    status = _string_or_none(raw.get("status"))
    origin_station_id = _string_or_none(raw.get("originStationId"))
    destination_station_id = _string_or_none(raw.get("destinationStationId"))
    if not (train_number and status and origin_station_id and destination_station_id):
        return None
    skipped = tuple(
        station_id
        for item in (raw.get("skippedStationIds") or [])
        if (station_id := _string_or_none(item)) is not None
    )
    not_running = raw.get("notRunning")
    not_running_from = (
        _string_or_none(not_running.get("fromStationId"))
        if isinstance(not_running, dict)
        else None
    )
    not_running_to = (
        _string_or_none(not_running.get("toStationId"))
        if isinstance(not_running, dict)
        else None
    )
    return AffectedTrain(
        train_number=train_number,
        status=status,
        origin_station_id=origin_station_id,
        destination_station_id=destination_station_id,
        departure_time=_parse_time(raw.get("departureTime")),
        arrival_time=_parse_time(raw.get("arrivalTime")),
        delay_minutes=max(0, _int_or_zero(raw.get("delayMinutes"))),
        next_station_id=_string_or_none(raw.get("nextStationId")),
        actual_destination_id=_string_or_none(raw.get("actualDestinationStationId")),
        actual_origin_id=_string_or_none(raw.get("actualOriginStationId")),
        actual_departure_time=_parse_time(raw.get("actualDepartureTime")),
        skipped_station_ids=skipped,
        not_running_from=not_running_from,
        not_running_to=not_running_to,
        replacement=_parse_replacement(raw.get("replacement")),
    )


def _parse_section(raw: Any) -> DisruptionSection | None:
    """Parse a DisruptionSection object."""
    if not isinstance(raw, dict):
        return None
    from_station_id = _string_or_none(raw.get("fromStationId"))
    to_station_id = _string_or_none(raw.get("toStationId"))
    station_ids = tuple(
        station_id
        for item in (raw.get("stationIds") or [])
        if (station_id := _string_or_none(item)) is not None
    )
    if not (from_station_id and to_station_id and station_ids):
        return None
    return DisruptionSection(
        from_station_id=from_station_id,
        to_station_id=to_station_id,
        station_ids=station_ids,
    )


def parse_service_status(payload: dict[str, Any]) -> ServiceStatus:
    """Convert a /service-status response into a ServiceStatus snapshot."""
    lines: list[LineStatus] = []
    for raw_line in payload.get("lines") or []:
        if not isinstance(raw_line, dict):
            continue
        line_id = _string_or_none(raw_line.get("lineId"))
        if line_id is None:
            continue
        line_meta = raw_line.get("line") if isinstance(raw_line.get("line"), dict) else {}
        name_meta = line_meta.get("name") if isinstance(line_meta.get("name"), dict) else {}
        trains_meta = (
            raw_line.get("trains") if isinstance(raw_line.get("trains"), dict) else {}
        )
        station_ids = tuple(
            station_id
            for item in (line_meta.get("stationIds") or [])
            if (station_id := _string_or_none(item)) is not None
        )
        disruptions: list[LineDisruption] = []
        for raw_disruption in raw_line.get("disruptions") or []:
            if not isinstance(raw_disruption, dict):
                continue
            disruption_id = _string_or_none(raw_disruption.get("id"))
            kind = _string_or_none(raw_disruption.get("kind"))
            if not (disruption_id and kind):
                continue
            reason_meta = (
                raw_disruption.get("reason")
                if isinstance(raw_disruption.get("reason"), dict)
                else {}
            )
            affected_trains = tuple(
                train
                for raw_train in (raw_disruption.get("trains") or [])
                if (train := _parse_affected_train(raw_train)) is not None
            )
            disruptions.append(
                LineDisruption(
                    disruption_id=disruption_id,
                    kind=kind,
                    level=_normalize_level(raw_disruption.get("level")),
                    source=_string_or_none(raw_disruption.get("source")) or "realtime",
                    partly_cancelled=raw_disruption.get("partlyCancelled") is True,
                    section=_parse_section(raw_disruption.get("section")),
                    trains=affected_trains,
                    reason_en=_string_or_none(reason_meta.get("en")),
                    reason_he=_string_or_none(reason_meta.get("he")),
                )
            )

        lines.append(
            LineStatus(
                line_id=line_id,
                badge=_string_or_none(line_meta.get("badge")) or line_id,
                name_en=_string_or_none(name_meta.get("en")) or line_id,
                name_he=_string_or_none(name_meta.get("he")) or line_id,
                level=_normalize_level(raw_line.get("level")),
                station_ids=station_ids,
                active_trains=_int_or_zero(trains_meta.get("active")),
                delayed_trains=_int_or_zero(trains_meta.get("delayed")),
                cancelled_trains=_int_or_zero(trains_meta.get("cancelled")),
                max_delay_minutes=_int_or_zero(trains_meta.get("maxDelayMinutes")),
                disruptions=tuple(disruptions),
            )
        )

    realtime_meta = (
        payload.get("realtime") if isinstance(payload.get("realtime"), dict) else {}
    )
    timetable_meta = (
        payload.get("timetable") if isinstance(payload.get("timetable"), dict) else {}
    )
    return ServiceStatus(
        generated_at=_string_or_none(payload.get("generatedAt")),
        service_date=_string_or_none(payload.get("serviceDate")),
        realtime_available=realtime_meta.get("available") is True,
        timetable_available=timetable_meta.get("available") is True,
        lines=tuple(lines),
    )


def parse_station_departures(payload: dict[str, Any]) -> list[StationDeparture]:
    """Convert a /stations/{id}/departures response into station departures."""
    departures: list[StationDeparture] = []
    for raw_line in payload.get("lines") or []:
        if not isinstance(raw_line, dict):
            continue
        line_id = _string_or_none(raw_line.get("lineId"))
        if line_id is None:
            continue
        for raw_direction in raw_line.get("directions") or []:
            if not isinstance(raw_direction, dict):
                continue
            towards_station_id = _string_or_none(raw_direction.get("towardsStationId"))
            if towards_station_id is None:
                continue
            for raw_train in raw_direction.get("trains") or []:
                if not isinstance(raw_train, dict):
                    continue
                train_number = _string_or_none(raw_train.get("trainNumber"))
                departure = _parse_time(raw_train.get("time"))
                destination_station_id = _string_or_none(
                    raw_train.get("destinationStationId")
                )
                if not (train_number and departure and destination_station_id):
                    continue
                platform_raw = raw_train.get("platform")
                platform = (
                    str(platform_raw)
                    if platform_raw and _int_or_zero(platform_raw) > 0
                    else None
                )
                departures.append(
                    StationDeparture(
                        train_number=train_number,
                        departure=departure,
                        delay_minutes=max(0, _int_or_zero(raw_train.get("delayMinutes"))),
                        platform=platform,
                        destination_station_id=destination_station_id,
                        cancelled=raw_train.get("cancelled") is True,
                        partly_cancelled=raw_train.get("partlyCancelled") is True,
                        line_id=line_id,
                        towards_station_id=towards_station_id,
                    )
                )
    return departures


class BetterRailApi:
    """Thin async client for the Better Rail API."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        """Initialize the client."""
        self._session = session

    async def _async_get_json(
        self, url: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Fetch a JSON object from the Better Rail API."""
        try:
            async with self._session.get(
                url,
                params=params,
                timeout=aiohttp.ClientTimeout(total=API_TIMEOUT),
            ) as response:
                response.raise_for_status()
                payload = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise BetterRailError(str(err)) from err
        if not isinstance(payload, dict):
            raise BetterRailError("Unexpected response from Better Rail API")
        return payload

    async def async_get_journeys(
        self, start: str, destination: str, when: datetime
    ) -> list[Journey]:
        """Return the day's journeys for the date of `when` (naive Israel time)."""
        params = {
            "fromStation": start,
            "toStation": destination,
            "date": when.strftime("%Y-%m-%d"),
            "hour": when.strftime("%H:%M"),
            "scheduleType": "1",
            "systemType": "1",
            "languageId": "English",
        }
        payload = await self._async_get_json(API_URL, params=params)
        return parse_journeys(payload)

    async def async_get_service_status(self) -> ServiceStatus:
        """Return the live network service status across all rail lines."""
        payload = await self._async_get_json(SERVICE_STATUS_URL)
        return parse_service_status(payload)

    async def async_get_station_departures(
        self, station_id: str
    ) -> list[StationDeparture]:
        """Return the upcoming station board departures for a single station."""
        url = STATION_DEPARTURES_URL_TEMPLATE.format(station_id=station_id)
        payload = await self._async_get_json(url)
        return parse_station_departures(payload)
