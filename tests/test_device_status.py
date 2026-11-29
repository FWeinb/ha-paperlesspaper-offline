"""Device status headers on the frame's requests, merged with Bluetooth readings."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.paperlessoffline.ble import SETTING_CHARACTERISTICS
from custom_components.paperlessoffline.const import (
    CONF_CLIENT_ID,
    CONF_PANEL,
    CONF_TOKEN,
    DOMAIN,
    EVENT_FRAME_WAKE,
)
from custom_components.paperlessoffline.frame import device_status_headers, parse_device_status

from .conftest import CLIENT_ID, TOKEN
from .test_ble_sync import ADDRESS, fake_session  # noqa: F401

IMAGE_URL = f"/api/paperlessoffline/{TOKEN}/image.bmp"
SETTINGS_URL = f"/api/paperlessoffline/{TOKEN}/settings.json"
STATUS = {
    "X-OpenPaper-Battery-Millivolts": "4012",
    "X-OpenPaper-USB-Connected": "0",
    "X-OpenPaper-Charging": "1",
    "X-OpenPaper-Firmware-Version": "1.2.3",
    "X-OpenPaper-Display": "epd7",
    "X-OpenPaper-Wakeup": "button",
    "X-OpenPaper-WiFi-RSSI": "-67",
    "X-OpenPaper-Orientation": "2",
}


def test_headers_are_collected_and_parsed() -> None:
    raw = device_status_headers({**STATUS, "Host": "ha", "X-OpenPaper-": "x"})
    assert raw == {
        "battery_millivolts": "4012",
        "usb_connected": "0",
        "charging": "1",
        "firmware_version": "1.2.3",
        "display": "epd7",
        "wakeup": "button",
        "wifi_rssi": "-67",
        "orientation": "2",
    }
    assert parse_device_status(raw) == {
        "voltage": 4012,
        "usb": False,
        "charging": True,
        "rssi": -67,
        "orientation": 2,
    }


def test_parse_ignores_bad_values() -> None:
    raw = {"battery_millivolts": "x", "usb_connected": "2", "charging": "1", "orientation": "9"}
    assert parse_device_status({**raw, "wifi_rssi": ""}) == {"charging": True}
    assert parse_device_status({}) == {}


async def test_wake_feeds_entities(hass: HomeAssistant, hass_client_no_auth, loaded_entry) -> None:
    client = await hass_client_no_auth()
    await client.get(IMAGE_URL, headers=STATUS)
    await hass.async_block_till_done()
    voltage = hass.states.get("sensor.kitchen_battery_voltage")
    assert float(voltage.state) == pytest.approx(4.012)
    assert voltage.attributes["source"] == "wake"
    assert voltage.attributes["last_read"]
    assert hass.states.get("binary_sensor.kitchen_charging").state == "on"
    assert hass.states.get("binary_sensor.kitchen_usb_power").state == "off"
    assert loaded_entry.runtime_data.status_reading("rssi")[:2] == (-67, "wake")
    last_seen = hass.states.get("sensor.kitchen_last_seen")
    assert last_seen.attributes["device_status"]["firmware_version"] == "1.2.3"
    assert last_seen.attributes["wake_reason"] == "button"


async def test_panel_status_uses_device_status(
    hass: HomeAssistant, hass_client_no_auth, hass_ws_client, loaded_entry
) -> None:
    client = await hass_client_no_auth()
    await client.get(IMAGE_URL, headers=STATUS)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": f"{DOMAIN}/frames"})
    status = (await ws.receive_json())["result"]["frames"][0]["status"]
    assert status["voltage"] == 4012
    assert status["charging"] is True
    assert status["usb"] is False
    assert status["rssi"] == -67
    assert status["read_at"]


async def test_settings_request_reports_status_and_wake_reason(
    hass: HomeAssistant, hass_client_no_auth, loaded_entry
) -> None:
    events = async_capture_events(hass, EVENT_FRAME_WAKE)
    client = await hass_client_no_auth()
    await client.get(SETTINGS_URL, headers=STATUS)
    await hass.async_block_till_done()
    assert events[-1].data["wake_reason"] == "button"
    assert loaded_entry.runtime_data.status_reading("voltage")[0] == 4012

    # A wake without the header has no reason, not the last one.
    await client.get(SETTINGS_URL)
    await hass.async_block_till_done()
    assert events[-1].data["wake_reason"] is None
    assert hass.states.get("sensor.kitchen_last_seen").attributes["wake_reason"] is None


async def test_orientation_sensor(hass: HomeAssistant, hass_client_no_auth, loaded_entry) -> None:
    entry = er.async_get(hass).async_get("sensor.kitchen_orientation")
    assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entry.entity_category is er.EntityCategory.DIAGNOSTIC
    manager = loaded_entry.runtime_data
    client = await hass_client_no_auth()
    await client.get(IMAGE_URL, headers=STATUS)
    assert manager.status_reading("orientation")[0] == 2


async def test_newest_reading_wins_and_last_value_is_kept(
    hass: HomeAssistant,
    hass_client_no_auth,
    loaded_entry,
    fake_session,  # noqa: F811
    freezer: FrozenDateTimeFactory,
) -> None:
    manager = loaded_entry.runtime_data
    client = await hass_client_no_auth()
    await client.get(IMAGE_URL, headers=STATUS)
    freezer.tick(timedelta(minutes=5))
    assert await manager.async_ble_sync(ADDRESS)
    await hass.async_block_till_done()
    voltage = hass.states.get("sensor.kitchen_battery_voltage")
    assert float(voltage.state) == pytest.approx(3.912)
    assert voltage.attributes["source"] == "bluetooth"

    freezer.tick(timedelta(minutes=5))
    await client.get(IMAGE_URL, headers={"X-OpenPaper-Battery-Millivolts": "3800"})
    await hass.async_block_till_done()
    voltage = hass.states.get("sensor.kitchen_battery_voltage")
    assert float(voltage.state) == pytest.approx(3.8)
    assert voltage.attributes["source"] == "wake"
    # usb was not in the newest request: the Bluetooth value stays, flagged as such.
    usb = hass.states.get("binary_sensor.kitchen_usb_power")
    assert usb.state == "on"
    assert usb.attributes["source"] == "bluetooth"
    # The raw headers are those of the newest request.
    attrs = hass.states.get("sensor.kitchen_last_seen").attributes
    assert attrs["device_status"] == {"battery_millivolts": "3800"}

    # A request without status headers changes nothing.
    freezer.tick(timedelta(hours=2))
    await client.get(IMAGE_URL)
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.kitchen_battery_voltage").state) == pytest.approx(3.8)
    attrs = hass.states.get("sensor.kitchen_last_seen").attributes
    assert attrs["device_status"] == {"battery_millivolts": "3800"}


async def test_firmware_version_updates_device_and_persists(
    hass: HomeAssistant, hass_client_no_auth, loaded_entry
) -> None:
    devices = dr.async_get(hass)

    def sw_version() -> str | None:
        device = devices.async_get_device_by_identifier((DOMAIN, CLIENT_ID), loaded_entry.entry_id)
        return device.sw_version

    assert sw_version() == "offline firmware"
    client = await hass_client_no_auth()
    await client.get(IMAGE_URL, headers=STATUS)
    assert sw_version() == "1.2.3"
    assert loaded_entry.runtime_data.state.fw == "1.2.3"

    await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert loaded_entry.runtime_data.state.fw == "1.2.3"
    assert sw_version() == "1.2.3"


async def test_no_telemetry_setting(hass: HomeAssistant, hass_client_no_auth, loaded_entry) -> None:
    client = await hass_client_no_auth()
    assert "telemetry" not in await (await client.get(SETTINGS_URL)).json()
    assert hass.states.get("switch.kitchen_telemetry") is None
    # 1000000d is the firmware version characteristic (read only) now.
    assert "telemetry" not in dict(SETTING_CHARACTERISTICS)


async def test_migration_removes_telemetry_switch(hass: HomeAssistant) -> None:
    hass.config.internal_url = "http://192.168.1.10:8123"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Old",
        unique_id=CLIENT_ID,
        version=1,
        minor_version=2,
        data={CONF_CLIENT_ID: CLIENT_ID, CONF_PANEL: "epd7", CONF_TOKEN: TOKEN},
        options={"telemetry": False, "motion_wakeup": True},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "switch", DOMAIN, f"{CLIENT_ID}_telemetry", config_entry=entry
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 3
    assert dict(entry.options) == {"motion_wakeup": True}
    assert registry.async_get(old.entity_id) is None
