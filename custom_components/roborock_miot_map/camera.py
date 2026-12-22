"""On-demand Roborock map via the existing Xiaomi Miot session."""
import asyncio
import voluptuous as vol
import homeassistant.helpers.config_validation as cv
import gzip
import io
import logging
from urllib.parse import urlsplit

from homeassistant.components.camera import Camera, PLATFORM_SCHEMA
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from custom_components.xiaomi_cloud_map_extractor.camera import (
    DEFAULT_SIZES, DEFAULT_TRIMS, CONF_AVAILABLE_DRAWABLES,
)
from custom_components.xiaomi_cloud_map_extractor.xiaomi.map_data_parser import MapDataParserXiaomi

_LOGGER = logging.getLogger(__name__)
PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend({
    vol.Optional("vacuum_entity", default="vacuum.roborock_s5_max_robot_cleaner"): cv.entity_id,
    vol.Optional("status_entity", default="sensor.aspirateur_robot_cleaner_status"): cv.entity_id,
    vol.Optional("camera_entity", default="camera.xiaomi_cloud_map_extractor"): cv.entity_id,
})


def _render(body):
    with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
        raw = gz.read(8388609)
    if len(raw) > 8388608 or len(raw) < 20 or raw[:2] != b"rr":
        raise ValueError("Invalid map")
    data = MapDataParserXiaomi.parse(
        raw, {}, list(CONF_AVAILABLE_DRAWABLES[1:]), [], dict(DEFAULT_SIZES, mop_path_width=6),
        {"scale": 3, "rotate": 0, "trim": dict(DEFAULT_TRIMS)},
    )
    if data.image.is_empty or not data.calibration():
        raise ValueError("Empty map")
    image = io.BytesIO()
    data.image.data.save(image, format="PNG")
    rooms = data.rooms or {}
    current = data.vacuum_room if data.vacuum_room in rooms else None
    selected = [n for n in (data.blocks or []) if n in rooms]
    try:
        # Estimate rooms already worked in from the current run's path, ignoring short transits.
        worked = []
        if len(selected) > 1 and data.path:
            parser = MapDataParserXiaomi
            offset = parser.get_int16(raw, 2)
            while 0 < offset <= len(raw) - 8:
                header = parser.get_int16(raw, offset + 2)
                length = parser.get_int32(raw, offset + 4)
                if header < 8 or length < 0:
                    break
                if parser.get_int16(raw, offset) == parser.IMAGE:
                    distance = dict.fromkeys(selected, 0)
                    for line in data.path.path:
                        prev = last = None
                        for point in line:
                            room = parser.get_current_vacuum_room(offset, raw, point)
                            if room in distance and room == last:
                                step = ((point.x-prev.x)**2 + (point.y-prev.y)**2)**0.5
                                if step < 1500:
                                    distance[room] += step
                            prev, last = point, room
                    worked = [n for n, mm in distance.items() if mm >= 9000]
                    break
                offset += header + length
    except (IndexError, TypeError, AttributeError, ValueError):
        worked = None
    return image.getvalue(), data.calibration(), data.image.data.size, current, selected, worked


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    async_add_entities([RoborockMap(config)])


class RoborockMap(Camera):
    _attr_name = "Xiaomi Cloud Map Extractor"
    _attr_should_poll = False
    _attr_brand = "Roborock"
    _attr_model = "S5 Max"

    def __init__(self, config):
        super().__init__()
        self.content_type = "image/png"
        self.entity_id = config["camera_entity"]
        self._robot = config["vacuum_entity"]
        self._status = config["status_entity"]
        self._data = None
        self._details = {}
        self._cancel = None
        self._busy = False

    @property
    def extra_state_attributes(self):
        return dict(self._details)

    def camera_image(self, width=None, height=None):
        return self._data

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_track_state_change_event(self.hass, [self._robot, self._status], self._changed))
        self._schedule(12)

    async def async_will_remove_from_hass(self):
        if self._cancel:
            self._cancel()
        await super().async_will_remove_from_hass()

    def _schedule(self, seconds):
        if self._cancel:
            self._cancel()
        self._cancel = async_call_later(self.hass, seconds, self._refresh)

    async def _refresh(self, now):
        self._cancel = None
        await self.async_update_ha_state(True)

    async def _changed(self, event):
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        if new and (not old or old.state != new.state) and new.state not in ("unknown", "unavailable"):
            self._schedule(10)

    async def _call(self, service, **args):
        return await self.hass.services.async_call(
            "xiaomi_miot", service, {"entity_id": self._robot, **args},
            blocking=True, return_response=True,
        )

    async def async_update(self):
        if self._busy:
            return
        if not self.hass.services.has_service("xiaomi_miot", "send_command") or self.hass.states.get(self._robot) is None:
            self._schedule(60)
            return
        self._busy = True
        stage = "robot"
        try:
            async with asyncio.timeout(35):
                for delay in (0, 2, 4, 6):
                    await asyncio.sleep(delay)
                    reply = await self._call("send_command", method="get_map_v1", params=[])
                    name = reply["result"][0]
                    if isinstance(name, str) and name and name != "retry":
                        break
                else:
                    raise TimeoutError()
                stage = "cloud"
                reply = await self._call("request_xiaomi_api", api="/home/getmapfileurl",
                                         method="POST", crypt=True, data={"obj_name": name})
                url = reply["result"]["url"]
                if urlsplit(url).scheme != "https":
                    raise ValueError()
                stage = "download"
                async with async_get_clientsession(self.hass).get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        raise ValueError()
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        body.extend(chunk)
                        if len(body) > 2097152:
                            raise ValueError()
                stage = "render"
                image, points, size, current, selected, worked = await self.hass.async_add_executor_job(_render, bytes(body))
                self._data = image
                self._details = {"vacuum_room": current, "selected_rooms": selected, "worked_rooms": worked,
                                 "calibration_points": points, "map_size": list(size),
                                 "map_updated": dt_util.utcnow().isoformat(), "map_status": "ok"}
        except Exception as err:
            self._details["map_status"] = stage
            _LOGGER.warning("Roborock map unavailable at %s (%s)", stage, type(err).__name__)
        finally:
            self._busy = False
            if not self._cancel:
                status = self.hass.states.get(self._status)
                running = self.hass.states.is_state(self._robot, "cleaning") or (
                    status and status.state.endswith(("sweeping", "cleaning"))
                )
                self._schedule(3600 if self.hass.states.is_state(self._robot, "docked") and self._details.get("map_status") == "ok" else
                               30 if running and self._details.get("map_status") == "ok" else 120)
