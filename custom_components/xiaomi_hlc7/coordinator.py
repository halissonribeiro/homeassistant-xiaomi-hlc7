"""Per-camera runtime: miIO property polling + P2P streamer + RTSP server."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_PASS_TOKEN, DEFAULT_SCAN_INTERVAL_S, DOMAIN, POLLED_PROPERTIES
from .miio import MiioClient, MiioError
from .rtsp import RtspServer
from .streamer import CameraStreamer
from .xiaomi_cloud import XiaomiCloud

_LOGGER = logging.getLogger(__name__)

Props = dict[tuple[int, int], Any]


@dataclass
class CameraInfo:
    did: str
    name: str
    model: str
    host: str
    token: str
    mac: str | None = None


class Hlc7Coordinator(DataUpdateCoordinator[Props]):
    """One camera: controls over local miIO, media over local P2P."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        info: CameraInfo,
        cloud: XiaomiCloud,
        cloud_lock: threading.Lock,
        region: str,
        quality: int,
        keep_alive: bool = False,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{info.did}",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL_S),
        )
        self.info = info
        self.client = MiioClient(info.host, info.token)
        self.streamer = CameraStreamer(
            cloud,
            cloud_lock,
            region,
            info.did,
            info.host,
            quality,
            keep_alive=keep_alive,
            on_auth_failed=self._auth_failed_from_thread,
            on_pass_token=self._pass_token_from_thread,
        )
        self.rtsp = RtspServer(self.streamer)
        self.lan_url: str | None = None  # set when the LAN RTSP option is on

    async def async_start(self) -> None:
        await self.rtsp.start()
        if self.streamer.keep_alive:
            self.streamer.start()

    # Called from the streamer thread.
    def _auth_failed_from_thread(self, reason: str) -> None:
        self.hass.loop.call_soon_threadsafe(self._start_reauth, reason)

    def _start_reauth(self, reason: str) -> None:
        _LOGGER.warning("Xiaomi login expired (%s): starting reauthentication", reason)
        self.config_entry.async_start_reauth(self.hass)

    def _pass_token_from_thread(self, pass_token: str) -> None:
        self.hass.loop.call_soon_threadsafe(self._save_pass_token, pass_token)

    def _save_pass_token(self, pass_token: str) -> None:
        entry = self.config_entry
        if entry.data.get(CONF_PASS_TOKEN) != pass_token:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_PASS_TOKEN: pass_token}
            )

    async def async_stop(self) -> None:
        await self.rtsp.stop()
        await self.hass.async_add_executor_job(self.streamer.shutdown)

    async def _async_update_data(self) -> Props:
        try:
            return await self.client.get_properties(POLLED_PROPERTIES)
        except MiioError as err:
            raise UpdateFailed(f"miIO: {err}") from err

    async def async_set(self, prop: tuple[int, int], value: Any) -> None:
        try:
            await self.client.set_property(prop[0], prop[1], value)
        except MiioError as err:
            raise HomeAssistantError(f"Câmera não aceitou o comando: {err}") from err
        if self.data is not None:
            self.data[prop] = value
            self.async_update_listeners()

    async def async_action(self, action: tuple[int, int]) -> None:
        try:
            await self.client.action(*action)
        except MiioError as err:
            raise HomeAssistantError(f"Ação falhou: {err}") from err


@dataclass
class Hlc7Data:
    cloud: XiaomiCloud
    cameras: dict[str, Hlc7Coordinator] = field(default_factory=dict)
    lan_rtsp: RtspServer | None = None
    lan_host: str | None = None
    # Options the entry was set up with: a data-only update (new passToken)
    # must not reload the integration and drop the live streams.
    options: dict[str, Any] = field(default_factory=dict)
