"""Urmet CallMe (modulo di inoltro chiamata 1083/58A)."""
from __future__ import annotations

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.util.ssl import get_default_context

from .const import (CONF_DOMAIN, CONF_HA1, CONF_INSTANCE, CONF_MODULES, CONF_USERNAME,
                    EVENT_RING)
from .lib.client import CallMeClient
from .lib.sip import AuthError, SipClient, SipError

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.CAMERA, Platform.EVENT,
             Platform.SENSOR]

CallMeConfigEntry = ConfigEntry


async def async_setup_entry(hass: HomeAssistant, entry: CallMeConfigEntry) -> bool:
    sip = SipClient(entry.data[CONF_USERNAME], entry.data[CONF_HA1],
                    domain=entry.data[CONF_DOMAIN], ssl_context=get_default_context(),
                    instance_id=entry.data[CONF_INSTANCE])
    client = CallMeClient(sip, entry.data[CONF_MODULES], get_ffmpeg_manager(hass).binary)
    try:
        await client.start()
    except AuthError as err:
        await client.stop()
        raise ConfigEntryAuthFailed(str(err)) from err
    except SipError as err:
        await client.stop()
        raise ConfigEntryNotReady(str(err)) from err

    @callback
    def on_event(event: str, mac: str | None, data: dict) -> None:
        if event == "ring":
            hass.bus.async_fire(EVENT_RING, {"mac": mac, "name": client.modules[mac].name
                                             if mac in client.modules else mac})

    entry.async_on_unload(client.add_listener(on_event))
    entry.runtime_data = client
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    client.start_periodic_refresh()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: CallMeConfigEntry) -> bool:
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.stop()
    return unloaded
