from __future__ import annotations

import asyncio
import logging
import uuid

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (NumberSelector, NumberSelectorConfig, TextSelector,
                                            TextSelectorConfig, TextSelectorType)
from homeassistant.util.ssl import get_default_context

from .const import (CONF_DOMAIN, CONF_EMAIL, CONF_EXTRA_MACS, CONF_HA1, CONF_INSTANCE,
                    CONF_MODULES, CONF_PASSWORD, CONF_SWITCH_DELAY, CONF_USERNAME, DEFAULT_DOMAIN,
                    DOMAIN)
from .lib.client import SWITCH_DELAY, CallMeClient, normalize_mac
from .lib.cloud import CloudError, fetch_sip_account
from .lib.sip import AuthError, SipClient, SipError, make_ha1

_LOGGER = logging.getLogger(__name__)
SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class CallMeConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self._data: dict = {}
        self._found: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return CallMeOptionsFlow()

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=["cloud", "manual"])

    async def async_step_reauth(self, entry_data):
        return await self.async_step_user()

    async def async_step_cloud(self, user_input=None):
        errors, detail = {}, {"detail": ""}
        if user_input:
            try:
                session = async_create_clientsession(self.hass,
                                                     cookie_jar=aiohttp.DummyCookieJar())
                user, password, realm = await fetch_sip_account(
                    session, user_input[CONF_EMAIL], user_input[CONF_PASSWORD])
                return await self._connect(user, make_ha1(user, realm, password), realm)
            except AuthError:
                errors["base"] = "invalid_auth"
            except CloudError as err:
                _LOGGER.warning("Cloud Urmet: %s", err)
                errors["base"] = "cloud"
                detail["detail"] = str(err)
            except (SipError, OSError, asyncio.TimeoutError, aiohttp.ClientError) as err:
                _LOGGER.warning("Connessione fallita: %s", err)
                errors["base"] = "cannot_connect"
        return self.async_show_form(step_id="cloud", errors=errors,
                                    description_placeholders=detail, data_schema=vol.Schema({
            vol.Required(CONF_EMAIL): str, vol.Required(CONF_PASSWORD): SECRET}))

    async def async_step_manual(self, user_input=None):
        errors = {}
        if user_input:
            user = user_input[CONF_USERNAME].strip()
            domain = user_input[CONF_DOMAIN].strip()
            ha1 = user_input.get(CONF_HA1, "").strip().lower()
            if not ha1 and user_input.get(CONF_PASSWORD):
                ha1 = make_ha1(user, domain, user_input[CONF_PASSWORD])
            try:
                if not ha1:
                    raise AuthError("manca password o HA1")
                return await self._connect(user, ha1, domain)
            except AuthError:
                errors["base"] = "invalid_auth"
            except (SipError, OSError, asyncio.TimeoutError) as err:
                _LOGGER.warning("Connessione fallita: %s", err)
                errors["base"] = "cannot_connect"
        return self.async_show_form(step_id="manual", errors=errors, data_schema=vol.Schema({
            vol.Required(CONF_USERNAME): str,
            vol.Optional(CONF_PASSWORD): SECRET,
            vol.Optional(CONF_HA1): SECRET,
            vol.Required(CONF_DOMAIN, default=DEFAULT_DOMAIN): str}))

    async def _connect(self, username: str, ha1: str, domain: str):
        await self.async_set_unique_id(username)
        if self.source != "reauth":
            self._abort_if_unique_id_configured()
        self._data = {CONF_USERNAME: username, CONF_HA1: ha1, CONF_DOMAIN: domain,
                      CONF_INSTANCE: str(uuid.uuid4())}
        client = CallMeClient(SipClient(username, ha1, domain=domain,
                                        ssl_context=get_default_context(),
                                        instance_id=self._data[CONF_INSTANCE]))
        try:
            await client.start()
            self._found = {m.mac: m.name for m in (await client.discover()).values()}
        finally:
            await client.stop()
        if self.source == "reauth":
            entry = self._get_reauth_entry()
            self._abort_if_unique_id_mismatch()
            return self.async_update_reload_and_abort(entry, data_updates={CONF_HA1: ha1})
        return await self.async_step_modules()

    async def async_step_modules(self, user_input=None):
        errors = {}
        if user_input is not None:
            modules = dict(self._found)
            try:
                for item in user_input.get(CONF_EXTRA_MACS, "").split(","):
                    if item.strip():
                        mac = normalize_mac(item)
                        modules.setdefault(mac, f"CallMe {mac[-8:]}")
            except ValueError:
                errors["base"] = "invalid_mac"
            if not errors and not modules:
                errors["base"] = "no_modules"
            if not errors:
                return self.async_create_entry(title="Urmet CallMe",
                                               data={**self._data, CONF_MODULES: modules})
        found = ", ".join(f"{n} ({m})" for m, n in self._found.items()) or "-"
        return self.async_show_form(
            step_id="modules", errors=errors, description_placeholders={"found": found},
            data_schema=vol.Schema({vol.Optional(CONF_EXTRA_MACS, default=""): str}))


class CallMeOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SWITCH_DELAY, SWITCH_DELAY)
        return self.async_show_form(step_id="init", data_schema=vol.Schema({
            vol.Required(CONF_SWITCH_DELAY, default=current): NumberSelector(
                NumberSelectorConfig(min=1, max=10, step=0.5, unit_of_measurement="s"))}))
