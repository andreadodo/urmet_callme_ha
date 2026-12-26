from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.util import dt as dt_util

from .entity import CallMeEntity, add_per_module


async def async_setup_entry(hass, entry, async_add_entities):
    add_per_module(entry, async_add_entities,
                   lambda client, mac: [LastMissedCall(client, mac, "last_missed_call")])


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
