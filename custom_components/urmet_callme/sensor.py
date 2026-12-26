from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.util import dt as dt_util

from .entity import CallMeEntity, add_per_module
from .lib.client import MAIN


async def async_setup_entry(hass, entry, async_add_entities):
    add_per_module(entry, async_add_entities, lambda client, mac: [
        LastMissedCall(client, mac, "last_missed_call"), ViewState(client, mac, "view_state")])


class ViewState(CallMeEntity, SensorEntity):
    """Quale posto esterno è inquadrato."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["off", "main", "stairs", "caller"]

    @property
    def native_value(self):
        call = self.client.call
        if not call or call.mac != self.mac:
            return "off"
        if call.panel is None:
            return "caller"
        return "main" if call.panel == MAIN else "stairs"


class LastMissedCall(CallMeEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        calls = self.client.modules[self.mac].missed_calls
        if not calls:
            return None
        try:
            value = datetime.strptime(calls[0], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        return value.replace(tzinfo=dt_util.get_default_time_zone())
