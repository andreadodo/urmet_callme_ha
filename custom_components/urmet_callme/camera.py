import asyncio
import logging
import time

from homeassistant.components.camera import Camera

from .entity import CallMeEntity, add_per_module
from .lib.sip import SipError

_LOGGER = logging.getLogger(__name__)
# ogni fotogramma è una vera chiamata al modulo: mai più di una al minuto
MIN_INTERVAL = 60


async def async_setup_entry(hass, entry, async_add_entities):
    add_per_module(entry, async_add_entities,
                   lambda client, mac: [CallMeCamera(client, mac)])


class CallMeCamera(CallMeEntity, Camera):
    """Fermo immagine su richiesta. Disabilitata di default."""

    _attr_entity_registry_enabled_default = False

    def __init__(self, client, mac):
        Camera.__init__(self)
        CallMeEntity.__init__(self, client, mac, "camera")
        self._image: bytes | None = None
        self._last = 0.0
        self._fetch = asyncio.Lock()

    async def async_camera_image(self, width=None, height=None):
        async with self._fetch:
            if time.monotonic() - self._last < MIN_INTERVAL:
                return self._image
            try:
                if image := await self.client.snapshot(self.mac):
                    self._image = image
                    self._last = time.monotonic()
            except (SipError, OSError, asyncio.TimeoutError) as err:
                self._last = time.monotonic()
                _LOGGER.warning("Fermo immagine non riuscito: %s", err)
            return self._image
