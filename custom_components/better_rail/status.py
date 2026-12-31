"""Route-level service status, cancellation, and early-stop analysis."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final

from .api import (
    AffectedTrain,
    Journey,
    LineStatus,
    ServiceStatus,
    StationDeparture,
)

ACTIVE_LEVEL_SEVERITY: Final[dict[str, int]] = {
    "good_service": 1,
    "minor_delays": 2,
    "severe_delays": 3,
    "part_suspended": 4,
    "suspended": 5,
}

REASON_PRIORITY: Final[dict[str, int]] = {
    "skipped_stop": 1,
    "late_start": 2,
    "cancelled": 3,
    "curtailed": 4,
}

# Tolerance when matching a journey's departure from an intermediate station
# against a train's origin departure and terminus arrival in /service-status.
TRAIN_MATCH_BUFFER = timedelta(minutes=30)


@dataclass(frozen=True)
class RouteTrainDisruption:
    """How an active disrupted train affects a configured route."""

    train: AffectedTrain
    line_id: str
    reason: str
    stopped_early: bool


def lines_for_route(
    service_status: ServiceStatus | None, start: str, destination: str
) -> list[LineStatus]:
    """Return every line whose corridor serves both start and destination."""
    if service_status is None:
        return []
    return [
        line
        for line in service_status.lines
        if start in line.station_ids and destination in line.station_ids
    ]


def route_service_level(lines: list[LineStatus]) -> str:
    """Return the combined service status level for a route's lines."""
    if not lines:
        return "unknown"
    active_levels = [
        line.level for line in lines if line.level in ACTIVE_LEVEL_SEVERITY
    ]
    if active_levels:
        return max(active_levels, key=lambda level: ACTIVE_LEVEL_SEVERITY[level])
    if all(line.level == "no_service" for line in lines):
        return "no_service"
    return "unknown"


def _directed_positions(
    station_ids: tuple[str, ...], start: str, destination: str
) -> dict[str, int] | None:
    """Return station positions ordered along the travel direction start -> destination."""
    try:
        start_index = station_ids.index(start)
        destination_index = station_ids.index(destination)
    except ValueError:
        return None
    if start_index == destination_index:
        return None
    ordered = (
        station_ids if start_index < destination_index else tuple(reversed(station_ids))
    )
    return {station_id: index for index, station_id in enumerate(ordered)}


def _train_covers_route(
    train: AffectedTrain,
    positions: dict[str, int],
    start: str,
    destination: str,
) -> bool:
    """Return whether a train travels in the route's direction across start -> destination."""
    origin_position = positions.get(train.origin_station_id)
    terminus_position = positions.get(train.destination_station_id)
    if origin_position is None or terminus_position is None:
        return False
    return (
        origin_position
        <= positions[start]
        < positions[destination]
        <= terminus_position
    )


def _replacement_covers_route(
    train: AffectedTrain,
    positions: dict[str, int],
    start: str,
    destination: str,
) -> bool:
    """Return whether a replacement train seamlessly covers the full start -> destination leg."""
    replacement = train.replacement
    if replacement is None:
        return False
    replacement_origin = positions.get(replacement.origin_station_id)
    replacement_destination = positions.get(replacement.destination_station_id)
    if replacement_origin is None or replacement_destination is None:
        return False
    if not (
        replacement_origin
        <= positions[start]
        < positions[destination]
        <= replacement_destination
    ):
        return False
    return (
        start not in train.skipped_station_ids
        and destination not in train.skipped_station_ids
    )


def _classify_train_for_route(
    train: AffectedTrain,
    line_id: str,
    positions: dict[str, int],
    start: str,
    destination: str,
) -> RouteTrainDisruption | None:
    """Determine if a disrupted train prevents reaching destination from start."""
    if train.status in ("added", "delayed"):
        return None
    if not _train_covers_route(train, positions, start, destination):
        return None
    if _replacement_covers_route(train, positions, start, destination):
        return None

    if train.actual_destination_id is not None:
        actual_destination_position = positions.get(train.actual_destination_id)
        if (
            actual_destination_position is not None
            and actual_destination_position < positions[destination]
        ):
            return RouteTrainDisruption(
                train=train,
                line_id=line_id,
                reason="curtailed",
                stopped_early=True,
            )

    if train.status == "cancelled":
        return RouteTrainDisruption(
            train=train,
            line_id=line_id,
            reason="cancelled",
            stopped_early=False,
        )

    if train.actual_origin_id is not None:
        actual_origin_position = positions.get(train.actual_origin_id)
        if (
            actual_origin_position is not None
            and actual_origin_position > positions[start]
        ):
            return RouteTrainDisruption(
                train=train,
                line_id=line_id,
                reason="late_start",
                stopped_early=False,
            )

    if start in train.skipped_station_ids or destination in train.skipped_station_ids:
        return RouteTrainDisruption(
            train=train,
            line_id=line_id,
            reason="skipped_stop",
            stopped_early=False,
        )

    return None


def route_train_disruptions(
    service_status: ServiceStatus | None, start: str, destination: str
) -> list[RouteTrainDisruption]:
    """Return active cancelled, curtailed, or stop-skipping trains affecting start -> destination."""
    deduped: dict[tuple[str, datetime | None], RouteTrainDisruption] = {}
    for line in lines_for_route(service_status, start, destination):
        positions = _directed_positions(line.station_ids, start, destination)
        if positions is None:
            continue
        for disruption in line.disruptions:
            for train in disruption.trains:
                classified = _classify_train_for_route(
                    train, line.line_id, positions, start, destination
                )
                if classified is None:
                    continue
                key = (train.train_number, train.departure_time)
                existing = deduped.get(key)
                if existing is None or (
                    REASON_PRIORITY.get(classified.reason, 0)
                    > REASON_PRIORITY.get(existing.reason, 0)
                ):
                    deduped[key] = classified
    return sorted(
        deduped.values(),
        key=lambda item: (
            item.train.departure_time.timestamp() if item.train.departure_time else 0.0,
            item.train.train_number,
        ),
        reverse=True,
    )


def route_stopped_early_trains(
    service_status: ServiceStatus | None, start: str, destination: str
) -> list[RouteTrainDisruption]:
    """Return active trains on this route that stopped early before reaching destination."""
    return [
        item
        for item in route_train_disruptions(service_status, start, destination)
        if item.stopped_early
    ]


def train_matches_departure(
    affected_train: AffectedTrain,
    train_number: str,
    departure: datetime,
) -> bool:
    """Return whether a route departure belongs to the same run as affected_train."""
    if affected_train.train_number != train_number:
        return False
    origin_departure = affected_train.departure_time
    terminus_arrival = affected_train.arrival_time
    if origin_departure is not None and terminus_arrival is not None:
        return (
            origin_departure - TRAIN_MATCH_BUFFER
            <= departure
            <= terminus_arrival + TRAIN_MATCH_BUFFER
        )
    if origin_departure is not None:
        return abs(departure - origin_departure) <= timedelta(hours=4)
    return True


def _apply_disruption_to_journey(
    journey: Journey, disruption: RouteTrainDisruption
) -> Journey:
    """Return a copy of journey enriched with cancellation/curtailment metadata."""
    train = disruption.train
    return replace(
        journey,
        cancelled=True,
        cancellation_reason=disruption.reason,
        actual_destination_id=train.actual_destination_id,
        actual_origin_id=train.actual_origin_id,
        skipped_station_ids=train.skipped_station_ids,
        replacement_train_number=(
            train.replacement.train_number if train.replacement else None
        ),
    )


def overlay_service_status(
    journeys: list[Journey],
    known_journeys: list[Journey],
    disruptions: list[RouteTrainDisruption],
    station_departures: list[StationDeparture] | None = None,
) -> tuple[list[Journey], list[RouteTrainDisruption]]:
    """Overlay active route disruptions onto journeys and recover vanished cancelled runs.

    Returns the enriched journey list and any disruptions whose departure time from
    `start` could not be resolved from `journeys`, `known_journeys`, or `station_departures`.
    """
    if not disruptions:
        return list(journeys), []

    matched_disruptions: set[int] = set()
    enriched: list[Journey] = []
    for journey in journeys:
        matching = next(
            (
                (index, disruption)
                for index, disruption in enumerate(disruptions)
                if train_matches_departure(
                    disruption.train, journey.train_number, journey.departure
                )
            ),
            None,
        )
        if matching is not None:
            index, disruption = matching
            matched_disruptions.add(index)
            enriched.append(_apply_disruption_to_journey(journey, disruption))
        else:
            enriched.append(journey)

    unresolved: list[RouteTrainDisruption] = []
    for index, disruption in enumerate(disruptions):
        if index in matched_disruptions:
            continue
        recovered = next(
            (
                baseline
                for baseline in known_journeys
                if train_matches_departure(
                    disruption.train, baseline.train_number, baseline.departure
                )
            ),
            None,
        )
        if recovered is not None:
            enriched.append(_apply_disruption_to_journey(recovered, disruption))
            continue

        board_match = next(
            (
                board_departure
                for board_departure in (station_departures or ())
                if train_matches_departure(
                    disruption.train,
                    board_departure.train_number,
                    board_departure.departure,
                )
            ),
            None,
        )
        if board_match is not None:
            train = disruption.train
            enriched.append(
                Journey(
                    departure=board_match.departure,
                    arrival=None,
                    delay=board_match.delay_minutes,
                    platform=board_match.platform,
                    train_number=board_match.train_number,
                    trains=1,
                    cancelled=True,
                    cancellation_reason=disruption.reason,
                    actual_destination_id=train.actual_destination_id,
                    actual_origin_id=train.actual_origin_id,
                    skipped_station_ids=train.skipped_station_ids,
                    replacement_train_number=(
                        train.replacement.train_number if train.replacement else None
                    ),
                )
            )
            continue

        unresolved.append(disruption)

    return enriched, unresolved
