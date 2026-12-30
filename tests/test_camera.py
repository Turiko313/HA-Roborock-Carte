"""Exercise the camera with no Home Assistant instance or Xiaomi account."""

import asyncio
import gzip
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "roborock_miot_map"
URL = "https://maps.invalid/file?signature=fake-signature"
MAP = gzip.compress(b"rr" + bytes(18))
CONFIG = {
    "camera_entity": "camera.test",
    "status_entity": "sensor.test",
    "vacuum_entity": "vacuum.test",
}


def load_camera():
    """Replace only the dependencies during import. Test the real camera module."""
    modules = {}

    def stub(name, **attrs):
        module = modules.setdefault(name, ModuleType(name))
        module.__dict__.update(attrs)
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(stub(parent), child, module)
        return module

    stub("voluptuous", Optional=lambda key, **kw: key)
    stub("homeassistant.helpers.config_validation", entity_id=str)
    stub("homeassistant.components.camera", Camera=object, PLATFORM_SCHEMA=Mock())
    stub("homeassistant.helpers.aiohttp_client", async_get_clientsession=MagicMock())
    stub("homeassistant.helpers.event", async_call_later=Mock(), async_track_state_change_event=Mock())
    stub("homeassistant.util", dt=Mock())
    decoder = "custom_components.xiaomi_cloud_map_extractor"
    stub(decoder + ".camera", DEFAULT_SIZES={}, DEFAULT_TRIMS={}, CONF_AVAILABLE_DRAWABLES=[])
    stub(decoder + ".xiaomi.map_data_parser", MapDataParserXiaomi=Mock())
    spec = importlib.util.spec_from_file_location("test_map_platform", COMPONENT / "camera.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


class MapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = load_camera()
        self.sleep = AsyncMock()
        self.module.asyncio = SimpleNamespace(sleep=self.sleep, timeout=asyncio.timeout)
        self.schedule = self.module.async_call_later
        self.schedule.side_effect = lambda *args: Mock()
        self.camera = self.module.RoborockMap(CONFIG)
        self.hass = self.camera.hass = Mock()
        self.hass.states.get.return_value = SimpleNamespace(state="cleaning")
        self.hass.states.is_state.side_effect = lambda entity, state: state == "cleaning"
        self.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, raw: fn(raw))
        self.service = self.hass.services.async_call = AsyncMock(side_effect=self.reply)
        self.get = self.module.async_get_clientsession.return_value.get
        self.response = MagicMock()
        self.get.return_value.__aenter__.return_value = self.response
        self.response.status = 200
        self.response.content.iter_chunked.return_value.__aiter__.return_value = [MAP[:3], MAP[3:]]
        self.parser = self.module.MapDataParserXiaomi.parse
        self.data = self.parser.return_value
        self.data.image.is_empty = False
        self.data.image.data.size = (16, 8)
        self.data.image.data.save.side_effect = lambda stream, format: stream.write(b"fake-" + format.encode())
        self.data.calibration.return_value = [1, 2, 3]
        self.data.rooms = {1: "A", 2: "B"}
        self.data.vacuum_room = 1
        self.data.blocks = [2, 77]
        self.data.path = None

    @staticmethod
    def reply(domain, service, data, **kwargs):
        if service == "send_command":
            return {"result": ["fake-map"]}
        if service == "request_xiaomi_api":
            return {"result": {"url": URL}}
        raise AssertionError("Unexpected service")

    async def refresh(self):
        # Simulate the pending callback having fired.
        self.camera._cancel = None
        await self.camera.async_update()
        return self.camera.extra_state_attributes["map_status"]

    def test_metadata(self):
        manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], COMPONENT.name)
        self.assertRegex(manifest["version"], r"^\d+\.\d+\.\d+$")
        self.assertIn("xiaomi_miot", manifest["after_dependencies"])
        self.assertIn("homeassistant", json.loads((ROOT / "hacs.json").read_text(encoding="utf-8")))

    async def test_only_read_commands_and_calibrated_map(self):
        self.assertEqual(await self.refresh(), "ok")
        self.assertEqual(self.camera.camera_image(), b"fake-PNG")
        attrs = self.camera.extra_state_attributes
        self.assertEqual(attrs["map_size"], [16, 8])
        self.assertEqual(attrs["calibration_points"], [1, 2, 3])
        self.assertEqual(attrs["vacuum_room"], 1)
        self.assertEqual(attrs["selected_rooms"], [2])
        self.assertEqual(self.schedule.call_args.args[1], 30)
        self.get.assert_called_once_with(URL, allow_redirects=False)
        self.assertEqual(self.service.await_args_list, [
            call("xiaomi_miot", "send_command",
                 {"entity_id": "vacuum.test", "method": "get_map_v1", "params": []},
                 blocking=True, return_response=True),
            call("xiaomi_miot", "request_xiaomi_api",
                 {"entity_id": "vacuum.test", "api": "/home/getmapfileurl", "method": "POST",
                  "crypt": True, "data": {"obj_name": "fake-map"}},
                 blocking=True, return_response=True),
        ])

    async def test_reject_insecure_url_before_download(self):
        self.service.side_effect = [{"result": ["fake-map"]}, {"result": {"url": "http://maps.invalid"}}]
        self.assertEqual(await self.refresh(), "cloud")
        self.get.assert_not_called()
        self.assertIsNone(self.camera.camera_image())

    async def test_redirect_and_outage_keep_last_map_then_recover(self):
        self.assertEqual(await self.refresh(), "ok")
        for code in (302, 503):
            self.response.status = code
            self.assertEqual(await self.refresh(), "download")
            self.assertEqual(self.camera.camera_image(), b"fake-PNG")
            self.assertEqual(self.schedule.call_args.args[1], 120)
        self.response.status = 200
        self.hass.states.is_state.side_effect = lambda entity, state: state == "docked"
        self.assertEqual(await self.refresh(), "ok")
        self.assertEqual(self.schedule.call_args.args[1], 3600)

    async def test_download_errors_do_not_log_the_signed_url(self):
        self.get.side_effect = TimeoutError(URL)
        with self.assertLogs(self.module._LOGGER, "WARNING") as logs:
            self.assertEqual(await self.refresh(), "download")
        self.assertNotIn("fake-signature", str(logs.output))
        self.assertNotIn("fake-signature", str(self.camera.extra_state_attributes))

    async def test_reject_oversized_download_across_chunks(self):
        self.response.content.iter_chunked.return_value.__aiter__.return_value = [bytes(65536)] * 32 + [b"x"]
        self.assertEqual(await self.refresh(), "download")
        self.hass.async_add_executor_job.assert_not_awaited()

    def test_reject_invalid_or_oversized_payload_before_parsing(self):
        for body in (b"not gzip", gzip.compress(b"rr"), gzip.compress(bytes(20)),
                     gzip.compress(b"rr" + bytes(8388607))):
            with self.assertRaises((OSError, ValueError)):
                self.module._render(body)
        self.parser.assert_not_called()

    async def test_missing_calibration_does_not_replace_valid_image(self):
        self.assertEqual(await self.refresh(), "ok")
        self.data.calibration.return_value = []
        self.assertEqual(await self.refresh(), "render")
        self.assertEqual(self.camera.camera_image(), b"fake-PNG")
        self.assertEqual(self.camera.extra_state_attributes["calibration_points"], [1, 2, 3])

    async def test_retry_limit_before_recovery(self):
        self.service.side_effect = None
        self.service.return_value = {"result": ["retry"]}
        self.assertEqual(await self.refresh(), "robot")
        self.assertEqual(self.sleep.await_args_list, [call(0), call(2), call(4), call(6)])
        self.assertEqual(self.service.await_count, 4)
        self.get.assert_not_called()
        self.service.side_effect = self.reply
        self.assertEqual(await self.refresh(), "ok")

    async def test_missing_miot_service(self):
        self.hass.services.has_service.return_value = False
        await self.camera.async_update()
        self.assertEqual(self.schedule.call_args.args[1], 60)
        self.service.assert_not_awaited()

    async def test_concurrent_refresh_is_coalesced(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def hold(*args, **kwargs):
            started.set()
            await release.wait()
            return self.reply(*args, **kwargs)

        self.service.side_effect = hold
        async with asyncio.timeout(3):
            first = asyncio.create_task(self.camera.async_update())
            try:
                await started.wait()
                await self.camera.async_update()
                self.assertEqual(self.service.await_count, 1)
            finally:
                release.set()
                await first
        self.get.assert_called_once()

    async def test_repeated_state_changes_replace_timer(self):
        self.camera._schedule(12)
        for state in ("unknown", "unavailable", "docked"):
            await self.camera._changed(SimpleNamespace(data={
                "old_state": SimpleNamespace(state="docked"),
                "new_state": SimpleNamespace(state=state),
            }))
        self.assertEqual(self.schedule.call_count, 1)
        for _ in range(10):
            previous = self.camera._cancel
            await self.camera._changed(SimpleNamespace(data={
                "old_state": SimpleNamespace(state="docked"),
                "new_state": SimpleNamespace(state="cleaning"),
            }))
            previous.assert_called_once_with()
            self.assertEqual(self.schedule.call_args.args[1], 10)
