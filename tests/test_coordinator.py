"""Unit tests for VivosunCoordinator lifecycle orchestration."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, ClassVar, cast

import pytest
from homeassistant.components.climate.const import HVACAction, HVACMode
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.vivosun_growhub.api import VivosunApiClient
from custom_components.vivosun_growhub.aws_auth import AWS_CREDENTIAL_REFRESH_SKEW, AwsCredentials
from custom_components.vivosun_growhub.camera import VivosunGrowCamEntity
from custom_components.vivosun_growhub.camera import async_setup_entry as async_setup_camera
from custom_components.vivosun_growhub.climate import VivosunHeaterClimateEntity
from custom_components.vivosun_growhub.climate import async_setup_entry as async_setup_climate
from custom_components.vivosun_growhub.const import (
    CONF_CAMERA_IPS,
    DOMAIN,
    TOPIC_CHANNEL_APP,
    TOPIC_SHADOW_GET,
    TOPIC_SHADOW_GET_ACCEPTED,
    TOPIC_SHADOW_UPDATE,
    TOPIC_SHADOW_UPDATE_ACCEPTED,
    TOPIC_SHADOW_UPDATE_REJECTED,
)
from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.devices import model_from_client_id
from custom_components.vivosun_growhub.diagnostics import async_get_config_entry_diagnostics
from custom_components.vivosun_growhub.exceptions import (
    VivosunAuthError,
    VivosunConnectionError,
    VivosunResponseError,
)
from custom_components.vivosun_growhub.garden_topology import GardenTopology
from custom_components.vivosun_growhub.gardens import (
    Garden,
    GardenInventory,
    GardenMember,
    GardenPlans,
    parse_garden_plans,
)
from custom_components.vivosun_growhub.manual_preferences import ManualPreferences
from custom_components.vivosun_growhub.models import (
    AuthTokens,
    AwsIdentity,
    CaptureDevice,
    DeviceInfo,
    MqttRoute,
    RuntimeData,
)
from custom_components.vivosun_growhub.mqtt_client import MQTTConnectionError
from custom_components.vivosun_growhub.redaction import redact_topic
from custom_components.vivosun_growhub.select import VivosunSpectrumSelect
from custom_components.vivosun_growhub.sensor import async_setup_entry as async_setup_sensors
from custom_components.vivosun_growhub.support_capture import SUPPORT_CAPTURE_MAX_STAGE_RESULTS

if TYPE_CHECKING:
    from collections.abc import Callable

    import aiohttp
    from homeassistant.components.sensor import SensorEntity
    from homeassistant.core import HomeAssistant, State
    from homeassistant.helpers.entity import Entity
    from pytest import MonkeyPatch


class _ApiStub:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.plan_stage_info_calls: list[str] = []
        self.tokens = AuthTokens(
            access_token="access",
            login_token="login",
            refresh_token="refresh",
            user_id="user-1",
        )
        self.devices = [
            DeviceInfo(
                device_id="device-2",
                model='2',
                mqtt_route=MqttRoute("thing-2", "topic/2"),
                name="Device B",
                online=True,
                scene_id=66079,
                device_type="humidifier",
            ),
            DeviceInfo(
                device_id="device-1",
                model='1',
                mqtt_route=MqttRoute("thing-1", "topic/1"),
                name="Device A",
                online=True,
                scene_id=66078,
                device_type="controller",
            ),
        ]
        self.identity = AwsIdentity(
            aws_host="example.iot.us-east-2.amazonaws.com",
            aws_region="us-east-2",
            aws_identity_id="us-east-2:identity-1",
            aws_open_id_token="openid-token",
            aws_port=443,
        )
        self.point_log: dict[str, int | None] = {}
        self.capture_devices_override: list[CaptureDevice] | None = None

    @property
    def capture_devices(self) -> list[CaptureDevice]:
        if self.capture_devices_override is not None:
            return self.capture_devices_override
        return [
            CaptureDevice(d.mqtt_route.thing, d.device_id, d.mqtt_route.channel_prefix, d.name, d.device_type)
            for d in self.devices
            if d.mqtt_route is not None
        ]

    async def login(self, _email: str, _password: str) -> AuthTokens:
        self.calls.append("login")
        return self.tokens

    async def get_devices(self, _tokens: AuthTokens) -> list[DeviceInfo]:
        self.calls.append("get_devices")
        return self.devices

    async def get_aws_identity(self, _tokens: AuthTokens) -> AwsIdentity:
        self.calls.append("get_aws_identity")
        return self.identity

    async def get_point_log(
        self,
        _tokens: AuthTokens,
        device: DeviceInfo,
        *,
        start_time: int,
        end_time: int,
    ) -> dict[str, int | None]:
        _ = (device, start_time, end_time)
        self.calls.append("get_point_log")
        return dict(self.point_log)

    async def get_plan_stage_info(self, _tokens: AuthTokens, stage_id: str) -> object:
        self.plan_stage_info_calls.append(stage_id)
        from custom_components.vivosun_growhub.models import PlanStageInfo

        return PlanStageInfo(stage_name="Seedling", icon="", content={"light": {"slot": []}})


class _AwsAuthStub:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self._credentials_responses: list[AwsCredentials] = []
        self.credentials_requested_event = asyncio.Event()

    def queue_credentials(self, credentials: AwsCredentials) -> None:
        self._credentials_responses.append(credentials)

    async def get_credentials_for_identity(self, _identity: AwsIdentity) -> AwsCredentials:
        self.calls.append("get_credentials_for_identity")
        self.credentials_requested_event.set()
        if not self._credentials_responses:
            raise AssertionError("No credentials queued")
        return self._credentials_responses.pop(0)

    def sigv4_sign_mqtt_url(self, *, endpoint: str, region: str, credentials: AwsCredentials) -> str:
        self.calls.append("sigv4_sign_mqtt_url")
        _ = credentials
        return f"wss://{endpoint}/mqtt?region={region}"

    def credentials_need_refresh(self, credentials: AwsCredentials) -> bool:
        now = datetime.now(tz=UTC)
        return credentials.expiration - now <= AWS_CREDENTIAL_REFRESH_SKEW


class _MqttStub:
    instances: ClassVar[list[_MqttStub]] = []
    connect_failures_remaining: ClassVar[int] = 0
    auth_failures_remaining: ClassVar[int] = 0
    instance_created_event: ClassVar[asyncio.Event] = asyncio.Event()

    def __init__(
        self,
        *,
        websocket_url: str,
        thing: str,
        topic_prefix: str,
        client_id: str | None = None,
        **_kwargs: object,
    ) -> None:
        self.websocket_url = websocket_url
        self.thing = thing
        self.topic_prefix = topic_prefix
        self.client_id = client_id
        self._callbacks: list[object] = []
        self.published: list[tuple[str, bytes, int, bool]] = []
        self.subscribed_topics: list[tuple[str, int]] = []
        self.connected = False
        self.connect_calls = 0
        self.disconnect_calls = 0
        _MqttStub.instances.append(self)
        _MqttStub.instance_created_event.set()

    @property
    def is_connected(self) -> bool:
        return self.connected

    def add_message_callback(self, callback: object) -> None:
        self._callbacks.append(callback)

    async def connect(self) -> None:
        self.connect_calls += 1
        if _MqttStub.auth_failures_remaining > 0:
            _MqttStub.auth_failures_remaining -= 1
            raise VivosunAuthError("expired")
        if _MqttStub.connect_failures_remaining > 0:
            _MqttStub.connect_failures_remaining -= 1
            raise RuntimeError("connect failed")
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False

    async def publish(self, topic: str, payload: bytes, qos: int = 0, retain: bool = False) -> None:
        self.published.append((topic, payload, qos, retain))
        if self.client_id and self.client_id.startswith("ha-vivosun-probe-") and topic.endswith("/shadow/get"):
            request = json.loads(payload)
            await self.emit(
                topic + "/accepted",
                json.dumps(
                    {
                        "clientToken": request["clientToken"],
                        "state": {"reported": {"mode": 2}},
                    }
                ).encode(),
            )

    async def subscribe(self, topics: list[tuple[str, int]]) -> None:
        self.subscribed_topics.extend(topics)

    async def emit(self, topic: str, payload: bytes, qos: int = 0) -> None:
        for callback in self._callbacks:
            await callback(topic, payload, qos)


def _credentials(expiration: datetime) -> AwsCredentials:
    return AwsCredentials(
        access_key_id="ASIA",
        secret_access_key="secret",
        session_token="session",
        expiration=expiration,
    )


def _patch_coordinator_deps(monkeypatch: MonkeyPatch, api: _ApiStub, aws_auth: _AwsAuthStub) -> None:
    _MqttStub.instances.clear()
    _MqttStub.connect_failures_remaining = 0
    _MqttStub.auth_failures_remaining = 0
    _MqttStub.instance_created_event = asyncio.Event()
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator.VivosunApiClient", lambda _session: api)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator.AwsAuthClient", lambda _session: aws_auth)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator.MQTTClient", _MqttStub)


async def _wait_for_mqtt_instances(expected_count: int, max_wait_seconds: float = 2.0) -> None:
    while len(_MqttStub.instances) < expected_count:
        await asyncio.wait_for(_MqttStub.instance_created_event.wait(), timeout=max_wait_seconds)
        _MqttStub.instance_created_event.clear()


async def _wait_for_credential_requests(
    stub: _AwsAuthStub,
    expected_count: int,
    max_wait_seconds: float = 2.0,
) -> None:
    while stub.calls.count("get_credentials_for_identity") < expected_count:
        await asyncio.wait_for(stub.credentials_requested_event.wait(), timeout=max_wait_seconds)
        stub.credentials_requested_event.clear()


async def _wait_for_mqtt_connected(
    coordinator: VivosunCoordinator,
    max_wait_seconds: float = 3.0,
) -> None:
    while not coordinator.is_mqtt_connected:
        await asyncio.wait_for(_MqttStub.instance_created_event.wait(), timeout=max_wait_seconds)
        _MqttStub.instance_created_event.clear()


def _garden_inventory(*, moved: bool = False, added: bool = False) -> GardenInventory:
    """Three independently listed synthetic gardens, including an empty one."""
    first = [GardenMember("device-1", "thing-1")]
    second = [] if moved else [GardenMember("device-2", "thing-2")]
    if moved:
        first.append(GardenMember("device-2", "thing-2"))
    if added:
        second.append(GardenMember("device-3", "thing-3"))
    return GardenInventory((
        Garden(66078, 600, "First", "Europe/Berlin", tuple(first)),
        Garden(66079, 600, "Second", "Europe/Berlin", tuple(second)),
        Garden(66080, 600, "Empty", "Europe/Berlin", ()),
    ))


class _GardenApiStub(_ApiStub):
    def __init__(self) -> None:
        super().__init__()
        self.gardens = _garden_inventory()
        self.failure: Exception | None = None
        self.plan_failures: set[int] = set()
        self.plan_errors: dict[int, Exception] = {}
        self.plans: dict[int, GardenPlans] = {}

    async def get_gardens(self, _tokens: AuthTokens) -> GardenInventory:
        self.calls.append("get_gardens")
        if self.failure:
            raise self.failure
        return self.gardens

    async def get_garden_plans(self, _tokens: AuthTokens, scene_id: int) -> GardenPlans:
        self.calls.append(f"get_garden_plans:{scene_id}")
        if scene_id in self.plan_errors:
            raise self.plan_errors[scene_id]
        if scene_id in self.plan_failures:
            raise VivosunResponseError("synthetic plan failure")
        return self.plans.get(scene_id, GardenPlans(scene_id, ()))


def _running_garden_recipe(scene_id: int) -> GardenPlans:
    """Synthetic cloud plan with a running stage and light schedule."""
    plan_id = scene_id + 100
    return parse_garden_plans({
        "scene": {"sceneId": scene_id},
        "iotUserPlanList": [{
            "sceneId": scene_id, "userPlanId": plan_id, "userRecipeId": 1,
            "name": "Photoperiod", "needSync": False, "iotDeviceList": [],
            "userPlanStageList": [{
                "userPlanStageId": scene_id + 200, "userPlanId": plan_id,
                "stageFlag": "stage1", "stageName": "Vegetative", "icon": "",
                "sort": 1, "startTime": 1, "timeOffset": 0,
                "contentUpdate": 1, "planMode": 1,
                "planStageContent": json.dumps({"light": {"slot": [
                    {"time": 360, "level": 70}, {"time": 1080, "level": 0},
                ]}}),
            }],
        }],
    }, scene_id=scene_id)


def _seedling_garden_recipe(scene_id: int, *, active: bool) -> GardenPlans:
    """An independently configured Seedling stage in the garden REST response."""
    recipe = _running_garden_recipe(scene_id)
    plan = recipe.plans[0]
    stage = replace(plan.stages[0], name="Seedling", start_time=1 if active else 0)
    return GardenPlans(scene_id, (replace(plan, name="Autoflower", stages=(stage,)),))


async def _wait_for_garden_stage(coordinator: VivosunCoordinator, scene_id: int, name: str) -> None:
    from custom_components.vivosun_growhub.garden_display import select_garden_plan

    async def changed() -> None:
        while True:
            read = coordinator.garden_plan_read(scene_id)
            if read.status == "current" and read.plans is not None:
                selected = select_garden_plan(read.plans, int(datetime.now(tz=UTC).timestamp()))
                if selected.stage is not None and selected.stage.name == name:
                    return
            await asyncio.sleep(0.001)

    await asyncio.wait_for(changed(), timeout=2)


async def test_reported_mqtt_plan_change_refetches_only_its_garden_without_inventory(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.plans[66078] = _seedling_garden_recipe(66078, active=False)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    entry, platform = await _setup_native_garden_sensors(hass, coordinator)
    try:
        assert _garden_sensor_state(hass, entry, 66078, "stage").state == "Inactive"
        api.plans[66078] = _seedling_garden_recipe(66078, active=True)
        mqtt = _MqttStub.instances[0]
        topic = TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1")
        reported = {"state": {"reported": {"plan": {
            "stage1": {"startT": 1700000000, "contId": "seedling+active"},
        }}}}
        inventory_calls = api.calls.count("get_gardens")
        baseline = api.calls.count("get_garden_plans:66078")
        await mqtt.emit(topic, json.dumps(reported).encode())
        await _wait_for_garden_stage(coordinator, 66078, "Seedling")
        await hass.async_block_till_done()
        assert _garden_sensor_state(hass, entry, 66078, "stage").state == "Seedling"
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "Autoflower"
        assert api.calls.count("get_garden_plans:66078") == baseline + 1
        assert api.calls.count("get_garden_plans:66079") == 1
        assert api.calls.count("get_gardens") == inventory_calls

        # The exact same push, desired-only acknowledgment and irrelevant sensor
        # updates must not schedule redundant cloud recipe reads.
        await mqtt.emit(topic, json.dumps(reported).encode())
        await mqtt.emit(topic, b'{"state":{"desired":{"plan":{"stage1":{"startT":2}}}}}')
        await mqtt.emit(topic, b'{"state":{"reported":{"light":{"manu":{"lv":15}}}}}')
        await mqtt.emit(TOPIC_CHANNEL_APP.format(topic_prefix="topic/1"), b'{"inTemp":2200}')
        await hass.async_block_till_done()
        assert api.calls.count("get_garden_plans:66078") == baseline + 1
    finally:
        await entry._async_process_on_unload(hass)
        await platform.async_reset()
        await coordinator.async_shutdown()


async def test_mqtt_plan_change_during_read_replays_latest_and_recovers_from_failure(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    mqtt = _MqttStub.instances[0]
    entered, resume = asyncio.Event(), asyncio.Event()
    reads = 0

    async def read(_tokens: AuthTokens, scene_id: int) -> GardenPlans:
        nonlocal reads
        reads += 1
        if reads == 1:
            entered.set()
            await resume.wait()
            raise VivosunConnectionError("offline")
        return _seedling_garden_recipe(scene_id, active=True)

    api.get_garden_plans = read  # type: ignore[method-assign]
    topic = TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1")
    try:
        first = {"state": {"reported": {"plan": {"stage1": {"startT": 1, "contId": "a+one"}}}}}
        second = {"state": {"reported": {"plan": {"stage1": {"startT": 2, "contId": "b+two"}}}}}
        third = {"state": {"reported": {"plan": {"stage1": {"startT": 3, "contId": "c+three"}}}}}
        await mqtt.emit(topic, json.dumps(first).encode())
        await asyncio.wait_for(entered.wait(), timeout=2)
        await mqtt.emit(topic, json.dumps(second).encode())
        await mqtt.emit(topic, json.dumps(third).encode())
        resume.set()
        await _wait_for_garden_stage(coordinator, 66078, "Seedling")
        # Several distinct reports during one blocked read still require one replay.
        assert reads == 2
        assert coordinator.garden_plan_read(66079).status == "current"
    finally:
        resume.set()
        await coordinator.async_shutdown()


async def test_no_mqtt_stage_changes_are_refreshed_without_account_inventory(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        api.plans[66080] = _seedling_garden_recipe(66080, active=True)
        coordinator._garden_read_last_attempt[66080] = datetime.now(tz=UTC) - timedelta(minutes=2)
        before = api.calls.count("get_gardens")
        await coordinator._async_garden_tick(datetime.now(tz=UTC))
        await _wait_for_garden_stage(coordinator, 66080, "Seedling")
        assert api.calls.count("get_garden_plans:66080") == 2  # Initial read plus periodic refresh.
        assert api.calls.count("get_gardens") == before
    finally:
        await coordinator.async_shutdown()


async def _setup_native_garden_sensors(
    hass: HomeAssistant, coordinator: VivosunCoordinator,
) -> tuple[MockConfigEntry, EntityPlatform]:
    """Exercise real garden entities through the Home Assistant sensor platform."""
    entry = MockConfigEntry(domain=DOMAIN, title="Synthetic gardens", data={})
    entry.add_to_hass(hass)
    coordinator.set_garden_topology(GardenTopology(hass, entry.entry_id))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id, coordinator=coordinator,
    )
    platform = EntityPlatform(
        hass=hass, logger=logging.getLogger(__name__), domain="sensor", platform_name=DOMAIN,
        platform=None, scan_interval=timedelta(minutes=5), entity_namespace=None,
    )
    platform.config_entry = entry

    def add_entities(entities: list[SensorEntity]) -> None:
        hass.async_create_task(platform.async_add_entities(entities))

    await async_setup_sensors(hass, entry, add_entities)
    await hass.async_block_till_done()
    return entry, platform


def _garden_sensor_state(hass: HomeAssistant, entry: MockConfigEntry, scene_id: int, role: str) -> State:
    unique_id = f"vivosun_growhub_{entry.entry_id}_garden_{scene_id}_{role}"
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state


async def test_garden_plan_reads_fail_independently_and_recover_without_mqtt(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        assert {g: coordinator.garden_plan_read(g).status for g in (66078, 66079, 66080)} == {
            66078: "current", 66079: "current", 66080: "current",
        }
        api.plan_failures.add(66078)
        await coordinator.async_refresh_inventory(force=True)
        first = coordinator.garden_plan_read(66078)
        assert first.status == "stale" and first.plans == GardenPlans(66078, ())
        assert coordinator.garden_plan_read(66079).status == "current"
        assert coordinator.garden_plan_read(66080).status == "current"
        coordinator._mqtt_client = None
        assert coordinator.garden_plan_read(66079).status == "current"
        api.plan_failures.clear()
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator.garden_plan_read(66078).status == "current"
    finally:
        await coordinator.async_shutdown()


async def test_garden_plan_refresh_keeps_snapshot_until_result(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        before = coordinator.garden_plan_read(66078).plans
        entered, release = asyncio.Event(), asyncio.Event()
        original = api.get_garden_plans

        async def paused(tokens: AuthTokens, scene_id: int) -> GardenPlans:
            if scene_id == 66078:
                entered.set()
                await release.wait()
            return await original(tokens, scene_id)

        api.get_garden_plans = paused  # type: ignore[method-assign]
        refresh = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            pending = coordinator.garden_plan_read(66078)
            assert pending.status == "refreshing" and pending.plans == before
            # Other gardens finish independently, so either state is valid here.
            assert coordinator.garden_plan_read(66079).status in ("refreshing", "current")
            api.plan_failures.add(66078)
        finally:
            release.set()
            await refresh
        failed = coordinator.garden_plan_read(66078)
        assert failed.status == "stale" and failed.plans == before
        assert coordinator.garden_plan_read(66079).status == "current"
        api.plan_failures.clear()
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator.garden_plan_read(66078).status == "current"
    finally:
        await coordinator.async_shutdown()


async def test_native_garden_entities_preserve_valid_reads_without_reviving_failed_retries(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.plans[66078] = _running_garden_recipe(66078)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entry: MockConfigEntry | None = None
    platform: EntityPlatform | None = None
    refresh: asyncio.Task[None] | None = None
    entered, release = asyncio.Event(), asyncio.Event()
    try:
        await _start_gardens(coordinator)
        entry, platform = await _setup_native_garden_sensors(hass, coordinator)
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "Photoperiod"
        assert _garden_sensor_state(hass, entry, 66078, "stage").state == "Vegetative"
        assert _garden_sensor_state(hass, entry, 66078, "plan_light").attributes["read_status"] == "current"
        assert _garden_sensor_state(hass, entry, 66078, "stage").attributes["configured_only"] is True
        original = api.get_garden_plans

        async def paused(tokens: AuthTokens, scene_id: int) -> GardenPlans:
            if scene_id == 66078:
                entered.set()
                await release.wait()
            return await original(tokens, scene_id)

        api.get_garden_plans = paused  # type: ignore[method-assign]
        refresh = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await hass.async_block_till_done()
        for role in ("recipe", "stage", "plan_light"):
            state = _garden_sensor_state(hass, entry, 66078, role)
            assert state.state != "unavailable" and state.attributes["read_status"] == "refreshing"
        assert _garden_sensor_state(hass, entry, 66079, "recipe").state == "No recipe"

        api.plan_failures.add(66078)
        release.set()
        await refresh
        await hass.async_block_till_done()
        for role in ("recipe", "stage", "plan_light"):
            state = _garden_sensor_state(hass, entry, 66078, role)
            assert state.state == "unavailable"
        # HA omits entity-provided attributes when an entity is unavailable.
        assert coordinator.garden_plan_read(66078).status == "stale"
        assert _garden_sensor_state(hass, entry, 66079, "recipe").attributes["read_status"] == "current"

        entered.clear()
        release.clear()
        refresh = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await hass.async_block_till_done()
        for role in ("recipe", "stage", "plan_light"):
            state = _garden_sensor_state(hass, entry, 66078, role)
            assert state.state == "unavailable"
        assert coordinator.garden_plan_read(66078).status == "stale"
        release.set()
        await refresh
        api.plan_failures.clear()
        api.get_garden_plans = original  # type: ignore[method-assign]
        await coordinator.async_refresh_inventory(force=True)
        await hass.async_block_till_done()
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "Photoperiod"
        assert _garden_sensor_state(hass, entry, 66078, "stage").state == "Vegetative"
        assert _garden_sensor_state(hass, entry, 66078, "plan_light").attributes["read_status"] == "current"
    finally:
        release.set()
        if refresh is not None and not refresh.done():
            await refresh
        if entry is not None:
            await entry._async_process_on_unload(hass)
        if platform is not None:
            await platform.async_reset()
        await coordinator.async_shutdown()


async def test_native_garden_first_failure_removal_and_inventory_failure(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.plans[66078] = _running_garden_recipe(66078)
    api.plan_failures.add(66078)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entry: MockConfigEntry | None = None
    platform: EntityPlatform | None = None
    try:
        await _start_gardens(coordinator)
        entry, platform = await _setup_native_garden_sensors(hass, coordinator)
        first = _garden_sensor_state(hass, entry, 66078, "recipe")
        assert first.state == "unavailable"
        assert coordinator.garden_plan_read(66078).status == "stale"
        assert _garden_sensor_state(hass, entry, 66079, "recipe").state == "No recipe"

        api.plan_failures.clear()
        await coordinator.async_refresh_inventory(force=True)
        await hass.async_block_till_done()
        assert _garden_sensor_state(hass, entry, 66078, "stage").state == "Vegetative"

        inventory = api.gardens
        removed_id = er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"vivosun_growhub_{entry.entry_id}_garden_66080_recipe",
        )
        assert removed_id is not None
        api.failure = VivosunResponseError("synthetic invalid garden listing")
        await coordinator.async_refresh_inventory(force=True)
        await hass.async_block_till_done()
        assert er.async_get(hass).async_get(removed_id) is not None
        assert dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, GardenTopology(hass, entry.entry_id).identifier(66080)), entry.entry_id,
        ) is not None
        api.failure = None
        api.gardens = GardenInventory(tuple(g for g in inventory.gardens if g.scene_id != 66080))
        await coordinator.async_refresh_inventory(force=True)
        await hass.async_block_till_done()
        for role in ("recipe", "stage"):
            assert er.async_get(hass).async_get_entity_id(
                "sensor", DOMAIN, f"vivosun_growhub_{entry.entry_id}_garden_66080_{role}",
            ) is None
        assert coordinator.garden_plan_read(66080).status == "unknown"
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "Photoperiod"
        assert hass.states.get(removed_id) is None

        api.failure = VivosunResponseError("synthetic invalid garden listing")
        await coordinator.async_refresh_inventory(force=True)
        await hass.async_block_till_done()
        assert coordinator.garden_inventory == api.gardens
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "unavailable"
        api.failure = None
        api.gardens = inventory
        await coordinator.async_refresh_inventory(force=True)
        await hass.async_block_till_done()
        assert _garden_sensor_state(hass, entry, 66080, "recipe").state == "No recipe"
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "Photoperiod"
        await coordinator.async_refresh_inventory(force=True)
        await hass.async_block_till_done()
        for role in ("recipe", "stage"):
            unique_id = f"vivosun_growhub_{entry.entry_id}_garden_66080_{role}"
            assert len([row for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
                        if row.unique_id == unique_id]) == 1
    finally:
        if entry is not None:
            await entry._async_process_on_unload(hass)
        if platform is not None:
            await platform.async_reset()
        await coordinator.async_shutdown()


async def test_cancelled_garden_read_does_not_leave_native_entities_refreshing(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.plans[66078] = _running_garden_recipe(66078)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entry: MockConfigEntry | None = None
    platform: EntityPlatform | None = None
    refresh: asyncio.Task[None] | None = None
    entered, resume = asyncio.Event(), asyncio.Event()
    try:
        await _start_gardens(coordinator)
        entry, platform = await _setup_native_garden_sensors(hass, coordinator)
        original = api.get_garden_plans

        async def paused(tokens: AuthTokens, scene_id: int) -> GardenPlans:
            if scene_id == 66078:
                entered.set()
                await resume.wait()
            return await original(tokens, scene_id)

        api.get_garden_plans = paused  # type: ignore[method-assign]
        refresh = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await hass.async_block_till_done()
        assert _garden_sensor_state(hass, entry, 66078, "recipe").attributes["read_status"] == "refreshing"
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh
        await hass.async_block_till_done()
        assert coordinator.garden_plan_read(66078).status == "stale"
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "unavailable"
        api.get_garden_plans = original  # type: ignore[method-assign]
        await coordinator.async_refresh_inventory(force=True)
        await hass.async_block_till_done()
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "Photoperiod"
    finally:
        resume.set()
        if refresh is not None and not refresh.done():
            await refresh
        if entry is not None:
            await entry._async_process_on_unload(hass)
        if platform is not None:
            await platform.async_reset()
        await coordinator.async_shutdown()


@pytest.mark.parametrize(("error", "category"), [
    (VivosunAuthError("SENSITIVE auth reply"), "authentication"),
    (VivosunConnectionError("SENSITIVE network path"), "transport"),
    (TimeoutError("SENSITIVE timeout"), "transport"),
    (VivosunResponseError("SENSITIVE response data"), "response_or_schema"),
    (RuntimeError("SENSITIVE unexpected failure"), "unexpected"),
])
async def test_garden_read_failure_logs_bounded_category_only(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, caplog: pytest.LogCaptureFixture,
    error: Exception, category: str,
) -> None:
    api = _GardenApiStub()
    api.plan_errors[66078] = error
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        with caplog.at_level(logging.WARNING):
            await _start_gardens(coordinator)
        messages = [record.getMessage() for record in caplog.records
                    if record.message.startswith("Garden recipe read unavailable")]
        assert messages == [
            f"Garden recipe read unavailable ({category}); keeping last valid result",
        ]
        assert "SENSITIVE" not in caplog.text
        assert coordinator.garden_plan_read(66078).status == "stale"
        assert coordinator.garden_plan_read(66079).status == "current"
    finally:
        await coordinator.async_shutdown()


async def test_late_plan_response_cannot_replace_newer_garden_read(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        waiting, proceed = asyncio.Event(), asyncio.Event()
        original = api.get_garden_plans

        async def slow(tokens: AuthTokens, scene_id: int) -> GardenPlans:
            if scene_id == 66078:
                waiting.set()
                await proceed.wait()
                return GardenPlans(scene_id, ())
            return await original(tokens, scene_id)

        api.get_garden_plans = slow  # type: ignore[method-assign]
        stale = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await waiting.wait()
        api.get_garden_plans = original  # type: ignore[method-assign]
        api.plan_failures.add(66078)
        requested = asyncio.Event()
        queue = coordinator._queue_garden_read

        def observe(scene_id: int, *, periodic: bool = False) -> asyncio.Task[None] | None:
            task = queue(scene_id, periodic=periodic)
            if scene_id == 66078:
                requested.set()
            return task

        monkeypatch.setattr(coordinator, "_queue_garden_read", observe)
        newer = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await asyncio.wait_for(requested.wait(), timeout=2)
        proceed.set()
        await asyncio.gather(stale, newer)
        assert coordinator.garden_plan_read(66078).status == "stale"
    finally:
        await coordinator.async_shutdown()


async def test_runtime_garden_discovery_preserves_mqtt_and_known_entities(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="test@example.com", password="secret")
    await _start_gardens(coordinator)
    mqtt = _MqttStub.instances[0]
    assert coordinator.garden_inventory == _garden_inventory()

    discovered: list[tuple[str, ...]] = []
    unsubscribe = coordinator.async_add_discovery_listener(
        lambda devices: discovered.append(tuple(device.device_id for device in devices))
    )
    assert discovered == [("device-1", "device-2")]
    original_gets = [topic for topic, *_ in mqtt.published if topic.endswith("/shadow/get")]
    await coordinator.async_refresh_inventory()
    assert api.calls.count("get_gardens") == 1
    await coordinator.async_refresh_inventory(force=True)
    assert discovered[-1] == ("device-1", "device-2")
    assert [topic for topic, *_ in mqtt.published if topic.endswith("/shadow/get")] == original_gets

    api.devices.append(DeviceInfo("device-3", '3', MqttRoute("thing-3", "topic/3"), "Device C", True, 66079,
                                  device_type="controller"))
    api.devices[0] = replace(api.devices[0], scene_id=66078)
    api.gardens = _garden_inventory(moved=True, added=True)
    await coordinator.async_refresh_inventory(force=True)
    assert tuple(device.device_id for device in coordinator.devices) == ("device-1", "device-2", "device-3")
    assert discovered[-1] == ("device-1", "device-2", "device-3")
    assert len(_MqttStub.instances) == 1 and mqtt.connected
    assert (TOPIC_SHADOW_GET_ACCEPTED.format(thing="thing-3"), 1) in mqtt.subscribed_topics
    assert [topic for topic, *_ in mqtt.published if topic == TOPIC_SHADOW_GET.format(thing="thing-3")]

    api.failure = VivosunResponseError("bad listing")
    await coordinator.async_refresh_inventory(force=True)
    assert coordinator.garden_inventory == _garden_inventory(moved=True, added=True)
    api.failure = None
    api.devices[0] = replace(api.devices[0], scene_id=66079)
    await coordinator.async_refresh_inventory(force=True)
    assert coordinator.garden_inventory == _garden_inventory(moved=True, added=True)
    unsubscribe()
    await coordinator.async_shutdown()
    assert not coordinator._device_listeners


async def test_stale_garden_read_cannot_override_newer_complete_refresh(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="test@example.com", password="secret")
    await _start_gardens(coordinator)
    blocked = asyncio.Event()
    proceed = asyncio.Event()
    original_get_gardens = api.get_gardens

    async def delayed(_tokens: AuthTokens) -> GardenInventory:
        blocked.set()
        await proceed.wait()
        return _garden_inventory()

    api.get_gardens = delayed  # type: ignore[method-assign]
    stale = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
    await blocked.wait()
    api.get_gardens = original_get_gardens  # type: ignore[method-assign]
    api.devices = [replace(api.devices[0], scene_id=66079)]
    api.gardens = GardenInventory((Garden(66079, 600, "Renamed", "Europe/Berlin",
                                            (GardenMember("device-2", "thing-2"),)),))
    await coordinator.async_refresh_inventory(force=True)
    proceed.set()
    await stale
    assert coordinator.garden_inventory == api.gardens
    await coordinator.async_shutdown()


async def test_invalid_and_superseded_inventory_cannot_remove_registry_rows(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entry: MockConfigEntry | None = None
    platform: EntityPlatform | None = None
    resume = asyncio.Event()
    stale: asyncio.Task[None] | None = None
    try:
        await _start_gardens(coordinator)
        entry, platform = await _setup_native_garden_sensors(hass, coordinator)
        registry = er.async_get(hass)
        uid = f"vivosun_growhub_{entry.entry_id}_garden_66080_recipe"
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, uid)
        topology = GardenTopology(hass, entry.entry_id)
        devices = dr.async_get(hass)
        parent = devices.async_get_device_by_identifier((DOMAIN, topology.identifier(66080)), entry.entry_id)
        assert entity_id is not None and parent is not None

        original = api.gardens
        api.gardens = GardenInventory(())
        await coordinator.async_refresh_inventory(force=True)
        assert registry.async_get(entity_id) is not None
        assert devices.async_get(parent.id) is not None
        api.gardens = original

        entered = asyncio.Event()
        get_gardens = api.get_gardens

        async def delayed(_tokens: AuthTokens) -> GardenInventory:
            entered.set()
            await resume.wait()
            return GardenInventory(tuple(g for g in original.gardens if g.scene_id != 66080))

        api.get_gardens = delayed  # type: ignore[method-assign]
        stale = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        api.get_gardens = get_gardens  # type: ignore[method-assign]
        await coordinator.async_refresh_inventory(force=True)
        resume.set()
        await asyncio.wait_for(stale, timeout=2)
        await hass.async_block_till_done()
        assert coordinator.garden_inventory == original
        assert registry.async_get(entity_id) is not None
        assert devices.async_get(parent.id) is not None
    finally:
        resume.set()
        if stale is not None and not stale.done():
            await stale
        if entry is not None:
            await entry._async_process_on_unload(hass)
        if platform is not None:
            await platform.async_reset()
        await coordinator.async_shutdown()


@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_forced_refreshes_share_inventory_and_survive_cancelled_waiter(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, cancel_waiter: bool,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entered, release = asyncio.Event(), asyncio.Event()
    requests: list[asyncio.Task[None]] = []
    try:
        await _start_gardens(coordinator)
        original = api.get_gardens

        async def paused(tokens: AuthTokens) -> GardenInventory:
            result = await original(tokens)
            entered.set()
            await release.wait()
            return result

        monkeypatch.setattr(api, "get_gardens", paused)
        before = api.calls.count("get_gardens")
        requests = [asyncio.create_task(coordinator.async_request_refresh()) for _ in range(3)]
        await asyncio.wait_for(entered.wait(), timeout=2)
        if cancel_waiter:
            requests[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await requests[0]
        release.set()
        await asyncio.gather(*requests[int(cancel_waiter):])
        assert api.calls.count("get_gardens") == before + 1
    finally:
        release.set()
        await asyncio.gather(*requests, return_exceptions=True)
        await coordinator.async_shutdown()


async def test_physical_startup_does_not_wait_for_optional_recipe_reads(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.point_log = {"inTemp": 1948}
    api.plans[66078] = _running_garden_recipe(66078)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entered, release = asyncio.Event(), asyncio.Event()
    original = api.get_garden_plans

    async def paused(tokens: AuthTokens, scene_id: int) -> GardenPlans:
        entered.set()
        await release.wait()
        return await original(tokens, scene_id)

    monkeypatch.setattr(api, "get_garden_plans", paused)
    startup = asyncio.create_task(coordinator.async_start())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        await asyncio.wait_for(asyncio.shield(startup), timeout=1)
        assert not release.is_set() and coordinator.is_mqtt_connected
        assert coordinator.get_device("device-1") is not None
        assert coordinator._sensor_states["device-1"]["inTemp"] == 1948
        assert coordinator.garden_plan_read(66078).status == "unknown"
        release.set()
        await asyncio.gather(*coordinator._garden_read_tasks.values())
        read = coordinator.garden_plan_read(66078)
        assert read.status == "current" and read.plans is not None
        assert read.plans.plans[0].name == "Photoperiod"
    finally:
        release.set()
        await startup
        await coordinator.async_shutdown()


async def _start_gardens(coordinator: VivosunCoordinator) -> None:
    """Wait for optional startup reads only when testing completed recipe snapshots."""
    await coordinator.async_start()
    await asyncio.gather(*coordinator._garden_read_tasks.values())


async def test_shutdown_cancels_shared_forced_inventory_read(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entered = asyncio.Event()
    request: asyncio.Task[None] | None = None
    try:
        await _start_gardens(coordinator)

        async def blocked(tokens: AuthTokens) -> GardenInventory:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("Cancelled inventory must not resume")

        monkeypatch.setattr(api, "get_gardens", blocked)
        request = asyncio.create_task(coordinator.async_request_refresh())
        await asyncio.wait_for(entered.wait(), timeout=2)
        await coordinator.async_shutdown()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert coordinator._forced_inventory_task is None
        assert coordinator.garden_inventory is None
        await coordinator.async_request_refresh()
    finally:
        if request is not None:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        await coordinator.async_shutdown()


def _garden_coordinator(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, api: _GardenApiStub,
) -> tuple[VivosunCoordinator, _AwsAuthStub]:
    """Set up isolated coordinator and encrypted-read/MQTT test doubles."""
    aws = _AwsAuthStub()
    aws.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws)
    return VivosunCoordinator(hass, object(), email="synthetic@example.invalid", password="synthetic"), aws


async def test_firmware_survives_missing_garden_inventory(hass: HomeAssistant, monkeypatch: MonkeyPatch) -> None:
    api = _GardenApiStub()
    api.failure = VivosunConnectionError("offline")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entry = MockConfigEntry(domain=DOMAIN, title="Gardens", data={})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    retained = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "device-1")}, sw_version="1.0.0",
    )
    await _start_gardens(coordinator)
    try:
        assert coordinator.garden_inventory is None
        mqtt = _MqttStub.instances[0]
        await mqtt.emit("$aws/things/thing-1/shadow/get/accepted",
                        b'{"version":1,"state":{"reported":{"netVer":"1.1.0"}}}')
        coordinator.set_garden_topology(GardenTopology(hass, entry.entry_id))
        assert registry.async_get(retained.id).sw_version == "1.1.0"
        await mqtt.emit("$aws/things/thing-2/shadow/get/accepted",
                        b'{"version":1,"state":{"reported":{"netVer":"1.4.9"}}}')
        initial = registry.async_get_device_by_identifier((DOMAIN, "device-2"), entry.entry_id)
        assert initial is not None and initial.sw_version == "1.4.9"
        api.failure = None
        await coordinator.async_refresh_inventory(force=True)
        added = registry.async_get_device_by_identifier((DOMAIN, "device-2"), entry.entry_id)
        assert added is not None and added.id == initial.id and added.sw_version == "1.4.9"
        assert added.via_device_id is not None
    finally:
        await coordinator.async_shutdown()


async def test_device_firmware_before_registration_and_after_upgrade(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.devices[0] = replace(api.devices[0], model="VSHUMH05")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entry = MockConfigEntry(domain=DOMAIN, title="Gardens", data={})
    entry.add_to_hass(hass)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        topic = "$aws/things/thing-2/shadow"
        await mqtt.emit(f"{topic}/get/accepted", b'{"version":1,"state":{"reported":{"netVer":"1.1.0"}}}')
        topology = GardenTopology(hass, entry.entry_id)
        coordinator.set_garden_topology(topology)
        registry = dr.async_get(hass)

        def device(key: str) -> dr.DeviceEntry:
            row = registry.async_get_device_by_identifier((DOMAIN, key), entry.entry_id)
            assert row is not None
            return row

        assert device("device-2").sw_version == "1.1.0"
        await mqtt.emit(f"{topic}/update/accepted", b'{"version":2,"state":{"reported":{"connected":false}}}')
        await mqtt.emit(f"{topic}/update/documents", b'{"current":{"version":4,"state":{"reported":'
                        b'{"connected":true,"netVer":"1.1.1"}}}}')
        updated = device("device-2")
        assert updated.sw_version == "1.1.1"
        for version, kind, value in [(3, "reported", "1.1.0"), (5, "desired", "1.2.0"), (6, "reported", "bad"),
                                     (7, "reported", None), (8, "reported", "1.1.1")]:
            await mqtt.emit(f"{topic}/update/accepted", json.dumps({
                "version": version, "state": {kind: {"netVer": value}},
            }).encode())
            assert device("device-2") is updated
        assert device("device-1").sw_version is None
        assert device(topology.identifier(66079)).sw_version is None
    finally:
        await coordinator.async_shutdown()


async def test_shutdown_abandons_pending_discovery_and_restart_uses_new_lifecycle(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    entry = MockConfigEntry(domain=DOMAIN, title="Gardens", data={})
    entry.add_to_hass(hass)
    await _start_gardens(coordinator)
    coordinator.set_garden_topology(GardenTopology(hass, entry.entry_id))
    prior = coordinator.garden_inventory
    received: list[tuple[str, ...]] = []
    coordinator.async_add_discovery_listener(lambda devices: received.append(tuple(d.device_id for d in devices)))
    mqtt = _MqttStub.instances[0]
    api.devices.append(DeviceInfo("device-3", '3', MqttRoute("thing-3", "topic/3"), "Third", True, 66079, "controller"))
    api.gardens = _garden_inventory(added=True)
    subscribed = asyncio.Event()
    resume = asyncio.Event()
    original = mqtt.subscribe

    async def delayed(topics: list[tuple[str, int]]) -> None:
        if any("thing-3" in topic for topic, _ in topics):
            subscribed.set()
            await resume.wait()
        await original(topics)

    mqtt.subscribe = delayed
    refresh = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
    try:
        await asyncio.wait_for(subscribed.wait(), timeout=2)
        await coordinator.async_shutdown()
    finally:
        resume.set()
        await asyncio.wait_for(refresh, timeout=2)

    registry = dr.async_get(hass)
    assert coordinator.devices == [] and coordinator.garden_inventory is None
    assert not coordinator._subscribed_routes
    assert received == [("device-1", "device-2")]
    assert registry.async_get_device_by_identifier((DOMAIN, "device-3"), entry.entry_id) is None
    assert prior is not None

    aws.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    await _start_gardens(coordinator)
    coordinator.set_garden_topology(GardenTopology(hass, entry.entry_id))
    assert coordinator.garden_inventory == api.gardens
    assert registry.async_get_device_by_identifier((DOMAIN, "device-3"), entry.entry_id) is not None
    assert len(_MqttStub.instances) == 2
    await coordinator.async_shutdown()


async def test_superseded_subscription_cannot_commit_and_recovery_adds_once(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    original_inventory = coordinator.garden_inventory
    original_capture_topics = coordinator._support_capture_topic_names()
    new_device = DeviceInfo("device-3", '3', MqttRoute("thing-3", "topic/3"), "Third", True, 66079, "controller")
    api.devices.append(new_device)
    api.gardens = _garden_inventory(added=True)
    mqtt = _MqttStub.instances[0]
    subscribed = asyncio.Event()
    resume = asyncio.Event()
    original = mqtt.subscribe

    async def delayed(topics: list[tuple[str, int]]) -> None:
        await original(topics)
        if any("thing-3" in topic for topic, _ in topics):
            subscribed.set()
            await resume.wait()

    mqtt.subscribe = delayed
    received: list[tuple[str, ...]] = []
    coordinator.async_add_discovery_listener(lambda ds: received.append(tuple(d.device_id for d in ds)))
    stale = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
    try:
        await asyncio.wait_for(subscribed.wait(), timeout=2)
        api.failure = VivosunResponseError("newer read rejected")
        await coordinator.async_refresh_inventory(force=True)
    finally:
        resume.set()
        await asyncio.wait_for(stale, timeout=2)
    assert coordinator.garden_inventory == original_inventory
    assert coordinator._support_capture_topic_names() == original_capture_topics
    assert received == [("device-1", "device-2")]
    assert coordinator.get_device(new_device.device_id) is None
    assert new_device.mqtt_route not in coordinator._subscribed_routes
    assert ("topic/3/channel/app", 1) in mqtt.subscribed_topics

    api.failure = None
    try:
        first, second, empty = api.gardens.gardens
        original_gardens = api.gardens
        api.devices[-1] = replace(new_device, device_id="device-4")
        api.gardens = GardenInventory((
            first, replace(second, members=(second.members[0], GardenMember("device-4", "thing-3"))), empty,
        ))
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator.get_device("device-4") is None
        assert coordinator.garden_inventory == original_inventory
        assert coordinator._mqtt_client is mqtt and mqtt.is_connected

        api.devices[-1] = new_device
        api.gardens = original_gardens
        await coordinator.async_refresh_inventory(force=True)
        assert received == [("device-1", "device-2"), ("device-1", "device-2", "device-3")]
        assert coordinator.garden_inventory == api.gardens
        assert "topic/3/channel/app" in coordinator._support_capture_topic_names()
        await coordinator.async_refresh_inventory(force=True)
        assert received[-1] == ("device-1", "device-2", "device-3")
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("blocked_thing", ["thing-2", "thing-3"])
async def test_reconnect_skips_superseded_routes_and_retains_sent_ownership(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, blocked_thing: str,
) -> None:
    api = _GardenApiStub()
    third = DeviceInfo("device-3", "3", MqttRoute("thing-3", "topic/3"), "Third", True, 66079, "controller")
    api.devices.append(third)
    api.gardens = _garden_inventory(added=True)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entered, resume = asyncio.Event(), asyncio.Event()
    reconnect: asyncio.Task[None] | None = None
    try:
        await _start_gardens(coordinator)
        original = _MqttStub.instances[-1]
        subscribe = _MqttStub.subscribe

        async def delayed(mqtt: _MqttStub, topics: list[tuple[str, int]]) -> None:
            await subscribe(mqtt, topics)
            if mqtt is not original and not entered.is_set() and any(
                f"/{blocked_thing}/shadow/get/accepted" in topic for topic, _ in topics
            ):
                entered.set()
                await resume.wait()

        monkeypatch.setattr(_MqttStub, "subscribe", delayed)
        reconnect = asyncio.create_task(coordinator._connect_mqtt())
        await asyncio.wait_for(entered.wait(), timeout=2)
        mqtt = _MqttStub.instances[-1]
        replacement = MqttRoute("thing-3-new", "topic/3-new")
        api.devices[-1] = replace(third, mqtt_route=replacement)
        first, second, empty = api.gardens.gardens
        api.gardens = GardenInventory((
            first, replace(second, members=(second.members[0], GardenMember("device-3", replacement.thing))), empty,
        ))
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator.get_device("device-3").mqtt_route == replacement
        resume.set()
        await asyncio.wait_for(reconnect, timeout=2)

        assert coordinator._mqtt_client is mqtt
        assert replacement in coordinator._subscribed_routes
        assert third.mqtt_route not in coordinator._subscribed_routes
        assert coordinator._route_topic_to_device("topic/3/channel/app") is None
        assert coordinator._route_topic_to_device("topic/3-new/channel/app") == "device-3"
        assert ("$aws/things/thing-3/shadow/update/rejected", 1) not in mqtt.subscribed_topics
        if blocked_thing == "thing-2":
            assert third.mqtt_route not in coordinator._route_owners
            assert ("topic/3/channel/app", 1) not in mqtt.subscribed_topics
        else:
            assert coordinator._route_owners[third.mqtt_route] == "device-3"
            assert ("topic/3/channel/app", 1) in mqtt.subscribed_topics
            api.devices.append(replace(third, device_id="device-4"))
            api.gardens = GardenInventory((
                first, replace(second, members=(*api.gardens.gardens[1].members,
                                                GardenMember("device-4", "thing-3"))), empty,
            ))
            await coordinator.async_refresh_inventory(force=True)
            assert coordinator.get_device("device-4") is None
            assert coordinator._route_owners[third.mqtt_route] == "device-3"
    finally:
        resume.set()
        if reconnect is not None:
            await asyncio.gather(reconnect, return_exceptions=True)
        await coordinator.async_shutdown()


@pytest.mark.parametrize("collision", ["client_id", "topic_prefix"])
async def test_retained_routes_cannot_be_reassigned_to_different_device(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, collision: str,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    before = coordinator.garden_inventory
    mqtt = _MqttStub.instances[0]
    subscribed_before = tuple(mqtt.subscribed_topics)
    client_id = "thing-1" if collision == "client_id" else "thing-new"
    prefix = "topic/1" if collision == "topic_prefix" else "topic/new"
    api.devices = [
        api.devices[0],
        DeviceInfo(
            "device-new",
            model_from_client_id(client_id),
            MqttRoute(client_id, prefix),
            "New",
            True,
            66078,
            "controller",
        ),
    ]
    api.gardens = GardenInventory((
        Garden(66078, 600, "First", "UTC", (GardenMember("device-new", client_id),)),
        Garden(66079, 600, "Second", "UTC", (GardenMember("device-2", "thing-2"),)),
    ))
    await coordinator.async_refresh_inventory(force=True)
    assert coordinator.garden_inventory == before
    assert coordinator.get_device("device-new") is None
    assert coordinator._route_topic_to_device(TOPIC_SHADOW_GET_ACCEPTED.format(thing="thing-1")) == "device-1"
    assert coordinator._route_topic_to_device(TOPIC_CHANNEL_APP.format(topic_prefix="topic/1")) == "device-1"
    assert tuple(mqtt.subscribed_topics) == subscribed_before
    await coordinator.async_shutdown()


@pytest.mark.parametrize("gardens", [None, GardenInventory(())])
async def test_empty_account_needs_verified_garden_to_bootstrap(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, gardens: GardenInventory | None,
) -> None:
    api = _GardenApiStub()
    api.devices = []
    if gardens is None:
        api.failure = VivosunResponseError("garden endpoint unavailable")
    else:
        api.gardens = gardens
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    try:
        with pytest.raises(VivosunResponseError, match="No devices found"):
            await _start_gardens(coordinator)
        assert "get_aws_identity" not in api.calls
        assert aws.calls == []
    finally:
        await coordinator.async_shutdown()


async def test_verified_garden_only_account_registers_service_device(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.devices = []
    api.gardens = GardenInventory((Garden(100, 600, "Empty Garden", "UTC", ()),))
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    entry = MockConfigEntry(domain=DOMAIN, title="Account", data={})
    entry.add_to_hass(hass)
    try:
        await _start_gardens(coordinator)
        coordinator.set_garden_topology(GardenTopology(hass, entry.entry_id))
        garden = dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, f"garden:{entry.entry_id}:100"), entry.entry_id,
        )
        assert garden is not None and garden.entry_type == dr.DeviceEntryType.SERVICE
        assert (garden.name, garden.via_device_id) == ("Empty Garden", None)
        assert coordinator.devices == [] and not coordinator.is_mqtt_connected
        assert "get_aws_identity" not in api.calls and aws.calls == []
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("endpoint", ["get_gardens", "get_devices", "get_garden_plans"])
async def test_garden_only_expired_auth_recovers_without_mqtt(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, endpoint: str,
) -> None:
    api = _GardenApiStub()
    api.devices = []
    api.gardens = GardenInventory((Garden(100, 600, "Empty Garden", "UTC", ()),))
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        old = api.tokens
        api.tokens = replace(old, access_token="renewed")
        attempts: list[AuthTokens] = []
        original = getattr(api, endpoint)

        async def expired(tokens: AuthTokens, *args: int) -> object:
            attempts.append(tokens)
            if tokens is old:
                raise VivosunAuthError("expired")
            return await original(tokens, *args)

        monkeypatch.setattr(api, endpoint, expired, raising=False)
        if endpoint in ("get_gardens", "get_devices"):
            await coordinator.async_refresh_inventory(force=True)
        elif endpoint == "get_garden_plans":
            task = coordinator._queue_garden_read(100)
            assert task is not None
            await task
        assert attempts == [old, api.tokens]
        assert api.calls.count("login") == 2
        assert coordinator.devices == [] and not coordinator.is_mqtt_connected
        assert aws.calls == []
    finally:
        await coordinator.async_shutdown()


async def test_concurrent_garden_reads_share_authentication_recovery(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.devices = []
    api.gardens = GardenInventory(tuple(Garden(i, 600, "Garden", "UTC", ()) for i in (10, 20, 30)))
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        old = api.tokens
        api.tokens = replace(old, access_token="renewed")
        login = api.login

        async def slow_login(email: str, password: str) -> AuthTokens:
            await asyncio.sleep(0)
            return await login(email, password)

        async def expired(tokens: AuthTokens, scene_id: int) -> GardenPlans:
            if tokens is old:
                raise VivosunAuthError("expired")
            return GardenPlans(scene_id, ())

        monkeypatch.setattr(api, "login", slow_login)
        monkeypatch.setattr(api, "get_garden_plans", expired)
        await asyncio.gather(*(coordinator._queue_garden_read(i) for i in (10, 20, 30)))
        assert api.calls.count("login") == 2  # Bootstrap and one shared recovery.
        assert all(coordinator.garden_plan_read(i).status == "current" for i in (10, 20, 30))
    finally:
        await coordinator.async_shutdown()


async def test_inventory_topic_prefix_change_subscribes_new_route(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        mqtt = coordinator._mqtt_client
        assert isinstance(mqtt, _MqttStub)
        api.devices = [
            replace(device, mqtt_route=replace(device.mqtt_route, channel_prefix="replacement/topic"))
            if device.device_id == "device-1"
            else device
            for device in api.devices
        ]
        await coordinator.async_refresh_inventory(force=True)
        topic = TOPIC_CHANNEL_APP.format(topic_prefix="replacement/topic")
        assert (topic, 1) in mqtt.subscribed_topics
        assert coordinator._route_topic_to_device("topic/1/channel/app") is None
        assert coordinator._route_topic_to_device("replacement/topic/channel/app") == "device-1"
        assert coordinator._route_topic_to_device("topic/2/channel/app") == "device-2"
        count = mqtt.subscribed_topics.count((topic, 1))
        await coordinator.async_refresh_inventory(force=True)
        assert mqtt.subscribed_topics.count((topic, 1)) == count
    finally:
        await coordinator.async_shutdown()


async def test_support_capture_candidates_follow_committed_inventory(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        prior = coordinator._support_capture_topic_names()
        original = api.devices[1]
        replacement = MqttRoute("thing-new", "topic/new")
        api.devices[1] = replace(original, mqtt_route=replacement)
        first, second, empty = api.gardens.gardens
        api.gardens = GardenInventory((
            replace(first, members=(GardenMember("device-1", replacement.thing),)), second, empty,
        ))
        skipped = CaptureDevice("skipped-thing", "", "skipped/topic", "Unknown", "unknown", ("deviceId",))
        api.capture_devices_override = [*api.capture_devices, skipped, skipped]
        assert coordinator._support_capture_topic_names() == prior
        await coordinator.async_refresh_inventory(force=True)
        topics = coordinator._support_capture_topic_names()
        assert "$aws/things/thing-new/shadow/get/accepted" in topics
        assert "topic/new/channel/app" in topics
        assert "$aws/things/thing-1/shadow/get/accepted" not in topics
        assert "topic/1/channel/app" not in topics
        assert "$aws/things/skipped-thing/shadow/get/accepted" in topics
        assert "skipped/topic/channel/app" in topics
        assert coordinator.get_device("device-1").mqtt_route == replacement
        assert len(coordinator._capture_devices) == 3
        assert all(device.mqtt_route is None or device.mqtt_route.thing != "skipped-thing"
                   for device in coordinator.devices)

        api.capture_devices_override = [CaptureDevice("stale", "", "stale/topic", "Stale", "unknown")]
        api.failure = VivosunResponseError("inventory rejected")
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator._support_capture_topic_names() == topics
    finally:
        await coordinator.async_shutdown()


async def test_active_capture_keeps_one_inventory_snapshot(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entered, resume = asyncio.Event(), asyncio.Event()
    subscribe = _MqttStub.subscribe

    async def delayed(mqtt: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(mqtt, topics)
        if mqtt.client_id and mqtt.client_id.startswith("ha-vivosun-probe-") and not entered.is_set():
            entered.set()
            await resume.wait()

    monkeypatch.setattr(_MqttStub, "subscribe", delayed)
    try:
        await _start_gardens(coordinator)
        await coordinator.async_start_support_capture(max_events=100)
        await asyncio.wait_for(entered.wait(), timeout=2)
        probe = _MqttStub.instances[-1]
        first, second, empty = api.gardens.gardens
        api.devices[1] = replace(api.devices[1], mqtt_route=MqttRoute("replacement", "capture/new"))
        api.gardens = GardenInventory((
            replace(first, members=(GardenMember("device-1", "replacement"),)), second, empty,
        ))
        await coordinator.async_refresh_inventory(force=True)
        resume.set()
        await coordinator._support_capture_task
        assert {topic for topic, *_ in probe.published} == {
            "$aws/things/thing-1/shadow/get", "$aws/things/thing-2/shadow/get",
        }
        assert [result["status"] for result in coordinator.support_capture_snapshot()["shadow_read_results"]] == [
            "accepted", "accepted",
        ]

        await coordinator.async_stop_support_capture()
        await coordinator.async_start_support_capture(max_events=100)
        await coordinator._support_capture_task
        assert {topic for topic, *_ in _MqttStub.instances[-1].published} == {
            "$aws/things/replacement/shadow/get", "$aws/things/thing-2/shadow/get",
        }
    finally:
        resume.set()
        await coordinator.async_shutdown()


async def test_camera_only_refresh_discovers_inventory_then_route_and_route_loss(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    camera = DeviceInfo("camera", "", None, "GrowCam", True, 0, "camera")
    unrouted = DeviceInfo("inventory-only", "VSCTLE42A", None, "GrowHub", True, 10, "controller")
    api.devices = [camera]
    api.gardens = GardenInventory((Garden(10, 600, "First", "UTC", ()),))
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        discovered: list[list[str]] = []
        coordinator.async_add_discovery_listener(lambda ds: discovered.append([d.device_id for d in ds]))
        api.devices.append(unrouted)
        api.gardens = GardenInventory((Garden(10, 600, "First", "UTC", (GardenMember("inventory-only", None),)),))
        api.point_log = {"inTemp": 2345}
        await coordinator.async_refresh_inventory(force=True)
        await coordinator._refresh_point_log()
        assert discovered == [[], ["inventory-only"]]
        assert coordinator.camera_devices == [camera]
        assert coordinator.get_device("inventory-only") == unrouted
        assert coordinator._sensor_states["inventory-only"] == {"probe_temperature": 2345}
        assert await coordinator._attempt_reconnect()
        assert "get_aws_identity" not in api.calls
        assert not aws.calls and not _MqttStub.instances

        routed = replace(unrouted, mqtt_route=MqttRoute("real-thing", "real/channel"))
        api.devices = [camera, routed]
        api.gardens = GardenInventory((
            Garden(10, 600, "First", "UTC", (GardenMember("inventory-only", "real-thing"),)),
        ))
        await coordinator.async_refresh_inventory(force=True)
        await _wait_for_mqtt_connected(coordinator)
        mqtt = _MqttStub.instances[0]
        assert mqtt.thing == "real-thing"
        assert mqtt.topic_prefix == "real/channel"
        assert mqtt.client_id.startswith("ha-vivosun-inventory-on-")
        assert {topic for topic, *_ in mqtt.published} == {"$aws/things/real-thing/shadow/get"}
        aws_calls = list(aws.calls)
        api.devices = [camera, unrouted]
        api.gardens = GardenInventory((Garden(10, 600, "First", "UTC", (GardenMember("inventory-only", None),)),))
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator.get_device("inventory-only") == unrouted
        assert coordinator.camera_devices == [camera]
        assert not coordinator.is_mqtt_connected
        assert not mqtt.is_connected
        assert coordinator._route_topic_to_device("real/channel/channel/app") is None
        assert coordinator._route_topic_to_device("$aws/things/real-thing/shadow/get/accepted") is None
        assert await coordinator._attempt_reconnect()
        assert aws.calls == aws_calls
        assert len(_MqttStub.instances) == 1
    finally:
        await coordinator.async_shutdown()


async def test_thing_replacement_uses_new_shadow_and_preserves_second_route(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.devices[0] = replace(api.devices[0], device_type="controller",
                             mqtt_route=MqttRoute("thing-2", "topic/1/nested"))
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        mqtt = _MqttStub.instances[0]
        await mqtt.emit("topic/1/channel/app", b'{"inTemp":2100}')
        await mqtt.emit("topic/1/nested/channel/app", b'{"inTemp":2200}')
        assert coordinator._sensor_states["device-1"]["inTemp"] == 2100
        assert coordinator._sensor_states["device-2"]["inTemp"] == 2200
        api.devices[1] = replace(api.devices[1], mqtt_route=MqttRoute("new-thing", "new/topic"))
        api.gardens = GardenInventory((
            Garden(66078, 600, "First", "UTC", (GardenMember("device-1", "new-thing"),)),
            Garden(66079, 600, "Second", "UTC", (GardenMember("device-2", "thing-2"),)),
        ))
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator.get_device("device-1").mqtt_route == MqttRoute("new-thing", "new/topic")
        assert ("$aws/things/new-thing/shadow/get/accepted", 1) in mqtt.subscribed_topics
        assert ("new/topic/channel/app", 1) in mqtt.subscribed_topics
        assert mqtt.published[-1][0] == "$aws/things/new-thing/shadow/get"
        await mqtt.emit("topic/1/channel/app", b'{"inTemp":9999}')
        await mqtt.emit("$aws/things/thing-1/shadow/get/accepted", b'{"state":{"reported":{"connected":1}}}')
        assert coordinator._sensor_states["device-1"]["inTemp"] == 2100
        assert coordinator._shadow_connection_state("device-1") is False
        await mqtt.emit("new/topic/channel/app", b'{"inTemp":2300}')
        assert coordinator._sensor_states["device-1"]["inTemp"] == 2300
        assert coordinator._shadow_connection_state("device-1") is True
        await coordinator.async_publish_shadow_update({"state":{"desired":{"test":1}}}, device_id="device-1")
        assert mqtt.published[-1][0] == "$aws/things/new-thing/shadow/update"
        await coordinator.async_publish_shadow_update({}, device_id="device-2")
        assert mqtt.published[-1][0] == "$aws/things/thing-2/shadow/update"
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("route", [MqttRoute("thing-1", "other/topic"), MqttRoute("other-thing", "topic/1")])
async def test_bootstrap_rejects_conflicting_routes_before_aws(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, route: MqttRoute,
) -> None:
    api = _GardenApiStub()
    api.devices[0] = replace(api.devices[0], mqtt_route=route)
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    try:
        with pytest.raises(VivosunResponseError, match="Conflicting retained MQTT routes"):
            await coordinator.async_start()
        assert "get_aws_identity" not in api.calls
        assert not aws.calls and not _MqttStub.instances
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("initial_kind", ["camera", "garden"])
async def test_periodic_discovery_runs_without_coordinator_entities_and_cancels_on_unload(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, initial_kind: str,
) -> None:
    api = _GardenApiStub()
    api.devices = ([DeviceInfo("camera", '', None, "GrowCam", True, 0, "camera")]
                   if initial_kind == "camera" else [])
    api.gardens = GardenInventory((Garden(10, 600, "Empty", "UTC", ()),))
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    received: list[tuple[str, ...]] = []
    coordinator.async_add_discovery_listener(lambda devices: received.append(tuple(d.device_id for d in devices)))
    assert received == [()]
    old_calls = api.calls.count("get_gardens")
    now = datetime.now(tz=UTC)
    next_tick = now + timedelta(minutes=11)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return next_tick if tz is not None else next_tick.replace(tzinfo=None)

    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator.datetime", Clock)
    aws.queue_credentials(_credentials(next_tick + timedelta(hours=1)))
    api.devices.append(DeviceInfo("device-3", '3', MqttRoute("thing-3", "topic/3"), "Third", True, 10, "controller"))
    api.gardens = GardenInventory((Garden(10, 600, "Empty", "UTC", (GardenMember("device-3", "thing-3"),)),))
    try:
        async_fire_time_changed(hass, next_tick, fire_all=True)
        await hass.async_block_till_done()
        assert api.calls.count("get_gardens") > old_calls
        assert ("device-3",) in received
        assert coordinator.get_device("device-3") is not None
        await _wait_for_mqtt_connected(coordinator)
    finally:
        await coordinator.async_shutdown()
    calls_after_unload = api.calls.count("get_gardens")
    async_fire_time_changed(hass, next_tick + timedelta(minutes=11), fire_all=True)
    await hass.async_block_till_done()
    assert api.calls.count("get_gardens") == calls_after_unload


async def test_coordinator_bootstrap_order_and_initial_shadow_get(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    # 2 devices → 2 point_log calls
    assert api.calls == ["login", "get_devices", "get_aws_identity", "get_point_log", "get_point_log"]
    assert aws_auth.calls[:2] == ["get_credentials_for_identity", "sigv4_sign_mqtt_url"]
    assert coordinator.device.device_id == "device-1"
    assert coordinator.device.scene_id == 66078
    assert len(_MqttStub.instances) == 1
    mqtt = _MqttStub.instances[0]
    assert mqtt.connected is True
    assert isinstance(mqtt.client_id, str)
    assert mqtt.client_id.startswith("ha-vivosun-")
    assert mqtt.client_id != mqtt.thing
    # Initial shadow get for both devices
    shadow_get_publishes = [p for p in mqtt.published if "/shadow/get" in p[0] and not p[0].endswith("/accepted")]
    assert len(shadow_get_publishes) == 2

    await coordinator.async_shutdown()


@pytest.mark.parametrize("mixed", [False, True])
async def test_unrouted_inventory_is_discovered_and_polled_without_mqtt_route(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, mixed: bool,
) -> None:
    api = _GardenApiStub()
    unrouted = DeviceInfo("inventory-only", '', None, "GrowHub", True, 66078, "controller")
    camera = DeviceInfo("camera", '', None, "GrowCam", True, 0, "camera")
    api.devices = [*api.devices, camera, unrouted] if mixed else [unrouted]
    api.gardens = GardenInventory((
        Garden(66078, 600, "First", "UTC", (
            *((GardenMember("device-1", "thing-1"),) if mixed else ()),
            GardenMember("inventory-only", ""),
        )),
        Garden(66079, 600, "Second", "UTC", (GardenMember("device-2", "thing-2"),) if mixed else ()),
    ))
    polled: list[str] = []
    original = api.get_point_log

    async def point_log(tokens: AuthTokens, device: DeviceInfo, **kwargs: int) -> dict[str, int | None]:
        polled.append(device.device_id)
        return await original(tokens, device, **kwargs)

    monkeypatch.setattr(api, "get_point_log", point_log)
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        assert coordinator.get_device("inventory-only") == unrouted
        assert "inventory-only" in polled
        assert len(_MqttStub.instances) == int(mixed)
        assert ("get_aws_identity" in api.calls) == mixed
        assert bool(aws.calls) == mixed
        polled.clear()
        await coordinator.async_refresh_inventory(force=True)
        await coordinator._refresh_point_log()
        assert coordinator.get_device("inventory-only") == unrouted
        assert "inventory-only" in polled
        if mixed:
            mqtt = _MqttStub.instances[0]
            assert {topic for topic, *_ in mqtt.published} == {
                "$aws/things/thing-1/shadow/get", "$aws/things/thing-2/shadow/get",
            }
            await coordinator._async_request_shadow_refresh("inventory-only")
            with pytest.raises(MQTTConnectionError):
                await coordinator.async_publish_shadow_update({}, device_id="inventory-only")
            assert len(mqtt.published) == 2
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_skips_point_log_for_no_scene_devices(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    api.devices = [
        DeviceInfo(
            device_id="vcure-1",
            model='vcure',
            mqtt_route=MqttRoute("thing-vcure", "topic/vcure"),
            name="VCure C80",
            online=True,
            scene_id=0,
            device_type="curing_box",
            supports_point_log=False,
        )
    ]
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    assert api.calls == ["login", "get_devices", "get_aws_identity"]

    await coordinator.async_shutdown()


async def test_camera_only_account_loads_and_restarts_without_mqtt(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    # Public issue #39: a GrowCam-only account must run LAN RTSP without AWS IoT.
    api = _ApiStub()
    api.devices = [
        DeviceInfo(
            device_id="cam-1",
            model='',
            mqtt_route=None,
            name="GrowCam C4",
            online=True,
            scene_id=0,
            device_type="camera",
            camera_username="cam-user",
            camera_password="cam-password",
        )
    ]
    aws_auth = _AwsAuthStub()
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    entry = MockConfigEntry(
        domain=DOMAIN, title="GrowCam", data={},
        options={CONF_CAMERA_IPS: {"cam-1": "192.168.2.45"}},
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id, coordinator=coordinator
    )

    for _ in range(2):
        await coordinator.async_start()
        await coordinator.async_refresh()
        assert api.calls[-2:] == ["login", "get_devices"]
        assert aws_auth.calls == []
        assert _MqttStub.instances == []
        assert coordinator.devices == []
        assert coordinator.is_mqtt_connected is False
        assert coordinator._refresh_task is None
        assert coordinator._reconnect_task is None

        cameras: list[VivosunGrowCamEntity] = []
        await async_setup_camera(hass, entry, cameras.extend)
        assert len(cameras) == 1
        assert await cameras[0].stream_source() == (
            "rtsp://cam-user:cam-password@192.168.2.45:554/"
        )
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert diagnostics["device"] is None
        assert diagnostics["camera_configuration"]["configured_count"] == 1

        await coordinator.async_shutdown()
        assert coordinator.camera_devices == []


async def test_coordinator_rejects_account_with_no_supported_devices(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    api.devices = []
    aws_auth = _AwsAuthStub()
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")

    with pytest.raises(VivosunResponseError, match="No devices found"):
        await coordinator.async_start()
    await coordinator.async_shutdown()

    assert aws_auth.calls == []
    assert _MqttStub.instances == []


async def test_coordinator_mqtt_callbacks_update_shadow_and_sensor_state(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    api.point_log = {"inHumi": 5500}
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    mqtt = _MqttStub.instances[0]
    device_id = coordinator.device.device_id
    shadow_payload = {
        "state": {
            "reported": {
                "light": {"mode": 0, "lv": 42, "manu": {"lv": 42, "spec": 20}, "inPlan": 0},
                "connected": 1,
            }
        }
    }
    await mqtt.emit(
        TOPIC_SHADOW_GET_ACCEPTED.format(thing=coordinator.device.mqtt_route.thing),
        json.dumps(shadow_payload).encode("utf-8"),
    )
    await mqtt.emit(
        TOPIC_CHANNEL_APP.format(topic_prefix=coordinator.device.mqtt_route.channel_prefix),
        b'{"inTemp":2300,"outTemp":1900}',
    )
    coordinator._sensor_states.setdefault(device_id, {}).update({"inHumi": 5500})

    shadows = coordinator.data["shadows"]
    sensors = coordinator.data["sensors"]
    device_shadow = shadows[device_id]
    device_sensors = sensors[device_id]
    assert isinstance(device_shadow, dict)
    assert isinstance(device_sensors, dict)
    assert device_shadow["light"]["level"] == 42
    assert device_shadow["connection"]["connected"] is True
    assert device_sensors["inTemp"] == 2300
    assert device_sensors["outTemp"] == 1900
    assert device_sensors["inHumi"] == 5500

    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("model", "report", "target", "action", "on_payload", "target_payload", "off_payload"),
    [
        (
            "vshtw72",
            b'{"state":{"reported":{"connected":true,"heat":{"state":1}}}}',
            None,
            None,
            b'{"state":{"desired":{"heat":{"state":1}}}}',
            b'{"state":{"desired":{"heat":{"tTemp":1900}}}}',
            b'{"state":{"desired":{"heat":{"state":0}}}}',
        ),
        (
            "VSHTW70",
            b'{"version":1,"state":{"reported":{"heat":{"state":1,"tTemp":2327,"vpdSwit":0,"inPlan":0}}}}',
            23.27,
            None,
            b'{"state":{"desired":{"heat":{"state":1}}}}',
            b'{"state":{"desired":{"heat":{"tTemp":1900}}}}',
            b'{"state":{"desired":{"heat":{"state":0}}}}',
        ),
        (
            "VSHTLEGACY1",
            b'{"state":{"reported":{"connected":true,"heat":{"on":1,"state":1,"targetTemp":1900,"tTemp":null}}}}',
            19.0,
            HVACAction.HEATING,
            b'{"state":{"desired":{"heat":{"on":1}}}}',
            b'{"state":{"desired":{"heat":{"targetTemp":1900}}}}',
            b'{"state":{"desired":{"heat":{"on":0}}}}',
        ),
    ],
    ids=["w72-initial-sparse", "w70-paired-report", "legacy-mixed-null"],
)
async def test_heater_mqtt_protocol_is_selected_by_model(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
    model: str,
    report: bytes,
    target: float | None,
    action: HVACAction | None,
    on_payload: bytes,
    target_payload: bytes,
    off_payload: bytes,
) -> None:
    api = _ApiStub()
    api.devices = [replace(
        api.devices[0], model=model, device_type="heater",
        mqtt_route=MqttRoute("heater-thing", "topic/heater"),
    )]
    aws = _AwsAuthStub()
    aws.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws)

    entry = MockConfigEntry(domain=DOMAIN, title="Test heater", data={})
    entry.add_to_hass(hass)
    coordinator = VivosunCoordinator(hass, object(), email="offline@example.invalid", password="unused")
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry_id=entry.entry_id, coordinator=coordinator)
    await coordinator.async_start()
    try:
        mqtt = _MqttStub.instances[0]
        added: list[Entity] = []
        await async_setup_climate(hass, entry, added.extend)
        assert len(added) == 1
        heater = added[0]
        assert isinstance(heater, VivosunHeaterClimateEntity)

        if model == "VSHTLEGACY1":
            assert heater.hvac_mode == HVACMode.OFF
        else:
            assert heater.hvac_mode is None
            assert heater.hvac_action is None
        assert heater.native_target_temperature is None
        await mqtt.emit("$aws/things/heater-thing/shadow/get/accepted", report)
        assert heater.hvac_mode == HVACMode.HEAT
        assert heater.native_target_temperature == target
        assert heater.hvac_action == action

        if model == "vshtw72":
            with pytest.raises(ServiceValidationError):
                await heater.async_set_temperature(temperature=19)
            await mqtt.emit("$aws/things/heater-thing/shadow/update/accepted",
                            b'{"version":2,"state":{"reported":{"heat":{"vpdSwit":0,"inPlan":0}}}}')
            assert heater.hvac_mode == HVACMode.HEAT
        initial_count = len(mqtt.published)
        await heater.async_turn_on()
        await heater.async_set_temperature(temperature=19)
        await heater.async_turn_off()
        assert mqtt.published[initial_count:] == [
            ("$aws/things/heater-thing/shadow/update", on_payload, 0, False),
            ("$aws/things/heater-thing/shadow/update", target_payload, 0, False),
            ("$aws/things/heater-thing/shadow/update", off_payload, 0, False),
        ]
        if model != "VSHTLEGACY1":
            topic = "$aws/things/heater-thing/shadow/update/accepted"
            await mqtt.emit(topic, b'{"version":5,"state":{"desired":{"heat":{"vpdSwit":0}}}}')
            await mqtt.emit(topic, b'{"version":4,"state":{"reported":{"heat":{"vpdSwit":1,"tVpd":100}}}}')
            await mqtt.emit(topic, b'{"version":3,"state":{"reported":{"heat":{"vpdSwit":0}}}}')
            await mqtt.emit(topic, b'{"version":6,"state":{"reported":{"heat":{"tTemp":2389}}}}')
            assert heater.extra_state_attributes == {"control_basis": "vpd", "target_vpd_kpa": 1.0}
            assert heater.native_target_temperature is None
            with pytest.raises(ServiceValidationError):
                await heater.async_set_temperature(temperature=19)
            await mqtt.emit(topic, b'{"version":7,"state":{"reported":{"heat":{"vpdSwit":0}}}}')
            assert heater.native_target_temperature == 23.89
            await coordinator._connect_mqtt()
            mqtt = _MqttStub.instances[-1]
            await mqtt.emit(topic, b'{"state":{"reported":{"heat":{"state":0}}}}')
            await mqtt.emit(topic, b'{"version":6,"state":{"reported":{"heat":{"vpdSwit":0,"inPlan":0}}}}')
            await mqtt.emit(topic, b'{"version":8,"state":{"reported":{"connected":true}}}')
            assert heater.hvac_mode is None and heater.hvac_action is None
            assert heater.native_target_temperature is None
            with pytest.raises(ServiceValidationError):
                await heater.async_set_temperature(temperature=19)
            await mqtt.emit(topic, b'{"version":9,"state":{"reported":{"heat":{"state":0}}}}')
            assert heater.hvac_mode == HVACMode.OFF and heater.hvac_action == HVACAction.OFF
            await mqtt.emit(topic, b'{"version":10,"state":{"reported":{"heat":{"state":2}}}}')
            assert heater.hvac_mode is None and heater.hvac_action is None
    finally:
        await coordinator.async_shutdown()


async def test_spectrum_requires_current_manual_reports_after_reconnect(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws = _AwsAuthStub()
    aws.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws)
    coordinator = VivosunCoordinator(hass, object(), email="offline@example.invalid", password="unused")
    await coordinator.async_start()
    spectrum = VivosunSpectrumSelect(coordinator, "device-1")
    topic = "$aws/things/thing-1/shadow"

    async def report(mqtt: _MqttStub, version: int, light: dict[str, object], stamp: int) -> None:
        await mqtt.emit(f"{topic}/update/accepted", json.dumps({
            "version": version,
            "state": {"reported": {"light": light}},
            "metadata": {"reported": {"light": {field: {"timestamp": stamp} for field in light}}},
        }).encode())

    try:
        original = _MqttStub.instances[-1]
        await report(original, 10, {"mode": 0, "inPlan": 0, "spec": 50}, 100)
        assert coordinator.manual_restore_allowed("device-1", "light")
        assert spectrum.current_option == "Vegetative"
        await original.emit(f"{topic}/get/accepted", b'{"version":11,"state":{"reported":{"connected":1}}}')
        await coordinator._connect_mqtt()
        current = _MqttStub.instances[-1]
        assert current is not original
        await current.emit(f"{topic}/get/accepted", b'{"version":12,"state":{"reported":{"connected":1}}}')
        assert spectrum.available
        assert spectrum.current_option == "Vegetative"

        async def assert_blocked() -> None:
            assert not coordinator.manual_restore_allowed("device-1", "light")
            with pytest.raises(ServiceValidationError, match="manual mode"):
                await spectrum.async_select_option("Bloom")
            assert not any(name.endswith("/shadow/update") for name, *_ in current.published)

        await assert_blocked()
        await report(original, 100, {"mode": 0, "inPlan": 0, "spec": 100}, 200)
        await assert_blocked()
        await report(current, 9, {"mode": 0, "inPlan": 0, "spec": 20}, 90)
        await assert_blocked()
        await report(current, 11, {"mode": 0, "inPlan": 0}, 101)
        await assert_blocked()
        await report(current, 13, {"mode": 0, "inPlan": 0, "spec": 20}, 90)
        await assert_blocked()
        await current.emit(f"{topic}/update/accepted", json.dumps({
            "version": 14, "state": {"desired": {"light": {"mode": 0, "inPlan": 0, "spec": 100}}},
        }).encode())
        await assert_blocked()
        assert spectrum.current_option == "Vegetative"
        await report(current, 15, {"mode": 0}, 110)
        await assert_blocked()
        await report(current, 15, {"inPlan": False}, 110)
        assert coordinator.manual_restore_allowed("device-1", "light")
        await spectrum.async_select_option("Bloom")
        assert spectrum.current_option == "Vegetative"
        assert [(name, json.loads(payload), qos) for name, payload, qos, _ in current.published
                if name.endswith("/shadow/update")] == [
            (f"{topic}/update", {"state": {"desired": {"light": {"manu": {"spec": 100}}}}}, 1),
        ]
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("model", ["VSCTL001", "VSCTLE42A"])
async def test_desired_documents_do_not_recover_manual_authority(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, model: str,
) -> None:
    api = _GardenApiStub()
    api.devices[1] = replace(api.devices[1], model=model)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    topic = "$aws/things/thing-1/shadow"
    reported = {"light": {"mode": 0, "inPlan": 0, "spec": 50}}
    metadata = {"reported": {"light": {"mode": {"timestamp": 100}, "inPlan": {"timestamp": 100}}}}
    previous = {"version": 10, "state": {"reported": reported}, "metadata": metadata}
    try:
        await _start_gardens(coordinator)
        await _MqttStub.instances[-1].emit(f"{topic}/get/accepted", json.dumps(previous).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")
        await coordinator._connect_mqtt()
        mqtt = _MqttStub.instances[-1]
        spectrum = VivosunSpectrumSelect(coordinator, "device-1")
        current = {**previous, "version": 11, "state": {"reported": reported, "desired": {"light": {"lv": 80}}}}
        await mqtt.emit(f"{topic}/update/documents", json.dumps({
            "previous": previous, "current": current,
        }).encode())
        assert spectrum.current_option == "Vegetative"
        assert coordinator.reported_operation_mode("device-1", "light") is None
        assert not coordinator.manual_restore_allowed("device-1", "light")
        with pytest.raises(ServiceValidationError, match="manual mode"):
            await spectrum.async_select_option("Bloom")

        mode_only = {"version": 12, "state": {"reported": reported}, "metadata": {"reported": {"light": {
            "mode": {"timestamp": 110}, "inPlan": {"timestamp": 100},
        }}}}
        await mqtt.emit(f"{topic}/update/documents", json.dumps({
            "previous": current, "current": mode_only,
        }).encode())
        assert coordinator.reported_operation_mode("device-1", "light") == 0
        assert not coordinator.manual_restore_allowed("device-1", "light")
        await mqtt.emit(f"{topic}/update/accepted", json.dumps({
            "version": 12, "state": {"reported": {"light": {"inPlan": 0}}},
            "metadata": {"reported": {"light": {"inPlan": {"timestamp": 110}}}},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")

        nonmanual = {"version": 13, "state": {"reported": {"light": {"mode": 1, "inPlan": 1}}},
                     "metadata": {"reported": {"light": {
                         "mode": {"timestamp": 120}, "inPlan": {"timestamp": 120},
                     }}}}
        await mqtt.emit(f"{topic}/update/documents", json.dumps({
            "previous": nonmanual, "current": {**nonmanual, "version": 14},
        }).encode())
        assert not coordinator.manual_restore_allowed("device-1", "light")
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(("model", "reacquire", "first_report"), [
    ("VSCTL001", False, None),
    ("VSCTL001", False, {}),
    ("VSCTL001", False, {"cFan": {"mode": -6666, "inPlan": -6666}}),
    ("VSCTL001", True, {"cFan": {"mode": -6666, "inPlan": -6666}}),
    ("VSCTL002", False, None),
    ("VSCTL002", True, None),
])
async def test_manual_recovery_retries_despite_healthy_telemetry(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, model: str, reacquire: bool,
    first_report: dict[str, object] | None,
) -> None:
    api = _GardenApiStub()
    original = api.devices[1] = replace(api.devices[1], model=model)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    get_topic = TOPIC_SHADOW_GET.format(thing="thing-1")
    accepted = TOPIC_SHADOW_GET_ACCEPTED.format(thing="thing-1")
    reported = {"ctrlTyp": 4, "cFan": {"mode": 0, "inPlan": 0}}
    try:
        await _start_gardens(coordinator)
        await _MqttStub.instances[-1].emit(accepted, json.dumps({
            "version": 10, "state": {"reported": reported},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "cFan")
        if reacquire:
            inventory = api.gardens
            first, *others = inventory.gardens
            api.devices[1] = replace(original, mqtt_route=None)
            api.gardens = GardenInventory((replace(first, members=(GardenMember("device-1", None),)), *others))
            await coordinator.async_refresh_inventory(force=True)
            api.devices[1] = original
            api.gardens = inventory
            await coordinator.async_refresh_inventory(force=True)
            if model == "VSCTL002":
                assert not coordinator.selected_controls("device-1")
        else:
            await coordinator._connect_mqtt()
        mqtt = _MqttStub.instances[-1]
        await mqtt.emit("topic/1/channel/app", b'{"inTemp":2300}')
        assert coordinator.data["shadows"]["device-1"]["connection"]["connected"] is True

        def requests() -> list[str]:
            return [
                token for name, payload, *_ in mqtt.published
                if name == get_topic and isinstance(token := json.loads(payload).get("clientToken"), str)
            ]

        initial = requests()
        assert len(initial) == 1
        if first_report is not None:
            await mqtt.emit(accepted, json.dumps({
                "version": 10, "clientToken": initial[0], "state": {"reported": first_report},
            }).encode())
        assert not coordinator.manual_restore_allowed("device-1", "cFan")
        await coordinator._async_refresh_stale_shadow_states()
        assert requests() == initial
        coordinator._last_shadow_refresh_request_at["device-1"] -= timedelta(seconds=31)
        await coordinator._async_refresh_stale_shadow_states()
        assert len(requests()) == 2 and requests()[-1] != initial[0]
        await mqtt.emit(accepted, json.dumps({
            "version": 10, "clientToken": initial[0], "state": {"reported": reported},
        }).encode())
        assert not coordinator.manual_restore_allowed("device-1", "cFan")
        await mqtt.emit(accepted, json.dumps({
            "version": 10, "clientToken": requests()[-1],
            "state": {"reported": {"ctrlTyp": 4, "cFan": {"mode": 0}}},
        }).encode())
        assert not coordinator.manual_restore_allowed("device-1", "cFan")
        coordinator._last_shadow_refresh_request_at["device-1"] -= timedelta(seconds=31)
        await coordinator._async_refresh_stale_shadow_states()
        assert len(requests()) == 3
        await mqtt.emit(accepted, json.dumps({
            "version": 10, "clientToken": requests()[-1],
            "state": {"reported": {"cFan": {"mode": 1, "inPlan": 0}}},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "cFan")
        coordinator._last_shadow_refresh_request_at["device-1"] -= timedelta(seconds=31)
        await coordinator._async_refresh_stale_shadow_states()
        assert len(requests()) == 3
        await mqtt.emit(accepted, json.dumps({
            "version": 9, "clientToken": requests()[-1],
            "state": {"reported": {"cFan": {"mode": 1, "inPlan": 1}}},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "cFan")
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(("reacquire", "partial_read"), [(False, False), (False, True), (True, False)])
async def test_recovery_keeps_previous_channels_after_a_sparse_report(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, reacquire: bool, partial_read: bool,
) -> None:
    api = _GardenApiStub()
    original = api.devices[1] = replace(api.devices[1], model="VSCTLE42A")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    get = TOPIC_SHADOW_GET.format(thing="thing-1")
    accepted = TOPIC_SHADOW_GET_ACCEPTED.format(thing="thing-1")
    reported = {"mode": 0, "inPlan": 0}
    try:
        await _start_gardens(coordinator)
        await _MqttStub.instances[-1].emit(accepted, json.dumps({
            "version": 10, "state": {"reported": {"light": reported, "cFan": reported}},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")
        assert coordinator.manual_restore_allowed("device-1", "cFan")
        if reacquire:
            generation = coordinator._inventory_generation
            await coordinator._accept_inventory(
                api.gardens, [api.devices[0], replace(original, mqtt_route=None)], generation, capture_devices=[],
            )
            await coordinator._accept_inventory(api.gardens, api.devices, generation, capture_devices=[])
        else:
            await coordinator._connect_mqtt()
        mqtt = _MqttStub.instances[-1]
        await mqtt.emit("topic/1/channel/app", b'{"inTemp":2300}')

        def requests() -> list[bytes]:
            return [payload for name, payload, *_ in mqtt.published if name == get]

        before = requests()
        partial: dict[str, object] = {"version": 11, "state": {"reported": {"cFan": reported}}}
        if partial_read:
            partial["clientToken"] = json.loads(before[-1])["clientToken"]
        await mqtt.emit(
            accepted if partial_read else TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1"),
            json.dumps(partial).encode(),
        )
        assert coordinator.manual_restore_allowed("device-1", "cFan")
        assert not coordinator.manual_restore_allowed("device-1", "light")
        coordinator._last_shadow_refresh_request_at["device-1"] -= timedelta(seconds=31)
        await coordinator._async_refresh_stale_shadow_states()
        assert len(requests()) == len(before) + 1

        current = requests()
        await mqtt.emit(accepted, json.dumps({
            "version": 11, "clientToken": json.loads(current[-1])["clientToken"],
            "state": {"reported": {"light": reported}},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")
        coordinator._last_shadow_refresh_request_at["device-1"] -= timedelta(seconds=31)
        await coordinator._async_refresh_stale_shadow_states()
        assert requests() == current
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("previous_version", [10, None])
@pytest.mark.parametrize("model", ["VSCTL001", "VSCTLE42A"])
async def test_current_shadow_read_reestablishes_unchanged_manual_facts(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, previous_version: int | None, model: str,
) -> None:
    api = _ApiStub()
    api.devices[1] = replace(api.devices[1], model=model)
    aws = _AwsAuthStub()
    aws.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws)
    coordinator = VivosunCoordinator(hass, object(), email="offline@example.invalid", password="unused")
    await coordinator.async_start()
    spectrum = VivosunSpectrumSelect(coordinator, "device-1")
    topic = "$aws/things/thing-1/shadow/get"
    snapshot = {
        "version": previous_version, "state": {"reported": {"light": {"mode": 0, "inPlan": 0, "spec": 50}}},
        "metadata": {"reported": {"light": {field: {"timestamp": 100} for field in ("mode", "inPlan", "spec")}}},
    }

    try:
        await _MqttStub.instances[-1].emit(f"{topic}/accepted", json.dumps(snapshot).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")
        await coordinator._connect_mqtt()
        current = _MqttStub.instances[-1]
        foreign = {**snapshot, "version": 11, "clientToken": "foreign-read"}
        if previous_version is None:
            del foreign["metadata"]
        await current.emit(f"{topic}/accepted", json.dumps(foreign).encode())
        assert coordinator.reported_operation_mode("device-1", "light") is None
        assert not coordinator.manual_restore_allowed("device-1", "light")
        with pytest.raises(ServiceValidationError, match="manual mode"):
            await spectrum.async_select_option("Bloom")
        request = next(json.loads(payload) for name, payload, *_ in current.published if name == topic)
        await current.emit(f"{topic}/accepted", json.dumps({**snapshot, **request, "version": 10}).encode())
        assert coordinator.reported_operation_mode("device-1", "light") == 0
        assert coordinator.manual_restore_allowed("device-1", "light")
        await spectrum.async_select_option("Bloom")
        assert current.published[-1][2] == 1
    finally:
        await coordinator.async_shutdown()


async def test_mqtt_updates_keep_rest_poll_scheduled(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    """Repeated fan updates must not postpone the 90-second REST refresh."""
    api = _ApiStub()
    api.point_log = {"inTemp": 2150}
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    notifications: list[object] = []
    unsubscribe = coordinator.async_add_listener(lambda: notifications.append(coordinator.data))
    refresh_handle = coordinator._unsub_refresh.__self__
    assert refresh_handle is not None

    mqtt = _MqttStub.instances[0]
    device = coordinator.device
    for level in (25, 50, 75):
        await mqtt.emit(
            TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing=device.mqtt_route.thing),
            json.dumps({"state": {"reported": {"dFan": {"lv": level}}}}).encode(),
        )
        assert coordinator.data["shadows"][device.device_id]["dFan"]["level"] == level
        assert coordinator._unsub_refresh.__self__ is refresh_handle
        assert not refresh_handle.cancelled()

    assert len(notifications) == 3
    prior_polls = api.calls.count("get_point_log")
    await coordinator.async_refresh()
    assert api.calls.count("get_point_log") == prior_polls + 2

    unsubscribe()
    await coordinator.async_shutdown()


async def test_e42a_auto_mode_survives_level_only_accepted_update(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    # Issue #40: E42A reports mode=2 for Auto, then sends partial level updates.
    api = _ApiStub()
    api.devices[1] = replace(
        api.devices[1],
        model="VSCTLE42A",
        mqtt_route=replace(api.devices[1].mqtt_route, thing="vivosun-VSCTLE42A-acc-device-1"),
    )
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    mqtt = _MqttStub.instances[0]
    device = coordinator.device

    await mqtt.emit(
        TOPIC_SHADOW_GET_ACCEPTED.format(thing=device.mqtt_route.thing),
        b'{"state":{"reported":{"dFan":{"mode":2,"lv":0,"auto":{"tMax":2797}}}}}',
    )
    await mqtt.emit(
        TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing=device.mqtt_route.thing),
        b'{"state":{"reported":{"dFan":{"lv":20}}}}',
    )
    dfan = coordinator.data["shadows"][device.device_id]["dFan"]
    assert dfan["mode"] == 2
    assert dfan["level"] == 20
    assert dfan["auto"]["tMax"] == 2797

    await coordinator.async_shutdown()


async def test_c08_waits_for_reported_changes(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, object(), email="test", password="test")
    coordinator._devices = [
        DeviceInfo("ac", "VSACA08", MqttRoute("c08", "topic/ac"), "C08", True, 0, "air_conditioner"),
    ]
    coordinator._build_topic_maps()
    topic = "$aws/things/c08/shadow/"

    async def receive(kind: str, version: int, changes: dict[str, int]) -> None:
        message = {"version": version, "state": {kind: {"aircd": changes}}}
        await coordinator._handle_mqtt_publish(topic + "update/accepted", json.dumps(message).encode(), 1)

    await receive("reported", 1, {"state": 0, "func": 1, "tTemp": 2400})
    await receive("desired", 2, {"state": 1, "func": 3, "tTemp": 2100})
    assert coordinator.data["shadows"]["ac"]["aircd"] == {"state": 0, "func": 1, "target_temp": 2400}
    await receive("reported", 3, {"state": 1})
    assert coordinator.data["shadows"]["ac"]["aircd"] == {"state": 1, "func": 1, "target_temp": 2400}
    await receive("reported", 4, {"tTemp": 2100})
    assert coordinator.data["shadows"]["ac"]["aircd"]["target_temp"] == 2100


async def test_coordinator_accepts_desired_only_shadow_payloads(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    mqtt = _MqttStub.instances[0]
    device_id = coordinator.device.device_id
    await mqtt.emit(
        TOPIC_SHADOW_GET_ACCEPTED.format(thing=coordinator.device.mqtt_route.thing),
        b'{"state":{"desired":{"hmdf":{"on":1,"targetHumi":5500}}}}',
    )

    assert coordinator.data["shadows"][device_id]["hmdf"]["on"] is True
    assert coordinator.data["shadows"][device_id]["hmdf"]["target_humidity"] == 5500

    await coordinator.async_shutdown()


async def test_coordinator_reported_plan_does_not_call_obsolete_stage_info_api(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    mqtt = _MqttStub.instances[0]
    shadow_payload = {
        "state": {
            "reported": {
                "plan": {
                    "stage1": {"startT": 1700000000, "contId": "abc+seedling"},
                    "stage2": {"startT": 0, "contId": "def+veg"},
                },
                "connected": 1,
            }
        }
    }
    await mqtt.emit(
        TOPIC_SHADOW_GET_ACCEPTED.format(thing=coordinator.device.mqtt_route.thing),
        json.dumps(shadow_payload).encode("utf-8"),
    )

    assert api.plan_stage_info_calls == []
    await coordinator.async_shutdown()


async def test_latest_mqtt_event_survives_newer_manual_inventory_during_blocked_event_read(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.plans[66078] = _seedling_garden_recipe(66078, active=False)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entered, release = asyncio.Event(), asyncio.Event()
    entry: MockConfigEntry | None = None
    platform: EntityPlatform | None = None
    try:
        await _start_gardens(coordinator)
        entry, platform = await _setup_native_garden_sensors(hass, coordinator)
        old = api.plans[66078]
        latest = _seedling_garden_recipe(66078, active=True)
        real_read = api.get_garden_plans
        calls = 0

        async def observed(tokens: AuthTokens, scene_id: int) -> GardenPlans:
            nonlocal calls
            if scene_id != 66078:
                return await real_read(tokens, scene_id)
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
                return old
            return latest

        api.get_garden_plans = observed  # type: ignore[method-assign]
        mqtt = _MqttStub.instances[0]
        topic = TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1")
        await mqtt.emit(topic, b'{"state":{"reported":{"plan":{"stage1":{"startT":1,"contId":"one+seed"}}}}}')
        await asyncio.wait_for(entered.wait(), timeout=2)
        requested = asyncio.Event()
        queue = coordinator._queue_garden_read

        def observe(scene_id: int, *, periodic: bool = False) -> asyncio.Task[None] | None:
            task = queue(scene_id, periodic=periodic)
            if scene_id == 66078:
                requested.set()
            return task

        monkeypatch.setattr(coordinator, "_queue_garden_read", observe)
        manual = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await asyncio.wait_for(requested.wait(), timeout=2)
        await mqtt.emit(topic, b'{"state":{"reported":{"plan":{"stage1":{"startT":2,"contId":"two+seed"}}}}}')
        release.set()
        await asyncio.wait_for(manual, timeout=2)
        await hass.async_block_till_done()
        assert calls == 2
        assert _garden_sensor_state(hass, entry, 66078, "stage").state == "Seedling"
        assert _garden_sensor_state(hass, entry, 66078, "recipe").state == "Autoflower"
    finally:
        release.set()
        if entry is not None:
            await entry._async_process_on_unload(hass)
        if platform is not None:
            await platform.async_reset()
        await coordinator.async_shutdown()


async def test_cancelling_inventory_waiter_does_not_cancel_later_mqtt_stage_change(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.plans[66078] = _seedling_garden_recipe(66078, active=False)
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    entered, release = asyncio.Event(), asyncio.Event()
    try:
        await _start_gardens(coordinator)
        previous = api.plans[66078]
        latest = _seedling_garden_recipe(66078, active=True)
        real_read = api.get_garden_plans
        calls = 0

        async def paused(tokens: AuthTokens, scene_id: int) -> GardenPlans:
            nonlocal calls
            if scene_id != 66078:
                return await real_read(tokens, scene_id)
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
                return previous
            return latest

        api.get_garden_plans = paused  # type: ignore[method-assign]
        refresh = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await _MqttStub.instances[0].emit(
            TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1"),
            b'{"state":{"reported":{"plan":{"stage1":{"startT":1,"contId":"abc+seed"}}}}}',
        )
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh
        release.set()
        await _wait_for_garden_stage(coordinator, 66078, "Seedling")
        assert calls == 2
        assert coordinator.garden_plan_read(66078).plans == latest
    finally:
        release.set()
        await coordinator.async_shutdown()


async def test_mixed_inventory_and_event_garden_reads_share_three_slots(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    three_entered, release = asyncio.Event(), asyncio.Event()
    active = peak = 0
    refresh: asyncio.Task[None] | None = None
    try:
        await _start_gardens(coordinator)
        api.gardens = GardenInventory((*api.gardens.gardens, *(
            Garden(66081 + i, 600, f"Additional {i}", "UTC", ()) for i in range(4)
        )))
        real_read = api.get_garden_plans

        async def blocked(tokens: AuthTokens, scene_id: int) -> GardenPlans:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 3:
                three_entered.set()
            try:
                await release.wait()
                return await real_read(tokens, scene_id)
            finally:
                active -= 1

        api.get_garden_plans = blocked  # type: ignore[method-assign]
        refresh = asyncio.create_task(coordinator.async_refresh_inventory(force=True))
        await asyncio.wait_for(three_entered.wait(), timeout=2)
        mqtt = _MqttStub.instances[0]
        topic = TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1")
        await mqtt.emit(topic, b'{"state":{"reported":{"plan":{"stage1":{"startT":1,"contId":"live+seed"}}}}}')
        await coordinator._async_garden_tick(datetime.now(tz=UTC))
        assert peak == 3
        assert len(coordinator._garden_read_tasks) <= len(api.gardens.gardens)
        release.set()
        await asyncio.wait_for(refresh, timeout=3)
        assert peak == 3
    finally:
        release.set()
        if refresh is not None:
            await refresh
        await coordinator.async_shutdown()


async def test_capture_restores_bounded_known_stage_api_evidence_without_normal_fanout(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    client = VivosunApiClient(cast("aiohttp.ClientSession", object()))
    client.set_support_capture(coordinator._support_capture)
    calls: list[str] = []

    async def response(
        _method: str, _path: str, *, json_body: dict[str, object], **_kwargs: object,
    ) -> dict[str, object]:
        stage_id = cast("str", json_body["userPlanStageId"])
        calls.append(stage_id)
        if stage_id == "new":
            raise VivosunResponseError("must-not-appear-in-capture")
        return {"stageName": "Seedling", "icon": "", "planStageContent": json.dumps({
            "light": {"slot": []}, "hwId": "must-remain-private", "accessToken": "secret",
        })}

    monkeypatch.setattr(client, "_request_json", response)
    api.get_plan_stage_info = client.get_plan_stage_info  # type: ignore[method-assign]
    try:
        await _start_gardens(coordinator)
        mqtt = _MqttStub.instances[0]
        topic = TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1")
        reported = b'{"state":{"reported":{"plan":{"stage1":{"startT":1,"contId":"abc+seed"}}}}}'
        await mqtt.emit(topic, reported)
        assert calls == [] and not coordinator.support_capture_active

        # Enabling capture after the genuine MQTT report must still collect it.
        await coordinator.async_start_support_capture(max_events=10)
        await asyncio.wait_for(asyncio.gather(*coordinator._support_stage_tasks), timeout=2)
        snapshot = coordinator.support_capture_snapshot()
        assert calls == ["abc"]
        assert len(snapshot["stage_info_results"]) == 1
        saved = snapshot["stage_info_results"][0]
        assert saved["status"] == "success" and saved["stage_name"] == "Seedling"
        assert saved["content"]["hwId"] == "***" and saved["content"]["accessToken"] == "***"
        assert "must-remain-private" not in str(snapshot)

        # Duplicate, desired-only and unrelated reporting do not refetch.
        await mqtt.emit(topic, reported)
        await mqtt.emit(topic, b'{"state":{"desired":{"plan":{"stage1":{"startT":3}}}}}')
        await mqtt.emit(topic, b'{"state":{"reported":{"light":{"mode":1}}}}')
        assert calls == ["abc"]
        await coordinator.async_stop_support_capture()
        await mqtt.emit(topic, b'{"state":{"reported":{"plan":{"stage1":{"startT":3,"contId":"new+seed"}}}}}')
        assert calls == ["abc"]
        await coordinator.async_start_support_capture(max_events=10)
        await asyncio.wait_for(asyncio.gather(*coordinator._support_stage_tasks), timeout=2)
        assert calls == ["abc", "new"]
        saved = coordinator.support_capture_snapshot()["stage_info_results"]
        assert len(saved) == 1 and saved[0]["stage_id"] == "new"
        assert saved[0]["status"] == "error" and saved[0]["error_type"] == "VivosunResponseError"
        assert "must-not-appear-in-capture" not in str(saved)
    finally:
        await coordinator.async_shutdown()


async def test_capture_known_stage_failures_bounds_and_stop_cancel_pending_reads(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    three_entered, release = asyncio.Event(), asyncio.Event()
    in_flight = peak = 0
    calls: list[str] = []

    async def blocked(_tokens: AuthTokens, stage_id: str) -> object:
        nonlocal in_flight, peak
        calls.append(stage_id)
        in_flight += 1
        peak = max(peak, in_flight)
        if in_flight == 3:
            three_entered.set()
        try:
            await release.wait()
            raise VivosunResponseError("sensitive-stage-identifier")
        finally:
            in_flight -= 1

    api.get_plan_stage_info = blocked  # type: ignore[method-assign]
    try:
        await _start_gardens(coordinator)
        await coordinator.async_start_support_capture(max_events=10)
        mqtt = _MqttStub.instances[0]
        topic = TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1")
        for batch in range(8):
            stages = {f"stage{i + 1}": {"startT": batch + 1, "contId": f"stage-{batch * 4 + i}+known"}
                      for i in range(4)}
            await mqtt.emit(topic, json.dumps({"state": {"reported": {"plan": stages}}}).encode())
        await asyncio.wait_for(three_entered.wait(), timeout=2)
        assert len(coordinator._support_stage_seen) == SUPPORT_CAPTURE_MAX_STAGE_RESULTS
        assert peak == 3 and len(calls) == 3
        await coordinator.async_stop_support_capture()
        assert coordinator._support_stage_tasks == set()
        assert in_flight == 0
        assert coordinator.support_capture_snapshot()["stage_info_results"] == []
        assert not coordinator.support_capture_active
    finally:
        release.set()
        await coordinator.async_shutdown()


async def test_coordinator_channel_payload_recovers_stale_connection_state(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    mqtt = _MqttStub.instances[0]
    device_id = coordinator.device.device_id
    await mqtt.emit(
        TOPIC_SHADOW_GET_ACCEPTED.format(thing=coordinator.device.mqtt_route.thing),
        b'{"state":{"reported":{"connected":0}}}',
    )
    assert coordinator.data["shadows"][device_id]["connection"]["connected"] is False

    await mqtt.emit(
        TOPIC_CHANNEL_APP.format(topic_prefix=coordinator.device.mqtt_route.channel_prefix),
        b'{"inTemp":2300}',
    )

    assert coordinator.data["shadows"][device_id]["connection"]["connected"] is True
    await coordinator.async_shutdown()


async def test_coordinator_refresh_requests_shadow_sync_when_connection_state_is_stale(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "custom_components.vivosun_growhub.coordinator._SHADOW_REFRESH_INTERVAL_SECONDS",
        0.0,
    )
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    mqtt = _MqttStub.instances[0]
    shadow_get_publishes = [p for p in mqtt.published if p[0].endswith("/shadow/get")]
    assert len(shadow_get_publishes) == 2

    await mqtt.emit(
        TOPIC_SHADOW_GET_ACCEPTED.format(thing=coordinator.device.mqtt_route.thing),
        b'{"state":{"reported":{"connected":0}}}',
    )
    await coordinator._async_update_data()

    refreshed_shadow_gets = [p for p in mqtt.published if p[0] == TOPIC_SHADOW_GET.format(thing="thing-1")]
    assert len(refreshed_shadow_gets) == 2
    await coordinator.async_shutdown()


async def test_coordinator_refresh_loop_triggers_credentials_refresh_and_reconnect(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    now = datetime.now(tz=UTC)
    aws_auth.queue_credentials(_credentials(now + timedelta(seconds=1)))
    aws_auth.queue_credentials(_credentials(now + timedelta(hours=2)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    await _wait_for_credential_requests(aws_auth, expected_count=2)
    await _wait_for_mqtt_instances(expected_count=2)

    assert len(_MqttStub.instances) >= 2
    assert aws_auth.calls.count("get_credentials_for_identity") >= 2

    await coordinator.async_shutdown()


async def test_coordinator_credential_rotation_reconnects_once(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    now = datetime.now(tz=UTC)
    aws_auth.queue_credentials(_credentials(now + AWS_CREDENTIAL_REFRESH_SKEW + timedelta(seconds=0.5)))
    aws_auth.queue_credentials(_credentials(now + timedelta(hours=1)))
    aws_auth.queue_credentials(_credentials(now + timedelta(hours=1)))
    fetch_credentials = aws_auth.get_credentials_for_identity

    async def slow_refresh(identity: AwsIdentity) -> AwsCredentials:
        if aws_auth.calls:
            await asyncio.sleep(0.3)
        return await fetch_credentials(identity)

    monkeypatch.setattr(aws_auth, "get_credentials_for_identity", slow_refresh)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    try:
        await _wait_for_credential_requests(aws_auth, expected_count=2)
        await _wait_for_mqtt_connected(coordinator, max_wait_seconds=3.0)
        await asyncio.sleep(2.5)

        assert aws_auth.calls.count("get_credentials_for_identity") == 2
        assert len(_MqttStub.instances) == 2
    finally:
        await coordinator.async_shutdown()


def _expiring_then_fresh_credentials(aws_auth: _AwsAuthStub) -> None:
    now = datetime.now(tz=UTC)
    aws_auth.queue_credentials(_credentials(now + AWS_CREDENTIAL_REFRESH_SKEW + timedelta(seconds=0.3)))
    aws_auth.queue_credentials(_credentials(now + timedelta(hours=1)))


async def _wait_until(condition: Callable[[], bool], max_wait_seconds: float = 3.0) -> None:
    async with asyncio.timeout(max_wait_seconds):
        while True:
            if condition():
                return
            await asyncio.sleep(0.01)


async def test_coordinator_credential_rotation_hands_over_without_gap(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    connected_samples: list[bool] = []
    sampling = True

    async def sample() -> None:
        while sampling:
            connected_samples.append(coordinator.is_mqtt_connected)
            await asyncio.sleep(0)

    sampler = asyncio.create_task(sample())
    try:
        old = _MqttStub.instances[0]
        await old.emit("$aws/things/thing-1/shadow/get/accepted", b'{"version":5,"state":{"reported":{}}}')
        await _wait_until(lambda: old.disconnect_calls == 1)
        new = _MqttStub.instances[1]

        assert len(_MqttStub.instances) == 2
        assert False not in connected_samples
        assert coordinator._mqtt_client is new and new.connected
        assert TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1") in {t for t, _ in new.subscribed_topics}
        assert TOPIC_SHADOW_GET_ACCEPTED.format(thing="thing-2") in {t for t, _ in new.subscribed_topics}
        # The reads follow the old session's close, which runs in a task of its own.
        await _wait_until(lambda: {p[0] for p in new.published} >= {
            TOPIC_SHADOW_GET.format(thing="thing-1"), TOPIC_SHADOW_GET.format(thing="thing-2"),
        })
        # Session state survives a gapless handover.
        assert coordinator._shadow_versions.get("thing-1") == 5

        await old.emit("$aws/things/thing-1/shadow/get/accepted", b'{"version":6,"state":{"reported":{}}}')
        assert coordinator._shadow_versions.get("thing-1") == 5
        await new.emit("$aws/things/thing-1/shadow/get/accepted", b'{"version":7,"state":{"reported":{}}}')
        assert coordinator._shadow_versions.get("thing-1") == 7
    finally:
        sampling = False
        await sampler
        await coordinator.async_shutdown()


def _on_credential_refresh(monkeypatch: MonkeyPatch, aws_auth: _AwsAuthStub, action: Callable[[], None]) -> None:
    """Run action as the scheduled refresh fetches new credentials, before rotation starts."""
    fetch_credentials = aws_auth.get_credentials_for_identity

    async def fetch(identity: AwsIdentity) -> AwsCredentials:
        if aws_auth.calls:
            action()
        return await fetch_credentials(identity)

    monkeypatch.setattr(aws_auth, "get_credentials_for_identity", fetch)


async def test_coordinator_failed_rotation_keeps_current_session_and_retries(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_BACKOFF_INITIAL", 0.3)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_HEALTH_CHECK_SECONDS", 0.05)
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _on_credential_refresh(monkeypatch, aws_auth, lambda: setattr(_MqttStub, "connect_failures_remaining", 1))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_for_mqtt_instances(expected_count=2)
        await _wait_until(lambda: _MqttStub.instances[1].connect_calls == 1)

        assert coordinator._mqtt_client is old and old.connected and old.disconnect_calls == 0
        assert coordinator.is_mqtt_connected is True

        # The credentials are already fresh, so only the stale session keeps the rotation pending.
        await _wait_for_mqtt_instances(expected_count=3)
        retry = _MqttStub.instances[2]
        await _wait_until(lambda: old.disconnect_calls == 1)
        assert coordinator._mqtt_client is retry and retry.connected
        assert aws_auth.calls.count("get_credentials_for_identity") == 2
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_keeps_session_when_replacement_drops(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_BACKOFF_INITIAL", 0.3)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_HEALTH_CHECK_SECONDS", 0.05)
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    drops = {"remaining": 0}
    _on_credential_refresh(monkeypatch, aws_auth, lambda: drops.update(remaining=1))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    subscribe = _MqttStub.subscribe

    async def drop_on_rejection_subscribe(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        if drops["remaining"] and any(topic.endswith("/update/rejected") for topic, _ in topics):
            drops["remaining"] -= 1
            self.connected = False
            raise MQTTConnectionError("dropped")
        await subscribe(self, topics)

    monkeypatch.setattr(_MqttStub, "subscribe", drop_on_rejection_subscribe)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_for_mqtt_instances(expected_count=2)
        await _wait_until(lambda: _MqttStub.instances[1].disconnect_calls == 1)

        assert coordinator._mqtt_client is old and old.connected and old.disconnect_calls == 0

        await _wait_for_mqtt_instances(expected_count=3)
        await _wait_until(lambda: old.disconnect_calls == 1)
        assert coordinator._mqtt_client is _MqttStub.instances[2]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_subscribes_untracked_exposed_devices(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    holder: dict[str, VivosunCoordinator] = {}

    def lose_thing_2_subscription() -> None:
        # What a device subscription racing an earlier swap leaves behind.
        coordinator = holder["coordinator"]
        coordinator._subscribed_routes = {
            route for route in coordinator._subscribed_routes if route.thing != "thing-2"
        }

    _on_credential_refresh(monkeypatch, aws_auth, lose_thing_2_subscription)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    holder["coordinator"] = coordinator
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)
        new = _MqttStub.instances[1]

        assert TOPIC_SHADOW_GET_ACCEPTED.format(thing="thing-2") in {t for t, _ in new.subscribed_topics}
        assert "thing-2" in {route.thing for route in coordinator._subscribed_routes}
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_finishes_handover_when_a_late_subscription_fails(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    late = DeviceInfo(
        device_id="device-3", model='3', mqtt_route=MqttRoute("thing-3", "topic/3"),
        name="Device C", online=True, scene_id=66079, device_type="humidifier",
    )
    holder: dict[str, VivosunCoordinator] = {}
    refused: list[_MqttStub] = []
    refusing = [True]
    subscribe = _MqttStub.subscribe
    disconnect = _MqttStub.disconnect

    async def refuse_late_route(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        if refusing[0] and any("thing-3" in topic for topic, _ in topics):
            refused.append(self)
            raise MQTTConnectionError("refused")
        await subscribe(self, topics)

    async def expose_late_device(self: _MqttStub) -> None:
        # An inventory refresh exposing a device while the old session closes.
        if self is _MqttStub.instances[0]:
            holder["coordinator"]._devices.append(late)
            api.devices.append(late)
            api.gardens = _garden_inventory(added=True)
        await disconnect(self)

    monkeypatch.setattr(_MqttStub, "subscribe", refuse_late_route)
    monkeypatch.setattr(_MqttStub, "disconnect", expose_late_device)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    holder["coordinator"] = coordinator
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)
        new = _MqttStub.instances[1]
        reads = {TOPIC_SHADOW_GET.format(thing="thing-1"), TOPIC_SHADOW_GET.format(thing="thing-2")}
        await _wait_until(lambda: {p[0] for p in new.published} >= reads)

        # The replacement did try the late route, the other devices are still read,
        # and the failed route stays untracked for a later retry.
        assert refused == [new]
        assert "thing-3" not in {route.thing for route in coordinator._subscribed_routes}
        assert coordinator._mqtt_client is new
        # No reply could reach it, so its shadow is not requested yet.
        assert TOPIC_SHADOW_GET.format(thing="thing-3") not in {p[0] for p in new.published}
        # Not by the stale-state poll either, even once its shadow reads disconnected.
        coordinator._shadow_states["device-3"] = {"connection": {"connected": False}}
        await coordinator._async_refresh_stale_shadow_states()
        assert TOPIC_SHADOW_GET.format(thing="thing-3") not in {p[0] for p in new.published}

        # The inventory pass that subscribes it again also reads its shadow.
        refusing[0] = False
        published = len(new.published)
        await coordinator.async_refresh_inventory(force=True)
        assert "thing-3" in {route.thing for route in coordinator._subscribed_routes}
        assert TOPIC_SHADOW_GET.format(thing="thing-3") in {p[0] for p in new.published[published:]}
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_restarts_support_capture_when_probe_cleanup_fails(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    holder: dict[str, VivosunCoordinator] = {}
    rotating: list[bool] = []

    def start_capture() -> None:
        holder["coordinator"]._support_capture._active = True
        rotating.append(True)

    _on_credential_refresh(monkeypatch, aws_auth, start_capture)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    holder["coordinator"] = coordinator
    scheduled: list[object] = []
    probe_cleanup = coordinator._disconnect_support_capture_probe_client

    async def failing_probe_cleanup() -> None:
        if rotating:
            raise RuntimeError("probe close failed")
        await probe_cleanup()

    monkeypatch.setattr(coordinator, "_disconnect_support_capture_probe_client", failing_probe_cleanup)
    monkeypatch.setattr(
        coordinator, "_schedule_support_capture_initialization", lambda: scheduled.append(coordinator._mqtt_client),
    )
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)
        await _wait_until(lambda: bool(scheduled))

        assert scheduled == [_MqttStub.instances[1]]
    finally:
        rotating.clear()
        coordinator._support_capture._active = False
        await coordinator.async_shutdown()


async def test_coordinator_rotation_closes_old_session_when_cancelled(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    closing = asyncio.Event()
    release = asyncio.Event()
    closed: list[_MqttStub] = []
    disconnect = _MqttStub.disconnect

    async def slow_old_close(self: _MqttStub) -> None:
        if self is _MqttStub.instances[0] and not closed:
            closing.set()
            await release.wait()
            closed.append(self)
        await disconnect(self)

    monkeypatch.setattr(_MqttStub, "disconnect", slow_old_close)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    old = _MqttStub.instances[0]
    await asyncio.wait_for(closing.wait(), timeout=5)
    shutdown = asyncio.create_task(coordinator.async_shutdown())
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.wait_for(shutdown, timeout=5)

    assert closed == [old]
    assert not old.connected
    assert not _MqttStub.instances[1].connected


async def test_coordinator_rotation_closes_old_session_when_cancelled_during_replay(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    subscribe = _MqttStub.subscribe

    async def reject_early_on_replacement(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            await self.emit(rejected, b'{"code":400,"clientToken":"held"}')

    monkeypatch.setattr(_MqttStub, "subscribe", reject_early_on_replacement)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    replaying = asyncio.Event()
    handle_publish = coordinator._handle_mqtt_publish

    async def stall_replay(topic: str, payload: bytes, qos: int) -> None:
        if topic == rejected and len(_MqttStub.instances) > 1 and coordinator._mqtt_client is _MqttStub.instances[1]:
            replaying.set()
            await asyncio.Event().wait()
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", stall_replay)
    await coordinator.async_start()
    old = _MqttStub.instances[0]
    await asyncio.wait_for(replaying.wait(), timeout=5)
    await asyncio.wait_for(coordinator.async_shutdown(), timeout=5)

    assert old.disconnect_calls == 1
    assert not old.connected
    assert not _MqttStub.instances[1].connected


async def test_coordinator_rotation_drops_replacement_copies_the_old_session_handled(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    documents = "$aws/things/thing-1/shadow/update/documents"
    older = b'{"current":{"version":5,"state":{"reported":{"connected":false}}}}'
    newer = b'{"current":{"version":6,"state":{"reported":{"connected":true}}}}'
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    subscribe = _MqttStub.subscribe
    disconnect = _MqttStub.disconnect

    async def overlap_on_old_session(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            # Both reach the old session during the overlap; the replacement's
            # copy of the newer one arrives before the swap.
            await _MqttStub.instances[0].emit(documents, older)
            await _MqttStub.instances[0].emit(documents, newer)
            await self.emit(documents, newer)

    async def late_copy_on_replacement(self: _MqttStub) -> None:
        if self is _MqttStub.instances[0]:
            # The replacement's copy of the older document, delayed past the swap.
            await _MqttStub.instances[1].emit(documents, older)
        await disconnect(self)

    monkeypatch.setattr(_MqttStub, "subscribe", overlap_on_old_session)
    monkeypatch.setattr(_MqttStub, "disconnect", late_copy_on_replacement)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    handled: list[bytes] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def record(topic: str, payload: bytes, qos: int) -> None:
        if topic == documents:
            handled.append(payload)
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", record)
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)

        # Each document is handled once, in order; the late copy is dropped.
        assert handled == [older, newer]
        await _MqttStub.instances[1].emit(documents, older)
        # A copy is dropped only once: a later identical publish is handled.
        assert handled == [older, newer, older]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_drops_a_late_copy_however_long_after_the_swap(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    documents = "$aws/things/thing-1/shadow/update/documents"
    older = b'{"current":{"version":5,"state":{"reported":{"connected":false}}}}'
    newer = b'{"current":{"version":6,"state":{"reported":{"connected":true}}}}'
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    subscribe = _MqttStub.subscribe

    async def overlap_on_old_session(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            await _MqttStub.instances[0].emit(documents, older)
            await _MqttStub.instances[0].emit(documents, newer)

    monkeypatch.setattr(_MqttStub, "subscribe", overlap_on_old_session)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    handled: list[bytes] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def record(topic: str, payload: bytes, qos: int) -> None:
        if topic == documents:
            handled.append(payload)
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", record)
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)
        loop = asyncio.get_running_loop()
        now = loop.time()
        # The transport bounds no delivery delay: the replacement's copies arrive
        # long after the swap, in order, and are still dropped.
        monkeypatch.setattr(loop, "time", lambda: now + 3600)
        await _MqttStub.instances[1].emit(documents, older)
        await _MqttStub.instances[1].emit(documents, newer)
        monkeypatch.undo()

        assert handled == [older, newer]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_keeps_publishes_from_before_the_replacement_subscribed(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    # Replies to reads without a client token repeat byte for byte at one version.
    reply_topic = TOPIC_SHADOW_GET_ACCEPTED.format(thing="thing-2")
    reply = b'{"version":5,"timestamp":1,"state":{"reported":{}}}'
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    subscribe = _MqttStub.subscribe
    disconnect = _MqttStub.disconnect

    async def reply_before_thing_2_is_subscribed(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            assert reply_topic not in {topic for topic, _ in self.subscribed_topics}
            await _MqttStub.instances[0].emit(reply_topic, reply)

    async def identical_reply_after_swap(self: _MqttStub) -> None:
        if self is _MqttStub.instances[0]:
            await _MqttStub.instances[1].emit(reply_topic, reply)
        await disconnect(self)

    monkeypatch.setattr(_MqttStub, "subscribe", reply_before_thing_2_is_subscribed)
    monkeypatch.setattr(_MqttStub, "disconnect", identical_reply_after_swap)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    handled: list[bytes] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def record(topic: str, payload: bytes, qos: int) -> None:
        if topic == reply_topic:
            handled.append(payload)
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", record)
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)

        # The replacement was not subscribed, so no copy of the first was coming:
        # the later reply is a publish of its own and is handled.
        assert handled == [reply, reply]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_drops_late_copies_from_while_a_subscription_was_in_flight(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    documents = "$aws/things/thing-2/shadow/update/documents"
    older = b'{"current":{"version":5,"state":{"reported":{"connected":false}}}}'
    newer = b'{"current":{"version":6,"state":{"reported":{"connected":true}}}}'
    subscribe = _MqttStub.subscribe
    disconnect = _MqttStub.disconnect

    async def deliver_while_subscribing(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        if self is not _MqttStub.instances[0] and any(topic == documents for topic, _ in topics):
            # Requested but not yet acknowledged: the broker may already deliver copies.
            await _MqttStub.instances[0].emit(documents, older)
            await _MqttStub.instances[0].emit(documents, newer)
            await self.emit(documents, newer)
        await subscribe(self, topics)

    async def late_copy_on_replacement(self: _MqttStub) -> None:
        if self is _MqttStub.instances[0]:
            await _MqttStub.instances[1].emit(documents, older)
        await disconnect(self)

    monkeypatch.setattr(_MqttStub, "subscribe", deliver_while_subscribing)
    monkeypatch.setattr(_MqttStub, "disconnect", late_copy_on_replacement)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    handled: list[bytes] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def record(topic: str, payload: bytes, qos: int) -> None:
        if topic == documents:
            handled.append(payload)
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", record)
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)

        # The late copy of the older document is dropped, not merged after the newer.
        assert handled == [older, newer]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_handles_every_replacement_copy_of_repeated_telemetry(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    telemetry = "topic/1/channel/app"
    same = b'{"inTemp":2100}'
    later = b'{"inTemp":2200}'
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    subscribe = _MqttStub.subscribe
    disconnect = _MqttStub.disconnect

    async def telemetry_on_old_session(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            for payload in (same, same, later):
                await _MqttStub.instances[0].emit(telemetry, payload)

    async def late_copies_on_replacement(self: _MqttStub) -> None:
        if self is _MqttStub.instances[0]:
            for payload in (same, same, later):
                await _MqttStub.instances[1].emit(telemetry, payload)
        await disconnect(self)

    monkeypatch.setattr(_MqttStub, "subscribe", telemetry_on_old_session)
    monkeypatch.setattr(_MqttStub, "disconnect", late_copies_on_replacement)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    handled: list[bytes] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def record(topic: str, payload: bytes, qos: int) -> None:
        if topic == telemetry:
            handled.append(payload)
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", record)
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)

        # Telemetry is never matched as a duplicate, so the last reading wins.
        assert handled == [same, same, later, same, same, later]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_handles_copy_whose_old_handler_was_interrupted(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    documents = "$aws/things/thing-1/shadow/update/documents"
    document = b'{"current":{"version":5,"state":{"reported":{}}}}'
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    old_receive: list[asyncio.Task[None]] = []
    subscribe = _MqttStub.subscribe
    disconnect = _MqttStub.disconnect

    async def deliver_to_old_during_overlap(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            # The old session's receive task starts handling the document.
            old_receive.append(asyncio.create_task(_MqttStub.instances[0].emit(documents, document)))
            await asyncio.sleep(0)

    async def interrupt_old_handler(self: _MqttStub) -> None:
        if self is _MqttStub.instances[0]:
            # Closing the old session cancels its receive task mid-handler; the
            # replacement's copy arrives after the swap.
            old_receive[0].cancel()
            await asyncio.gather(old_receive[0], return_exceptions=True)
            await _MqttStub.instances[1].emit(documents, document)
        await disconnect(self)

    monkeypatch.setattr(_MqttStub, "subscribe", deliver_to_old_during_overlap)
    monkeypatch.setattr(_MqttStub, "disconnect", interrupt_old_handler)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    completed: list[bytes] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def stall_old_copy(topic: str, payload: bytes, qos: int) -> None:
        if topic == documents and coordinator._mqtt_client is _MqttStub.instances[0]:
            await asyncio.Event().wait()
        await handle_publish(topic, payload, qos)
        if topic == documents:
            completed.append(payload)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", stall_old_copy)
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)

        # The interrupted document is not lost: the replacement's copy is handled.
        assert completed == [document]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_replays_only_unseen_acknowledgements(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    accepted = "$aws/things/thing-1/shadow/update/accepted"
    stale = b'{"clientToken":"stale","version":3,"state":{"desired":{}}}'
    seen = b'{"clientToken":"seen","version":5,"state":{"desired":{}}}'
    unseen = b'{"clientToken":"unseen","version":9,"state":{"desired":{}}}'
    subscribe = _MqttStub.subscribe

    async def acknowledge_early_on_replacement(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            for payload in (stale, seen, unseen):
                await self.emit(accepted, payload)

    monkeypatch.setattr(_MqttStub, "subscribe", acknowledge_early_on_replacement)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    handled: list[tuple[bytes, bool]] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def record(topic: str, payload: bytes, qos: int) -> None:
        if topic == accepted:
            handled.append((payload, coordinator._mqtt_client is _MqttStub.instances[-1]))
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", record)
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        # The old session has already handled version 5 for this thing.
        await old.emit("$aws/things/thing-1/shadow/get/accepted", b'{"version":5,"state":{"reported":{}}}')
        await _wait_until(lambda: old.disconnect_calls == 1)

        # Only the acknowledgement newer than everything handled is replayed.
        assert handled == [(unseen, True)]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_settles_choice_whose_version_was_already_seen(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    accepted = "$aws/things/thing-1/shadow/update/accepted"
    # The acknowledgement for version 5 reaches only the replacement, while the
    # old session already saw version 5 in a full document.
    ack = b'{"clientToken":"choice","version":5,"state":{"desired":{"light":{"manu":{"lv":40}}}}}'
    subscribe = _MqttStub.subscribe

    async def acknowledge_early_on_replacement(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            await self.emit(accepted, ack)

    monkeypatch.setattr(_MqttStub, "subscribe", acknowledge_early_on_replacement)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    pending_at_old_close: list[bool] = []
    disconnect = _MqttStub.disconnect

    async def note_pending_choice(self: _MqttStub) -> None:
        if self is _MqttStub.instances[0]:
            pending_at_old_close.append("choice" in coordinator._pending_manual_choices)
        await disconnect(self)

    monkeypatch.setattr(_MqttStub, "disconnect", note_pending_choice)
    merged: list[str] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def record(topic: str, payload: bytes, qos: int) -> None:
        if topic == accepted:
            merged.append(topic)
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", record)
    await coordinator.async_start()
    try:
        coordinator._stage_manual_choice("device-1", "light", 40, 40, "choice")
        old = _MqttStub.instances[0]
        await old.emit("$aws/things/thing-1/shadow/get/accepted", b'{"version":5,"state":{"reported":{}}}')
        assert coordinator._shadow_versions.get("thing-1") == 5
        await _wait_until(lambda: old.disconnect_calls == 1)

        # The choice is settled by its token, and the older document is never merged.
        assert "choice" not in coordinator._pending_manual_choices
        assert merged == []
        # Settled before the old websocket starts closing, not after.
        assert pending_at_old_close == [False]
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_forgets_routes_the_replacement_does_not_hold(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    holder: dict[str, VivosunCoordinator] = {}
    stale = MqttRoute("thing-old", "topic/old")
    # A route a device used before moving; if it returns, it must subscribe again.
    _on_credential_refresh(monkeypatch, aws_auth, lambda: holder["coordinator"]._subscribed_routes.add(stale))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    holder["coordinator"] = coordinator
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)

        assert stale not in coordinator._subscribed_routes
        assert {route.thing for route in coordinator._subscribed_routes} == {"thing-1", "thing-2"}
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_rotation_keeps_rejections_seen_before_swap(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    _expiring_then_fresh_credentials(aws_auth)
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    rejected = TOPIC_SHADOW_UPDATE_REJECTED.format(thing="thing-1")
    subscribe = _MqttStub.subscribe

    async def reject_early_on_replacement(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        await subscribe(self, topics)
        if self is not _MqttStub.instances[0] and any(topic == rejected for topic, _ in topics):
            await self.emit(rejected, b'{"clientToken":"early","code":400}')

    monkeypatch.setattr(_MqttStub, "subscribe", reject_early_on_replacement)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    handled: list[tuple[str, bool]] = []
    handle_publish = coordinator._handle_mqtt_publish

    async def record(topic: str, payload: bytes, qos: int) -> None:
        handled.append((topic, coordinator._mqtt_client is _MqttStub.instances[-1]))
        await handle_publish(topic, payload, qos)

    monkeypatch.setattr(coordinator, "_handle_mqtt_publish", record)
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await _wait_until(lambda: old.disconnect_calls == 1)

        assert (rejected, True) in handled
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_dead_session_reconnects_from_scratch(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_HEALTH_CHECK_SECONDS", 0.05)
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    try:
        old = _MqttStub.instances[0]
        await old.emit("$aws/things/thing-1/shadow/get/accepted", b'{"version":5,"state":{"reported":{}}}')
        old.connected = False
        await _wait_for_mqtt_instances(expected_count=2)
        await _wait_for_mqtt_connected(coordinator)

        assert coordinator._mqtt_client is _MqttStub.instances[1]
        # Publishes may have been missed while disconnected, so ordering restarts.
        assert "thing-1" not in coordinator._shadow_versions
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_reconnect_supervisor_retries_after_failures(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_BACKOFF_INITIAL", 0.05)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_BACKOFF_MAX", 0.1)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_HEALTH_CHECK_SECONDS", 0.05)

    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    try:
        _MqttStub.connect_failures_remaining = 2
        mqtt = _MqttStub.instances[0]
        mqtt.connected = False
        coordinator._reconnect_event.set()
        await _wait_for_mqtt_instances(expected_count=3, max_wait_seconds=3.0)
        await _wait_for_mqtt_connected(coordinator, max_wait_seconds=3.0)

        assert len(_MqttStub.instances) >= 3
        assert coordinator.is_mqtt_connected is True
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_shutdown_cancels_tasks_and_disconnects_mqtt(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    mqtt = _MqttStub.instances[0]
    assert coordinator.is_mqtt_connected is True
    await coordinator.async_shutdown()

    assert mqtt.disconnect_calls == 1
    assert coordinator.is_mqtt_connected is False
    assert coordinator._refresh_task is None
    assert coordinator._reconnect_task is None


async def test_coordinator_publish_shadow_update_encodes_payload_variants(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    mqtt = _MqttStub.instances[0]
    initial_count = len(mqtt.published)

    await coordinator.async_publish_shadow_update({"state": {"desired": {"light": {"manu": {"lv": 60}}}}})
    await coordinator.async_publish_shadow_update('{"state":{"desired":{"light":{"manu":{"lv":10}}}}}')
    await coordinator.async_publish_shadow_update(b'{"state":{"desired":{"light":{"manu":{"lv":5}}}}}')

    shadow_update_topic = TOPIC_SHADOW_UPDATE.format(thing=coordinator.device.mqtt_route.thing)
    update_publishes = mqtt.published[initial_count:]
    assert update_publishes == [
        (shadow_update_topic, b'{"state":{"desired":{"light":{"manu":{"lv":60}}}}}', 0, False),
        (shadow_update_topic, b'{"state":{"desired":{"light":{"manu":{"lv":10}}}}}', 0, False),
        (shadow_update_topic, b'{"state":{"desired":{"light":{"manu":{"lv":5}}}}}', 0, False),
    ]

    await coordinator.async_shutdown()


async def test_optional_light_rejection_subscription_failure_preserves_connection(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    original_subscribe = _MqttStub.subscribe

    async def _subscribe(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        if len(topics) == 1 and topics[0][0].endswith("/update/rejected"):
            raise MQTTConnectionError("optional topic denied")
        await original_subscribe(self, topics)

    monkeypatch.setattr(_MqttStub, "subscribe", _subscribe)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    try:
        mqtt = _MqttStub.instances[0]
        assert mqtt.is_connected
        assert len([topic for topic, _ in mqtt.subscribed_topics if topic.endswith("/update/accepted")]) >= 1
        await coordinator.async_publish_shadow_update({"state": {"desired": {"light": {"manu": {"lv": 58}}}}})
        assert mqtt.published[-1][0].endswith("/shadow/update")
    finally:
        await coordinator.async_shutdown()


async def test_support_capture_defers_topic_subscription_if_mqtt_drops(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    original_subscribe = _MqttStub.subscribe

    async def _drop_probe_subscribe(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        if isinstance(self.client_id, str) and self.client_id.startswith("ha-vivosun-probe-"):
            self.connected = False
            raise MQTTConnectionError("MQTT client disconnected")
        await original_subscribe(self, topics)

    monkeypatch.setattr(_MqttStub, "subscribe", _drop_probe_subscribe)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    await coordinator.async_start_support_capture(max_events=100)

    await coordinator._support_capture_task
    snapshot = coordinator.support_capture_snapshot()
    events = cast("list[dict[str, object]]", snapshot["events"])
    subscription_results = cast("list[dict[str, object]]", snapshot["subscription_results"])
    assert snapshot["active"] is True
    assert coordinator.is_mqtt_connected is True
    assert any(event["kind"] == "support_topics_subscription_deferred" for event in events)
    assert subscription_results
    assert all(result["status"] == "deferred" for result in subscription_results)
    assert all(result["reason"] == "probe_disconnected" for result in subscription_results)
    assert any(
        event["kind"] == "support_topics_subscription_deferred"
        and event["data"]["primary_mqtt_connected"] is True
        and event["data"]["reason"] == "probe_disconnected"
        for event in events
    )

    await coordinator.async_shutdown()


async def test_capture_initialization_does_not_block_setup_or_shutdown(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    waiting = asyncio.Event()
    original_subscribe = _MqttStub.subscribe

    async def slow_subscribe(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        if self.client_id and self.client_id.startswith("ha-vivosun-probe-"):
            waiting.set()
            await asyncio.sleep(60)
        await original_subscribe(self, topics)

    monkeypatch.setattr(_MqttStub, "subscribe", slow_subscribe)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    await asyncio.wait_for(coordinator.async_start_support_capture(max_events=100), 1)
    await asyncio.wait_for(waiting.wait(), 1)
    assert coordinator.support_capture_active
    assert coordinator.is_mqtt_connected
    assert any(e["kind"] == "capture_initializing" for e in coordinator.support_capture_snapshot()["events"])
    await asyncio.wait_for(coordinator.async_shutdown(), 1)


async def test_support_capture_uses_only_exact_discovered_topics(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    topics = coordinator._support_capture_topic_names()

    assert "$aws/things/thing-1/shadow/get/rejected" in topics
    assert "$aws/things/thing-2/shadow/update/documents" in topics
    assert "topic/1/channel/app" in topics
    assert "topic/2/channel/app" in topics
    assert all("+" not in topic and "#" not in topic for topic in topics)

    await coordinator.async_shutdown()


async def test_capture_records_supported_mqtt_once_and_keeps_probe_only_traffic(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    skipped = CaptureDevice("thing-skipped", "skipped", "topic/skipped", "Unsupported", "unknown", ("sceneId",))
    api.capture_devices_override = [*api.capture_devices, skipped]
    auth = _AwsAuthStub()
    auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    await coordinator.async_start_support_capture(max_events=100)
    await coordinator._support_capture_task
    main = _MqttStub.instances[0]
    probe = coordinator._support_capture_probe_client
    assert probe is not None
    assert coordinator.support_capture_snapshot()["shadow_read_results"][0]["status"] == "accepted"

    topic = "$aws/things/thing-1/shadow/update/delta"
    payload = b'{"state":{"dFan":{"mode":2}}}'
    await probe.emit(topic, payload)
    await main.emit(topic, payload)
    await main.emit(topic, payload)
    # Repeated identical messages from the same source are valid observations.
    matching = [
        e for e in coordinator.support_capture_snapshot()["events"]
        if e["kind"] in ("mqtt_publish", "support_probe_mqtt_publish")
        and e["data"]["topic"] == redact_topic(topic)
    ]
    assert [e["kind"] for e in matching] == ["mqtt_publish", "mqtt_publish"]

    # The primary never subscribes to rejected topics or skipped-device shadows.
    await probe.emit("$aws/things/thing-1/shadow/get/rejected", b'{"code":403}')
    await probe.emit("$aws/things/thing-skipped/shadow/update/delta", payload)
    captured = [
        e for e in coordinator.support_capture_snapshot()["events"]
        if e["kind"] == "support_probe_mqtt_publish"
    ]
    assert {e["data"]["topic"] for e in captured} >= {
        redact_topic("$aws/things/thing-1/shadow/get/rejected"),
        redact_topic("$aws/things/thing-skipped/shadow/update/delta"),
    }

    main.connected = False
    await probe.emit(topic, b'{"state":{"dFan":{"mode":0}}}')
    assert coordinator.support_capture_snapshot()["events"][-1]["kind"] == "support_probe_mqtt_publish"
    assert coordinator.support_capture_snapshot()["events"][-1]["data"]["payload"]["state"]["dFan"]["mode"] == 0
    await coordinator.async_shutdown()


async def test_support_capture_records_accepted_and_rejected_topic_filters(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    original_subscribe = _MqttStub.subscribe

    async def _subscribe_with_single_rejection(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        if isinstance(self.client_id, str) and self.client_id.startswith("ha-vivosun-probe-"):
            assert len(topics) == 1
            if topics[0][0] == "$aws/things/thing-1/shadow/update/rejected":
                raise MQTTConnectionError("Broker rejected one or more topic subscriptions")
        await original_subscribe(self, topics)

    monkeypatch.setattr(_MqttStub, "subscribe", _subscribe_with_single_rejection)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    await coordinator.async_start_support_capture(max_events=100)

    await coordinator._support_capture_task
    snapshot = coordinator.support_capture_snapshot()
    events = cast("list[dict[str, object]]", snapshot["events"])
    subscription_results = cast("list[dict[str, object]]", snapshot["subscription_results"])
    by_topic = {cast("str", result["topic"]): result for result in subscription_results}

    assert coordinator.is_mqtt_connected is True
    assert by_topic[redact_topic("$aws/things/thing-1/shadow/update/rejected")]["status"] == "rejected"
    assert by_topic[redact_topic("topic/1/channel/app")]["status"] == "accepted"
    assert by_topic[redact_topic("topic/2/channel/app")]["status"] == "accepted"
    assert any(
        event["kind"] == "support_topics_subscribed"
        and cast("dict[str, object]", event["data"])["rejected_topic_count"] == 1
        for event in events
    )

    await coordinator.async_shutdown()


async def test_support_capture_records_model_metadata_results(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    api.devices = [
        DeviceInfo(
            device_id="device-2",
            model='VSHUMH05',
            mqtt_route=MqttRoute("vivosun-VSHUMH05-account-device-2", "topic/2"),
            name="AeroStream H05",
            online=True,
            scene_id=66079,
            device_type="humidifier",
        ),
        DeviceInfo(
            device_id="device-1",
            model='VSCTLE42AP',
            mqtt_route=MqttRoute("vivosun-VSCTLE42AP-account-device-1", "topic/1"),
            name="GrowHub E42A+",
            online=True,
            scene_id=66078,
            device_type="controller",
        ),
    ]
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    await coordinator.async_start_support_capture(max_events=100)

    snapshot = coordinator.support_capture_snapshot()
    model_metadata_results = cast(
        "list[dict[str, object]]", snapshot["model_metadata_results"]
    )
    by_token = {
        cast("str", result["model_code"]): result for result in model_metadata_results
    }

    assert by_token["VSCTLE42AP"]["matched"] is True
    assert by_token["VSCTLE42AP"]["default_name"] == "GrowHub E42A+"
    assert by_token["VSCTLE42AP"]["channel_param_key"] == {
        "0": {"temp": "bTemp", "humi": "bHumi"},
        "1": {"temp": "pTemp", "humi": "pHumi"},
    }
    assert by_token["VSHUMH05"]["matched"] is True
    assert by_token["VSHUMH05"]["comm_mode_list"] == ["MQTT"]
    assert by_token["VSHUMH05"]["data_upload_groups"] == [
        {
            "group_name": "Probe",
            "group_type": "CLIMATE",
            "shadow_channel": 0,
            "data_keys": ["pTemp", "pHumi", "pVpd", "pCo2"],
        }
    ]
    await coordinator.async_shutdown()


async def test_support_capture_includes_skipped_vseed_discovery_without_raw_details(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    api.skipped_devices = [{
        "device_group": "STORE",
        "model_token": "VSSBS40",
        "available_keys": ["clientId", "deviceId", "scene", "topicPrefix"],
        "missing_fields": ["sceneId"],
        "raw": {"setting": {"jf": {"devPass": "must-not-appear"}}},
    }]
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()

    await coordinator.async_start_support_capture(max_events=100)
    events = coordinator.support_capture_snapshot()["events"]
    discovery = next(event["data"] for event in events if event["kind"] == "skipped_discovery")
    assert discovery["devices"] == [{
        "device_group": "STORE",
        "model_token": "VSSBS40",
        "available_keys": ["clientId", "deviceId", "scene", "topicPrefix"],
        "missing_fields": ["sceneId"],
    }]
    assert "must-not-appear" not in str(coordinator.support_capture_snapshot())

    await coordinator.async_shutdown()


async def test_capture_reads_skipped_device_without_changing_entities(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    seed = CaptureDevice("vivosun-VSSBS40-account-seed", "seed", "vivosun/seed", "VSeed S40", "unknown", ("sceneId",))
    api.capture_devices_override = [*api.capture_devices, seed]
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    initial = coordinator.data
    assert not any(m.client_id and m.client_id.startswith("ha-vivosun-probe-") for m in _MqttStub.instances)

    await coordinator.async_start_support_capture(max_events=1)

    await coordinator._support_capture_task
    snapshot = coordinator.support_capture_snapshot()
    results = snapshot["shadow_read_results"]
    assert len(results) == 3
    assert all(r["status"] == "accepted" for r in results)
    assert next(r for r in results if r["model_token"] == "VSSBS40")["payload"]["state"]["reported"] == {"mode": 2}
    assert len(coordinator.devices) == 2
    assert coordinator.data == initial
    assert coordinator.is_mqtt_connected
    assert coordinator._support_capture_probe_client.is_connected
    seed_topic = f"$aws/things/{seed.client_id}/shadow/update/documents"
    await coordinator._support_capture_probe_client.emit(seed_topic, b'{"current":{"state":{"reported":{"mode":3}}}}')
    events = coordinator.support_capture_snapshot()["events"]
    assert events[-1]["data"]["payload"]["current"]["state"]["reported"]["mode"] == 3
    assert "account-seed" not in str(snapshot)
    await coordinator.async_shutdown()


@pytest.mark.parametrize("reply, expected", [("rejected", "rejected"), ("foreign", "timeout")])
async def test_capture_correlates_shadow_responses_and_records_failed_reads(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
    reply: str,
    expected: str,
) -> None:
    api = _ApiStub()
    api.devices = api.devices[:1]
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._SUPPORT_SHADOW_READ_TIMEOUT", 0.01)
    original_publish = _MqttStub.publish

    async def reply_to_read(self: _MqttStub, topic: str, payload: bytes, qos: int = 0, retain: bool = False) -> None:
        if self.client_id and self.client_id.startswith("ha-vivosun-probe-") and topic.endswith("/shadow/get"):
            self.published.append((topic, payload, qos, retain))
            token = json.loads(payload)["clientToken"] if reply == "rejected" else "other-client"
            await self.emit(topic + "/rejected", json.dumps({"clientToken": token, "code": 404}).encode())
            return
        await original_publish(self, topic, payload, qos, retain)

    monkeypatch.setattr(_MqttStub, "publish", reply_to_read)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    await coordinator.async_start_support_capture(max_events=10)
    await coordinator._support_capture_task
    result = coordinator.support_capture_snapshot()["shadow_read_results"][0]
    assert result["status"] == expected
    if reply == "rejected":
        assert result["code"] == 404
    assert coordinator.is_mqtt_connected
    await coordinator.async_shutdown()


async def test_skipped_only_account_can_start_metadata_only_then_opt_in_to_mqtt_capture(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    api.devices = []
    api.capture_devices_override = [
        CaptureDevice("vivosun-VSSBS40-account-seed", "seed", "", "VSeed S40", "unknown", ("sceneId", "topicPrefix"))
    ]
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    assert not coordinator.devices
    assert not _MqttStub.instances
    assert "get_aws_identity" not in api.calls

    await coordinator.async_start_support_capture(max_events=10)

    await coordinator._support_capture_task
    assert coordinator.support_capture_snapshot()["shadow_read_results"][0]["status"] == "accepted"
    assert not coordinator.devices
    assert not coordinator.is_mqtt_connected
    await coordinator.async_shutdown()


@pytest.mark.parametrize("failure", ["subscribe", "connect"])
async def test_capture_reports_permission_and_connection_failures_without_breaking_main(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, failure: str,
) -> None:
    api = _ApiStub()
    api.devices = api.devices[:1]
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)
    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    if failure == "connect":
        _MqttStub.connect_failures_remaining = 1
    else:
        original_subscribe = _MqttStub.subscribe

        async def reject_read(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
            if topics[0][0].endswith("/shadow/get/accepted"):
                raise MQTTConnectionError("Broker rejected one or more topic subscriptions")
            await original_subscribe(self, topics)

        monkeypatch.setattr(_MqttStub, "subscribe", reject_read)

    await coordinator.async_start_support_capture(max_events=10)

    await coordinator._support_capture_task
    result = coordinator.support_capture_snapshot()["shadow_read_results"][0]
    assert result["status"] == ("deferred" if failure == "connect" else "subscription_rejected")
    if failure == "connect":
        assert result["stage"] == "mqtt_connect"
    assert not any(topic.endswith("/shadow/get") for mqtt in _MqttStub.instances[1:] for topic, *_ in mqtt.published)
    assert coordinator.is_mqtt_connected
    await coordinator.async_shutdown()


async def test_connect_mqtt_defers_active_support_capture_topics_if_subscription_fails(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    await coordinator.async_start_support_capture(max_events=100)

    async def _fail_subscribe(_client: _MqttStub, _devices: tuple[CaptureDevice, ...]) -> None:
        raise MQTTConnectionError("MQTT client disconnected")

    coordinator._async_subscribe_support_capture_topics = _fail_subscribe  # type: ignore[method-assign]

    await coordinator._connect_mqtt()

    await coordinator._support_capture_task
    snapshot = coordinator.support_capture_snapshot()
    events = cast("list[dict[str, object]]", snapshot["events"])
    assert snapshot["active"] is True
    assert any(event["kind"] == "support_topics_subscription_deferred" for event in events)

    await coordinator.async_shutdown()


async def test_coordinator_ignores_malformed_and_non_object_shadow_payloads(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    mqtt = _MqttStub.instances[0]
    initial_data = coordinator.data

    await mqtt.emit(TOPIC_SHADOW_GET_ACCEPTED.format(thing=coordinator.device.mqtt_route.thing), b'{"state":')
    await mqtt.emit(TOPIC_SHADOW_GET_ACCEPTED.format(thing=coordinator.device.mqtt_route.thing), b'["not","object"]')

    assert coordinator.data == initial_data
    await coordinator.async_shutdown()


async def test_coordinator_reconnect_auth_failure_performs_full_relogin(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_BACKOFF_INITIAL", 0.05)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_BACKOFF_MAX", 0.1)
    monkeypatch.setattr("custom_components.vivosun_growhub.coordinator._RECONNECT_HEALTH_CHECK_SECONDS", 0.05)

    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=2)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    try:
        _MqttStub.auth_failures_remaining = 1
        _MqttStub.instances[0].connected = False
        coordinator._reconnect_event.set()
        await _wait_for_credential_requests(aws_auth, expected_count=2, max_wait_seconds=3.0)
        await _wait_for_mqtt_instances(expected_count=3, max_wait_seconds=3.0)
        await _wait_for_mqtt_connected(coordinator, max_wait_seconds=3.0)

        assert api.calls.count("login") >= 2
        assert api.calls.count("get_aws_identity") >= 2
        assert coordinator.is_mqtt_connected is True
    finally:
        await coordinator.async_shutdown()


async def test_coordinator_start_idempotent_and_select_device_requires_entries(
    hass: HomeAssistant,
    monkeypatch: MonkeyPatch,
) -> None:
    api = _ApiStub()
    aws_auth = _AwsAuthStub()
    aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws_auth)

    coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    await coordinator.async_start()
    await coordinator.async_start()
    assert len(_MqttStub.instances) == 1

    assert await coordinator._async_update_data() == coordinator.data
    await coordinator.async_shutdown()

    empty_api = _ApiStub()
    empty_api.devices = []
    empty_aws_auth = _AwsAuthStub()
    empty_aws_auth.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, empty_api, empty_aws_auth)
    empty_coordinator = VivosunCoordinator(hass, object(), email="user@example.com", password="secret")
    with pytest.raises(VivosunResponseError, match="No devices found"):
        await empty_coordinator.async_start()


async def test_same_thing_reacquisition_rejects_stale_authority_and_operations(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.devices[0] = replace(api.devices[0], device_type="controller")
    original = api.devices[1]
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        mqtt = _MqttStub.instances[0]

        async def report(thing: str, version: int, mode: int, plan: int, level: int, *,
                         suffix: str = "get/accepted", token: str | None = None) -> None:
            current = {
                "version": version,
                "state": {"reported": {"light": {"mode": mode, "inPlan": plan, "lv": level, "manu": {"lv": level}}}},
            }
            if token is not None:
                current["clientToken"] = token
            document = {"current": current} if suffix == "update/documents" else current
            await mqtt.emit(f"$aws/things/{thing}/shadow/{suffix}", json.dumps(document).encode())

        await report("thing-1", 41, 0, 0, 50)
        assert coordinator.manual_restore_allowed("device-1", "light")
        await coordinator.async_publish_light_level(70, device_id="device-1")
        old_token = json.loads(mqtt.published[-1][1])["clientToken"]
        await report("thing-1", 42, 1, 1, 50)
        assert not coordinator.manual_restore_allowed("device-1", "light")
        await report("thing-2", 900, 0, 0, 10)
        assert coordinator.manual_restore_allowed("device-2", "light")
        await report("thing-1", 41, 0, 0, 50)
        assert not coordinator.manual_restore_allowed("device-1", "light")

        api.devices[1] = replace(original, mqtt_route=None)
        api.gardens = GardenInventory((
            Garden(66078, 600, "First", "UTC", (GardenMember("device-1", None),)),
            Garden(66079, 600, "Second", "UTC", (GardenMember("device-2", "thing-2"),)),
        ))
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator.is_mqtt_connected
        assert coordinator._mqtt_client is mqtt
        assert not coordinator.manual_restore_allowed("device-1", "light")
        assert coordinator.manual_restore_allowed("device-2", "light")
        assert not any(key[0] == "device-1" for key in coordinator._pending_fields)

        api.devices[1] = original
        api.gardens = _garden_inventory()
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator._mqtt_client is mqtt
        assert not coordinator.manual_restore_allowed("device-1", "light")
        assert coordinator.reported_operation_mode("device-1", "light") is None
        for version, mode, plan in ((41, 0, 0), (42, 1, 1)):
            await report("thing-1", version, mode, plan, 50)
            assert not coordinator.manual_restore_allowed("device-1", "light")
            assert coordinator.reported_operation_mode("device-1", "light") is None

        boundary = coordinator._shadow_route_boundaries["thing-1"]
        retired = boundary.retired_tokens.copy()
        assert old_token in retired
        reads = [json.loads(mqtt.published[-1][1])["clientToken"]]
        for _ in range(3):
            await coordinator._async_request_shadow_refresh("device-1")
            reads.append(json.loads(mqtt.published[-1][1])["clientToken"])
        assert len(set(reads)) == 4
        assert boundary.retired_tokens == retired
        for stale_read in reads[:-1]:
            await report("thing-1", 43, 0, 0, 70, token=stale_read)
            assert not coordinator.manual_restore_allowed("device-1", "light")
        await report("thing-1", 43, 0, 0, 70, suffix="update/accepted", token=old_token)
        assert not coordinator.manual_restore_allowed("device-1", "light")
        await mqtt.emit("$aws/things/thing-1/shadow/update/rejected", json.dumps({
            "clientToken": old_token, "code": 409,
        }).encode())
        assert not coordinator.manual_restore_allowed("device-1", "light")

        await report("thing-1", 44, 0, 0, 50, suffix="update/documents")
        assert coordinator.manual_restore_allowed("device-1", "light")
        await coordinator.async_publish_light_level(80, device_id="device-1")
        token = json.loads(mqtt.published[-1][1])["clientToken"]
        await report("thing-1", 46, 1, 1, 80, suffix="update/accepted", token=old_token)
        await mqtt.emit("$aws/things/thing-1/shadow/update/rejected", json.dumps({
            "clientToken": old_token, "code": 409,
        }).encode())
        pending = coordinator._pending_fields[("device-1", "light", "level")]
        assert pending.token == token
        assert pending.value == 80
        assert coordinator.manual_restore_allowed("device-1", "light")
        await report("thing-1", 47, 0, 0, 80, suffix="update/accepted")
        assert ("device-1", "light", "level") not in coordinator._pending_fields
        assert coordinator.manual_restore_allowed("device-2", "light")
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("last_route", [False, True])
@pytest.mark.parametrize("previous_version", [42, None])
async def test_same_thing_reacquisition_accepts_correlated_unchanged_read(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, previous_version: int | None, last_route: bool,
) -> None:
    api = _GardenApiStub()
    original = api.devices[1]
    if last_route:
        api.devices = [original]
        api.gardens = GardenInventory(api.gardens.gardens[:1])
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        mqtt = _MqttStub.instances[0]
        topic = "$aws/things/thing-1/shadow/get/accepted"
        document = {"version": previous_version, "state": {"reported": {"light": {
            "mode": 0, "inPlan": 0, "lv": 50,
        }}}}
        await mqtt.emit(topic, json.dumps(document).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")
        retained = api.devices.copy()
        inventory = api.gardens
        api.devices = [replace(original, mqtt_route=None) if device is original else device for device in retained]
        first, *other_gardens = inventory.gardens
        api.gardens = GardenInventory((replace(first, members=(GardenMember("device-1", None),)), *other_gardens))
        await coordinator.async_refresh_inventory(force=True)
        assert mqtt.is_connected != last_route
        api.devices = retained
        api.gardens = inventory
        await coordinator.async_refresh_inventory(force=True)
        if last_route:
            await _wait_for_mqtt_connected(coordinator)
            assert len(_MqttStub.instances) == 2
            await mqtt.emit(topic, json.dumps({**document, "version": 41}).encode())
            assert not coordinator.manual_restore_allowed("device-1", "light")
            mqtt = _MqttStub.instances[1]
        if previous_version is not None:
            await mqtt.emit(topic, json.dumps({**document, "version": 41}).encode())
            assert not coordinator.manual_restore_allowed("device-1", "light")
        await mqtt.emit(topic, json.dumps(document).encode())
        assert not coordinator.manual_restore_allowed("device-1", "light")
        request = next(payload for name, payload, *_ in reversed(mqtt.published)
                       if name == "$aws/things/thing-1/shadow/get")
        token = json.loads(request)["clientToken"]
        await mqtt.emit(topic, json.dumps({**document, "clientToken": "old-read"}).encode())
        assert not coordinator.manual_restore_allowed("device-1", "light")
        await mqtt.emit(topic, json.dumps({**document, "version": 100, "clientToken": "foreign-read"}).encode())
        assert not coordinator.manual_restore_allowed("device-1", "light")
        if previous_version is not None:
            await mqtt.emit(topic, json.dumps({**document, "version": 41, "clientToken": token}).encode())
            assert not coordinator.manual_restore_allowed("device-1", "light")
        await mqtt.emit(topic, json.dumps({**document, "version": 42, "clientToken": token}).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")
        await mqtt.emit(topic, json.dumps({
            **document, "version": 41, "state": {"reported": {"light": {"mode": 1, "inPlan": 1}}},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")
        assert coordinator._mqtt_client is mqtt

        if previous_version is not None:
            await mqtt.emit(TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1"), json.dumps({
                "version": 42, "state": {"reported": {"light": {"spec": 20}}},
            }).encode())
            assert coordinator._shadow_states["device-1"]["light"].get("spectrum") is None

        await mqtt.emit(TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1"), json.dumps({
            "version": 43, "state": {"reported": {"light": {"inPlan": 1}}},
        }).encode())
        await coordinator._async_request_shadow_refresh("device-1")
        read_token = json.loads(mqtt.published[-1][1])["clientToken"]
        await mqtt.emit(topic, json.dumps({
            "version": 44, "clientToken": read_token, "state": {"reported": {"light": {"mode": 0}}},
        }).encode())
        assert not coordinator.manual_restore_allowed("device-1", "light")
        await mqtt.emit(TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1"), json.dumps({
            "version": 44, "state": {"reported": {"light": {"inPlan": 0}}},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("ack_first", [False, True])
@pytest.mark.parametrize("read_version", [71, 72])
async def test_reacquired_route_accepts_current_ack_in_either_order(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, ack_first: bool, read_version: int,
) -> None:
    api = _GardenApiStub()
    original = api.devices[1]
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        mqtt = _MqttStub.instances[0]
        get_topic = TOPIC_SHADOW_GET_ACCEPTED.format(thing="thing-1")
        ack_topic = TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-1")
        reported = {"light": {"mode": 0, "inPlan": 0, "lv": 50, "spec": 50}}
        await mqtt.emit(get_topic, json.dumps({"version": 70, "state": {"reported": reported}}).encode())
        api.devices[1] = replace(original, mqtt_route=None)
        api.gardens = GardenInventory((
            Garden(66078, 600, "First", "UTC", (GardenMember("device-1", None),)),
            Garden(66079, 600, "Second", "UTC", (GardenMember("device-2", "thing-2"),)),
        ))
        await coordinator.async_refresh_inventory(force=True)
        api.devices[1] = original
        api.gardens = _garden_inventory()
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator._mqtt_client is mqtt
        await mqtt.emit(get_topic, json.dumps({
            "version": 70, "clientToken": json.loads(mqtt.published[-1][1])["clientToken"],
            "state": {"reported": reported},
        }).encode())
        assert coordinator.manual_restore_allowed("device-1", "light")

        spectrum = VivosunSpectrumSelect(coordinator, "device-1")
        assert spectrum.current_option == "Vegetative"
        coordinator.manual_preferences = ManualPreferences(hass, "reacquired-light", True)
        await coordinator.async_publish_light_level(80, device_id="device-1", remember_selection=True)
        command = json.loads(mqtt.published[-1][1])
        desired = {"light": {"mode": 0, "manu": {"lv": 80}}}
        assert command["state"]["desired"] == desired
        await coordinator._async_request_shadow_refresh("device-1")
        read = {
            "version": read_version, "clientToken": json.loads(mqtt.published[-1][1])["clientToken"],
            "state": {"reported": reported, "desired": desired},
        }
        ack = {"version": 71, "clientToken": command["clientToken"], "state": {"desired": desired}}
        if ack_first:
            await mqtt.emit(ack_topic, json.dumps(ack).encode())
            await mqtt.emit(get_topic, json.dumps(read).encode())
        else:
            await mqtt.emit(get_topic, json.dumps(read).encode())
            if read_version > 71:
                await mqtt.emit(ack_topic, json.dumps({
                    **ack, "clientToken": "foreign-command",
                }).encode())
                await mqtt.emit(ack_topic, json.dumps({
                    **ack, "state": {"desired": {"light": {"manu": {"lv": 81}}}},
                }).encode())
                await mqtt.emit(TOPIC_SHADOW_UPDATE_ACCEPTED.format(thing="thing-2"), json.dumps(ack).encode())
                assert coordinator._pending_fields[("device-1", "light", "level")].accepted_version is None
                assert coordinator.remembered_manual_selection("device-1", "light") is None
                ack = {**ack, "state": {"desired": desired, "reported": {
                    "light": {"mode": 1, "inPlan": 1, "lv": 90, "spec": 100},
                }}}
            await mqtt.emit(ack_topic, json.dumps(ack).encode())

        pending = coordinator._pending_fields[("device-1", "light", "level")]
        assert pending.accepted_version == 71
        assert coordinator.remembered_manual_selection("device-1", "light") == 80
        assert coordinator._shadow_states["device-1"]["light"]["level"] == 50
        assert coordinator.manual_restore_allowed("device-1", "light")
        assert spectrum.current_option == "Vegetative"
        assert coordinator._shadow_versions["thing-1"] == read_version
    finally:
        await coordinator.async_shutdown()


async def test_legacy_camera_client_id_stays_lan_only(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    parser = VivosunApiClient(object())
    device = parser._parse_device_entry({
        "deviceId": "synthetic-camera", "name": "Tent 1", "clientId": "camera-thing",
        "topicPrefix": "synthetic/cam", "scene": {"sceneId": 12},
    }, category_key="CAMERA", index=0)
    assert device is not None
    api = _GardenApiStub()
    api.devices = [device]
    api.capture_devices_override = parser.capture_devices
    api.gardens = GardenInventory(())
    coordinator, aws = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        assert coordinator.camera_devices == [device]
        assert coordinator.devices == []
        assert not _MqttStub.instances
        assert "get_aws_identity" not in api.calls
        assert not aws.calls
        assert api.capture_devices == []
        assert device.mqtt_route is None
    finally:
        await coordinator.async_shutdown()


async def test_thing_replacement_uses_independent_versions_and_retains_previous_boundary(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    original = api.devices[1]
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    try:
        await _start_gardens(coordinator)
        mqtt = _MqttStub.instances[0]

        async def report(thing: str, version: int, mode: int, suffix: str = "get/accepted") -> None:
            await mqtt.emit(f"$aws/things/{thing}/shadow/{suffix}", json.dumps({
                "version": version, "state": {"reported": {"light": {"mode": mode, "inPlan": mode}}},
            }).encode())

        await report("thing-1", 900, 1)
        assert not coordinator.manual_restore_allowed("device-1", "light")
        api.devices[1] = replace(original, mqtt_route=MqttRoute("replacement", "topic/replacement"))
        api.gardens = GardenInventory((
            Garden(66078, 600, "First", "UTC", (GardenMember("device-1", "replacement"),)),
            Garden(66079, 600, "Second", "UTC", (GardenMember("device-2", "thing-2"),)),
        ))
        await coordinator.async_refresh_inventory(force=True)
        await report("replacement", 1, 0)
        assert coordinator.manual_restore_allowed("device-1", "light")
        api.devices[1] = original
        api.gardens = _garden_inventory()
        await coordinator.async_refresh_inventory(force=True)
        assert coordinator._mqtt_client is mqtt
        assert not coordinator.manual_restore_allowed("device-1", "light")
        await report("thing-1", 899, 0)
        assert not coordinator.manual_restore_allowed("device-1", "light")
        await report("thing-1", 901, 0)
        assert not coordinator.manual_restore_allowed("device-1", "light")
        await report("thing-1", 901, 0, "update/accepted")
        assert coordinator.manual_restore_allowed("device-1", "light")
    finally:
        await coordinator.async_shutdown()
