"""Tests for Better Rail service status, cancellations, and early-stop detection."""

from __future__ import annotations

import asyncio
from datetime import datetime

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.better_rail.api import (
    ISRAEL_TZ,
    Journey,
    parse_journeys,
    parse_service_status,
    parse_station_departures,
)
from custom_components.better_rail.const import (
    API_URL,
    DOMAIN,
    SERVICE_STATUS_URL,
    STATION_DEPARTURES_URL_TEMPLATE,
)
from custom_components.better_rail.coordinator import next_update_interval
from custom_components.better_rail.status import (
    lines_for_route,
    route_service_level,
    route_stopped_early_trains,
    route_train_disruptions,
)

LINE_3_STATIONS = [
    "1600",
    "2100",
    "3500",
    "3600",
    "3700",
    "4600",
    "4900",
    "5000",
    "5010",
    "6900",
    "6150",
    "7000",
    "8550",
    "7300",
    "7320",
]

EMPTY_TIMETABLE = {"result": {"travels": []}}


def _timetable_train(
    number: int,
    departure: str,
    arrival: str,
    *,
    origin_station: int = 4600,
    destination_station: int = 6900,
    delay: int | None = 0,
    platform: int = 2,
    cancelled: bool = False,
    actual_last_station_id: int | None = None,
    route_stations: list[dict] | None = None,
) -> dict:
    train: dict = {
        "trainNumber": number,
        "orignStation": origin_station,
        "destinationStation": destination_station,
        "originPlatform": platform,
        "departureTime": departure,
        "arrivalTime": arrival,
        "trainPosition": None if delay is None else {"calcDiffMinutes": delay},
    }
    if cancelled:
        train["isCancelled"] = True
    if actual_last_station_id is not None:
        train["actualLastStationId"] = actual_last_station_id
    if route_stations is not None:
        train["routeStations"] = route_stations
    return {"departureTime": departure, "arrivalTime": arrival, "trains": [train]}


def _service_status_payload(
    *,
    level: str = "goodService",
    disruptions: list[dict] | None = None,
    extra_lines: list[dict] | None = None,
) -> dict:
    lines = [
        {
            "lineId": "3",
            "level": level,
            "trains": {
                "active": 6,
                "delayed": 1 if level != "goodService" else 0,
                "cancelled": 0,
                "maxDelayMinutes": 8 if level != "goodService" else 0,
            },
            "line": {
                "badge": "3",
                "color": "#FF7A00",
                "name": {"he": "נהריה – באר שבע", "en": "Nahariya – Be'er Sheva"},
                "stationIds": LINE_3_STATIONS,
            },
            "disruptions": disruptions or [],
        },
        *(extra_lines or []),
    ]
    return {
        "schemaVersion": 1,
        "generatedAt": "2026-10-23T12:35:00.000Z",
        "serviceDate": "2026-10-23",
        "realtime": {"available": True, "updatedAt": "2026-10-23T12:34:50.000Z"},
        "announcements": {"updatedAt": "2026-10-23T12:30:00.000Z"},
        "timetable": {"checkedAt": "2026-10-23T12:30:00.000Z", "available": True},
        "network": {"level": level, "counts": {}},
        "lines": lines,
        "updates": [],
    }


def _affected_train(
    number: int,
    status: str,
    *,
    origin: str = "1600",
    destination: str = "7320",
    departure: str = "2026-10-23T13:15:00",
    arrival: str = "2026-10-23T16:53:00",
    delay: int = 5,
    next_station: str | None = "5000",
    actual_destination: str | None = None,
    actual_origin: str | None = None,
    skipped: list[str] | None = None,
    replacement: dict | None = None,
) -> dict:
    train: dict = {
        "trainNumber": number,
        "status": status,
        "originStationId": origin,
        "destinationStationId": destination,
        "departureTime": departure,
        "arrivalTime": arrival,
        "delayMinutes": delay,
    }
    if next_station is not None:
        train["nextStationId"] = next_station
    if actual_destination is not None:
        train["actualDestinationStationId"] = actual_destination
    if actual_origin is not None:
        train["actualOriginStationId"] = actual_origin
    if skipped is not None:
        train["skippedStationIds"] = skipped
    if replacement is not None:
        train["replacement"] = replacement
    return train


def test_parse_service_status_and_station_departures() -> None:
    payload = _service_status_payload(
        level="partSuspended",
        disruptions=[
            {
                "id": "curtailment:5010-7320",
                "kind": "curtailment",
                "level": "partSuspended",
                "source": "realtime",
                "section": {
                    "fromStationId": "5010",
                    "toStationId": "7320",
                    "stationIds": ["5010", "6900", "6150", "7000", "8550", "7300", "7320"],
                },
                "reason": {"en": "Signal fault", "he": "תקלת איתות"},
                "trains": [
                    _affected_train(
                        37,
                        "curtailed",
                        actual_destination="5000",
                    )
                ],
            }
        ],
    )
    status = parse_service_status(payload)
    assert status.realtime_available
    assert status.timetable_available
    assert len(status.lines) == 1
    line = status.lines[0]
    assert line.line_id == "3"
    assert line.level == "part_suspended"
    assert line.disruptions[0].reason_en == "Signal fault"
    assert line.disruptions[0].reason_he == "תקלת איתות"
    assert line.disruptions[0].trains[0].actual_destination_id == "5000"

    board = parse_station_departures(
        {
            "stationId": "4600",
            "lines": [
                {
                    "lineId": "3",
                    "directions": [
                        {
                            "towardsStationId": "7320",
                            "trains": [
                                {
                                    "trainNumber": 39,
                                    "time": "2026-10-23T16:17:00",
                                    "delayMinutes": 3,
                                    "platform": 2,
                                    "destinationStationId": "5000",
                                    "cancelled": True,
                                    "partlyCancelled": True,
                                },
                                {
                                    "trainNumber": 13,
                                    "time": "2026-10-23T16:48:00",
                                    "delayMinutes": 0,
                                    "platform": 0,
                                    "destinationStationId": "7320",
                                    "cancelled": False,
                                },
                            ],
                        }
                    ],
                }
            ],
        }
    )
    assert len(board) == 2
    assert board[0].train_number == "39"
    assert board[0].platform == "2"
    assert board[0].cancelled
    assert board[0].partly_cancelled
    assert board[1].platform is None


def test_parse_journeys_gtfs_curtailment_and_skipped_stops() -> None:
    route_stops = [
        {"stationId": 4600, "arrivalTime": "16:17", "platform": 2},
        {"stationId": 4900, "arrivalTime": "16:23", "platform": 3},
        {"stationId": 5000, "arrivalTime": "16:39", "platform": 1},
        {"stationId": 6900, "arrivalTime": "16:54", "platform": 2},
        {"stationId": 7320, "arrivalTime": "17:53", "platform": 3},
    ]
    payload = {
        "result": {
            "travels": [
                # Curtailed at Lod (5000), before Mazkeret Batya (6900)
                _timetable_train(
                    39,
                    "2026-10-23T16:17:00",
                    "2026-10-23T16:54:00",
                    actual_last_station_id=5000,
                    route_stations=route_stops,
                ),
                # Curtailed at Mazkeret Batya (6900) — still reaches 6900
                _timetable_train(
                    41,
                    "2026-10-23T17:17:00",
                    "2026-10-23T17:54:00",
                    actual_last_station_id=6900,
                    route_stations=route_stops,
                ),
                # Skips destination 6900
                _timetable_train(
                    43,
                    "2026-10-23T18:17:00",
                    "2026-10-23T18:54:00",
                    route_stations=[
                        *route_stops[:3],
                        {
                            "stationId": 6900,
                            "arrivalTime": "18:54",
                            "platform": 2,
                            "cancelled": True,
                        },
                        route_stops[4],
                    ],
                ),
            ]
        }
    }
    journeys = parse_journeys(payload)
    assert journeys[0].cancelled
    assert journeys[0].cancellation_reason == "curtailed"
    assert journeys[0].actual_destination_id == "5000"
    assert not journeys[1].cancelled
    assert journeys[2].cancelled
    assert journeys[2].cancellation_reason == "skipped_stop"
    assert journeys[2].skipped_station_ids == ("6900",)


def test_route_service_level_combines_lines() -> None:
    status = parse_service_status(
        _service_status_payload(
            level="goodService",
            extra_lines=[
                {
                    "lineId": "3B",
                    "level": "noService",
                    "trains": {},
                    "line": {"badge": "3B", "name": {}, "stationIds": ["4600", "6900"]},
                    "disruptions": [],
                }
            ],
        )
    )
    assert route_service_level(lines_for_route(status, "4600", "6900")) == "good_service"
    assert route_service_level(lines_for_route(status, "4600", "680")) == "unknown"


def test_curtailment_direction_and_stop_position_rules() -> None:
    payload = _service_status_payload(
        level="severeDelays",
        disruptions=[
            # Southbound train ending early at Lod (5000)
            {
                "id": "skippedStops:partlyCancelled",
                "kind": "skippedStops",
                "partlyCancelled": True,
                "level": "severeDelays",
                "source": "realtime",
                "section": None,
                "trains": [
                    _affected_train(
                        37,
                        "curtailed",
                        origin="1600",
                        destination="7320",
                        actual_destination="5000",
                        skipped=["5010", "6900", "6150", "7000", "8550", "7300", "7320"],
                    )
                ],
            },
            # Southbound train ending at Mazkeret Batya (6900) — reaches 6900, not 7320
            {
                "id": "curtailment:6150-7320",
                "kind": "curtailment",
                "level": "partSuspended",
                "source": "realtime",
                "section": {
                    "fromStationId": "6150",
                    "toStationId": "7320",
                    "stationIds": ["6150", "7000", "8550", "7300", "7320"],
                },
                "trains": [
                    _affected_train(
                        39,
                        "curtailed",
                        origin="1600",
                        destination="7320",
                        departure="2026-10-23T14:15:00",
                        arrival="2026-10-23T17:53:00",
                        actual_destination="6900",
                    )
                ],
            },
            # Northbound train ending early at Kiryat Gat (7000) folded into suspension
            {
                "id": "suspension:6900-1600",
                "kind": "suspension",
                "level": "partSuspended",
                "source": "announcement",
                "section": {
                    "fromStationId": "6900",
                    "toStationId": "1600",
                    "stationIds": ["6900", "5010", "5000", "4900", "4600"],
                },
                "trains": [
                    _affected_train(
                        40,
                        "curtailed",
                        origin="7320",
                        destination="1600",
                        departure="2026-10-23T14:40:00",
                        arrival="2026-10-23T17:58:00",
                        actual_destination="7000",
                    )
                ],
            },
        ],
    )
    status = parse_service_status(payload)

    # HaShalom (4600) -> Mazkeret Batya (6900): only southbound #37 stops before 6900.
    southbound_to_mazkeret = route_stopped_early_trains(status, "4600", "6900")
    assert [item.train.train_number for item in southbound_to_mazkeret] == ["37"]

    # Mazkeret Batya (6900) -> Be'er Sheva (7320): both #39 (ends at 6900) and #37 (ends at 5000).
    mazkeret_to_beer_sheva = route_stopped_early_trains(status, "6900", "7320")
    assert [item.train.train_number for item in mazkeret_to_beer_sheva] == ["39", "37"]

    # Be'er Sheva (7320) -> Mazkeret Batya (6900): northbound #40 stops early at Kiryat Gat (7000).
    beer_sheva_to_mazkeret = route_stopped_early_trains(status, "7320", "6900")
    assert [item.train.train_number for item in beer_sheva_to_mazkeret] == ["40"]

    # Mazkeret Batya (6900) -> HaShalom (4600): northbound #40 also fails to reach 6900 -> 4600.
    mazkeret_to_north = route_stopped_early_trains(status, "6900", "4600")
    assert [item.train.train_number for item in mazkeret_to_north] == ["40"]


def test_replacement_train_and_late_start_semantics() -> None:
    payload = _service_status_payload(
        level="minorDelays",
        disruptions=[
            {
                "id": "skippedStops:partlyCancelled",
                "kind": "skippedStops",
                "partlyCancelled": True,
                "level": "minorDelays",
                "source": "realtime",
                "section": None,
                "trains": [
                    # Curtailed at Haifa (2100), but replacement #8037 covers 3500 -> 7320 seamlessly
                    _affected_train(
                        37,
                        "curtailed",
                        actual_destination="2100",
                        skipped=[],
                        replacement={
                            "trainNumber": 8037,
                            "originStationId": "3500",
                            "destinationStationId": "7320",
                            "departureTime": "2026-10-23T16:00:00",
                        },
                    ),
                    # Curtailed at Lod (5000), replacement #8039 only starts at Lod (5000) —
                    # riders from 4600 still get off early at Lod.
                    _affected_train(
                        39,
                        "curtailed",
                        departure="2026-10-23T14:15:00",
                        arrival="2026-10-23T17:53:00",
                        actual_destination="5000",
                        skipped=[],
                        replacement={
                            "trainNumber": 8039,
                            "originStationId": "5000",
                            "destinationStationId": "7320",
                            "departureTime": "2026-10-23T16:40:00",
                        },
                    ),
                    # Late start at Lod (5000) — misses 4600, serves 6900 -> 7320
                    _affected_train(
                        41,
                        "skippingStops",
                        departure="2026-10-23T15:15:00",
                        arrival="2026-10-23T18:53:00",
                        actual_origin="5000",
                        skipped=["1600", "2100", "3500", "3600", "3700", "4600", "4900"],
                    ),
                ],
            }
        ],
    )
    status = parse_service_status(payload)

    hashalom_to_mazkeret_disruptions = route_train_disruptions(status, "4600", "6900")
    assert [
        (item.train.train_number, item.reason, item.stopped_early)
        for item in hashalom_to_mazkeret_disruptions
    ] == [
        ("41", "late_start", False),
        ("39", "curtailed", True),
    ]
    # Train #37 is seamlessly replaced for 4600 -> 6900, and #41 serves 6900 -> 7320.
    assert route_train_disruptions(status, "6900", "7320") == []


def test_cancelled_train_keeps_fast_polling() -> None:
    now = datetime(2026, 10, 23, 15, 50, tzinfo=ISRAEL_TZ)
    cancelled = Journey(
        datetime(2026, 10, 23, 16, 17, tzinfo=ISRAEL_TZ),
        None,
        0,
        "2",
        "39",
        1,
        True,
    )
    assert next_update_interval([cancelled], now).total_seconds() == 30


async def test_in_flight_early_stop_alerts_future_riders(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An already-departed train stopping early at Lod flips stopped_early on while slot 0 shows the next train."""
    # 15:35 Israel time (UTC+3 in October)
    freezer.move_to("2026-10-23 12:35:00+00:00")
    timetable = {
        "result": {
            "travels": [
                _timetable_train(37, "2026-10-23T15:17:00", "2026-10-23T15:54:00"),
                _timetable_train(39, "2026-10-23T16:17:00", "2026-10-23T16:54:00"),
                _timetable_train(13, "2026-10-23T16:48:00", "2026-10-23T17:23:00"),
            ]
        }
    }
    service_status = _service_status_payload(
        level="severeDelays",
        disruptions=[
            {
                "id": "skippedStops:partlyCancelled",
                "kind": "skippedStops",
                "partlyCancelled": True,
                "level": "severeDelays",
                "source": "realtime",
                "section": {
                    "fromStationId": "5010",
                    "toStationId": "7320",
                    "stationIds": ["5010", "6900", "6150", "7000", "8550", "7300", "7320"],
                },
                "trains": [
                    _affected_train(
                        37,
                        "curtailed",
                        departure="2026-10-23T13:15:00",
                        arrival="2026-10-23T16:53:00",
                        actual_destination="5000",
                        skipped=["5010", "6900", "6150", "7000", "8550", "7300", "7320"],
                    )
                ],
            }
        ],
    )
    aioclient_mock.get(SERVICE_STATUS_URL, json=service_status)
    aioclient_mock.get(f"{API_URL}?date=2026-10-24", json=EMPTY_TIMETABLE)
    aioclient_mock.get(API_URL, json=timetable)

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="4600 6900",
        title="Tel Aviv - HaShalom → Mazkeret Batya",
        data={"from": "4600", "to": "6900"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Next upcoming train is #39 (16:17), normal.
    assert (
        hass.states.get("sensor.tel_aviv_hashalom_mazkeret_batya_train_number").state
        == "39"
    )
    assert (
        hass.states.get("binary_sensor.tel_aviv_hashalom_mazkeret_batya_cancelled").state
        == "off"
    )

    # Route-level service status & stopped_early reflect the in-flight train #37 curtailed at Lod!
    status_state = hass.states.get(
        "sensor.tel_aviv_hashalom_mazkeret_batya_service_status"
    )
    assert status_state.state == "severe_delays"
    assert status_state.attributes["realtime_available"] is True
    assert status_state.attributes["lines"][0]["id"] == "3"

    early_state = hass.states.get(
        "binary_sensor.tel_aviv_hashalom_mazkeret_batya_stopped_early"
    )
    assert early_state.state == "on"
    assert early_state.attributes["count"] == 1
    assert early_state.attributes["train_numbers"] == ["37"]
    assert early_state.attributes["latest_train_number"] == "37"
    assert early_state.attributes["latest_actual_destination"] == "Lod"
    assert early_state.attributes["latest_actual_destination_he"] == "לוד"
    assert early_state.attributes["latest_actual_destination_id"] == "5000"
    assert (
        early_state.attributes["latest_route_departure"]
        == "2026-10-23T15:17:00+03:00"
    )


async def test_vanished_curtailed_train_recovered_and_restored(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A train dropped from Israel Railways timetable after curtailment stays listed as cancelled, then restores."""
    freezer.move_to("2026-10-23 12:50:00+00:00")  # 15:50 Israel time
    full_timetable = {
        "result": {
            "travels": [
                _timetable_train(39, "2026-10-23T16:17:00", "2026-10-23T16:54:00"),
                _timetable_train(13, "2026-10-23T16:48:00", "2026-10-23T17:23:00"),
                _timetable_train(41, "2026-10-23T17:17:00", "2026-10-23T17:54:00"),
            ]
        }
    }
    timetable_without_39 = {
        "result": {
            "travels": [
                _timetable_train(13, "2026-10-23T16:48:00", "2026-10-23T17:23:00"),
                _timetable_train(41, "2026-10-23T17:17:00", "2026-10-23T17:54:00"),
            ]
        }
    }
    curtailed_status = _service_status_payload(
        level="severeDelays",
        disruptions=[
            {
                "id": "skippedStops:partlyCancelled",
                "kind": "skippedStops",
                "partlyCancelled": True,
                "level": "severeDelays",
                "source": "realtime",
                "section": None,
                "trains": [
                    _affected_train(
                        39,
                        "curtailed",
                        departure="2026-10-23T14:15:00",
                        arrival="2026-10-23T17:53:00",
                        actual_destination="5010",
                        skipped=["6900", "6150", "7000", "8550", "7300", "7320"],
                    )
                ],
            }
        ],
    )

    aioclient_mock.get(SERVICE_STATUS_URL, json=_service_status_payload())
    aioclient_mock.get(f"{API_URL}?date=2026-10-24", json=EMPTY_TIMETABLE)
    aioclient_mock.get(API_URL, json=full_timetable)

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="4600 6900",
        title="Tel Aviv - HaShalom → Mazkeret Batya",
        data={"from": "4600", "to": "6900"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (
        hass.states.get("binary_sensor.tel_aviv_hashalom_mazkeret_batya_cancelled").state
        == "off"
    )
    assert (
        hass.states.get(
            "binary_sensor.tel_aviv_hashalom_mazkeret_batya_stopped_early"
        ).state
        == "off"
    )

    # Step 1: /service-status reports #39 curtailed to Ramla (5010). Even before the
    # route timetable refreshes, the status listener updates cancelled immediately.
    aioclient_mock.clear_requests()
    aioclient_mock.get(SERVICE_STATUS_URL, json=curtailed_status)
    aioclient_mock.get(f"{API_URL}?date=2026-10-24", json=EMPTY_TIMETABLE)
    aioclient_mock.get(API_URL, json=timetable_without_39)

    await entry.runtime_data.status_coordinator.async_refresh()
    await hass.async_block_till_done()

    cancelled_state = hass.states.get(
        "binary_sensor.tel_aviv_hashalom_mazkeret_batya_cancelled"
    )
    assert cancelled_state.state == "on"
    assert cancelled_state.attributes["reason"] == "curtailed"
    assert cancelled_state.attributes["actual_destination"] == "Ramla"
    assert cancelled_state.attributes["actual_destination_he"] == "רמלה"
    assert cancelled_state.attributes["actual_destination_id"] == "5010"

    # Step 2: Timetable refreshes and Israel Railways has dropped #39 from travels;
    # #39 stays in slot 0 via baseline recovery instead of vanishing.
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert (
        hass.states.get("sensor.tel_aviv_hashalom_mazkeret_batya_train_number").state
        == "39"
    )
    assert (
        hass.states.get("binary_sensor.tel_aviv_hashalom_mazkeret_batya_cancelled").state
        == "on"
    )

    # Step 3: Train #39 is restored on both endpoints.
    aioclient_mock.clear_requests()
    aioclient_mock.get(SERVICE_STATUS_URL, json=_service_status_payload())
    aioclient_mock.get(f"{API_URL}?date=2026-10-24", json=EMPTY_TIMETABLE)
    aioclient_mock.get(API_URL, json=full_timetable)

    await entry.runtime_data.status_coordinator.async_refresh()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert (
        hass.states.get("binary_sensor.tel_aviv_hashalom_mazkeret_batya_cancelled").state
        == "off"
    )
    assert (
        hass.states.get(
            "binary_sensor.tel_aviv_hashalom_mazkeret_batya_stopped_early"
        ).state
        == "off"
    )


async def test_vanished_train_recovered_from_station_board_on_startup(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """When HA boots after Israel Railways already removed a cancelled train, recover its time from the station board."""
    freezer.move_to("2026-10-23 13:00:00+00:00")  # 16:00 Israel time
    timetable_without_39 = {
        "result": {
            "travels": [
                _timetable_train(13, "2026-10-23T16:48:00", "2026-10-23T17:23:00"),
                _timetable_train(41, "2026-10-23T17:17:00", "2026-10-23T17:54:00"),
            ]
        }
    }
    cancelled_status = _service_status_payload(
        level="severeDelays",
        disruptions=[
            {
                "id": "cancellations:line",
                "kind": "cancellations",
                "level": "severeDelays",
                "source": "realtime",
                "section": None,
                "trains": [
                    _affected_train(
                        39,
                        "cancelled",
                        departure="2026-10-23T14:15:00",
                        arrival="2026-10-23T17:53:00",
                    )
                ],
            }
        ],
    )
    station_board = {
        "stationId": "4600",
        "lines": [
            {
                "lineId": "3",
                "directions": [
                    {
                        "towardsStationId": "7320",
                        "trains": [
                            {
                                "trainNumber": 39,
                                "time": "2026-10-23T16:17:00",
                                "delayMinutes": 0,
                                "platform": 2,
                                "destinationStationId": "7320",
                                "cancelled": True,
                            }
                        ],
                    }
                ],
            }
        ],
    }

    board_url = STATION_DEPARTURES_URL_TEMPLATE.format(station_id="4600")
    aioclient_mock.get(SERVICE_STATUS_URL, json=cancelled_status)
    aioclient_mock.get(board_url, json=station_board)
    aioclient_mock.get(f"{API_URL}?date=2026-10-24", json=EMPTY_TIMETABLE)
    aioclient_mock.get(API_URL, json=timetable_without_39)

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="4600 6900",
        title="Tel Aviv - HaShalom → Mazkeret Batya",
        data={"from": "4600", "to": "6900"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (
        hass.states.get("sensor.tel_aviv_hashalom_mazkeret_batya_train_number").state
        == "39"
    )
    assert (
        hass.states.get("sensor.tel_aviv_hashalom_mazkeret_batya_departure").state
        == "2026-10-23T13:17:00+00:00"
    )
    cancelled_state = hass.states.get(
        "binary_sensor.tel_aviv_hashalom_mazkeret_batya_cancelled"
    )
    assert cancelled_state.state == "on"
    assert cancelled_state.attributes["reason"] == "cancelled"

    board_calls = [
        call for call in aioclient_mock.mock_calls if str(call[1]).startswith(board_url)
    ]
    assert len(board_calls) == 1


async def test_shared_status_coordinator_and_clean_unload(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Multiple route entries share one /service-status coordinator and clean it up on unload."""
    freezer.move_to("2026-10-23 12:35:00+00:00")
    curtailed_southbound = _service_status_payload(
        level="severeDelays",
        disruptions=[
            {
                "id": "skippedStops:partlyCancelled",
                "kind": "skippedStops",
                "partlyCancelled": True,
                "level": "severeDelays",
                "source": "realtime",
                "section": None,
                "trains": [
                    _affected_train(
                        37,
                        "curtailed",
                        origin="1600",
                        destination="7320",
                        departure="2026-10-23T13:15:00",
                        arrival="2026-10-23T16:53:00",
                        actual_destination="5000",
                    )
                ],
            }
        ],
    )
    aioclient_mock.get(SERVICE_STATUS_URL, json=curtailed_southbound)
    aioclient_mock.get(
        STATION_DEPARTURES_URL_TEMPLATE.format(station_id="4600"),
        json={"stationId": "4600", "lines": []},
    )
    aioclient_mock.get(f"{API_URL}?date=2026-10-24", json=EMPTY_TIMETABLE)
    aioclient_mock.get(API_URL, json=EMPTY_TIMETABLE)

    southbound = MockConfigEntry(
        domain=DOMAIN,
        unique_id="4600 6900",
        title="Tel Aviv - HaShalom → Mazkeret Batya",
        data={"from": "4600", "to": "6900"},
    )
    northbound = MockConfigEntry(
        domain=DOMAIN,
        unique_id="6900 4600",
        title="Mazkeret Batya → Tel Aviv - HaShalom",
        data={"from": "6900", "to": "4600"},
    )
    southbound.add_to_hass(hass)
    northbound.add_to_hass(hass)

    await asyncio.gather(
        hass.config_entries.async_setup(southbound.entry_id),
        hass.config_entries.async_setup(northbound.entry_id),
    )
    await hass.async_block_till_done()

    assert southbound.runtime_data.status_coordinator is northbound.runtime_data.status_coordinator
    status_calls = [
        call
        for call in aioclient_mock.mock_calls
        if str(call[1]).startswith(SERVICE_STATUS_URL)
    ]
    assert len(status_calls) == 1

    # Southbound sees the early stop; northbound does not.
    assert (
        hass.states.get(
            "binary_sensor.tel_aviv_hashalom_mazkeret_batya_stopped_early"
        ).state
        == "on"
    )
    assert (
        hass.states.get(
            "binary_sensor.mazkeret_batya_tel_aviv_hashalom_stopped_early"
        ).state
        == "off"
    )

    # Unload first entry — shared status coordinator stays active for the second.
    assert await hass.config_entries.async_unload(southbound.entry_id)
    assert DOMAIN in hass.data

    # Unload second entry — shared status coordinator is shut down and removed.
    assert await hass.config_entries.async_unload(northbound.entry_id)
    assert DOMAIN not in hass.data


async def test_service_status_outage_does_not_block_route_setup(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A 503 on /service-status leaves status entities unavailable without failing route setup."""
    freezer.move_to("2026-10-23 12:10:00+00:00")
    aioclient_mock.get(SERVICE_STATUS_URL, status=503)
    aioclient_mock.get(f"{API_URL}?date=2026-10-24", json=EMPTY_TIMETABLE)
    aioclient_mock.get(
        API_URL,
        json={
            "result": {
                "travels": [
                    _timetable_train(39, "2026-10-23T16:17:00", "2026-10-23T16:54:00")
                ]
            }
        },
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="4600 6900",
        title="Tel Aviv - HaShalom → Mazkeret Batya",
        data={"from": "4600", "to": "6900"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert (
        hass.states.get("sensor.tel_aviv_hashalom_mazkeret_batya_train_number").state
        == "39"
    )
    assert (
        hass.states.get(
            "sensor.tel_aviv_hashalom_mazkeret_batya_service_status"
        ).state
        == "unavailable"
    )
    assert (
        hass.states.get(
            "binary_sensor.tel_aviv_hashalom_mazkeret_batya_stopped_early"
        ).state
        == "unavailable"
    )
