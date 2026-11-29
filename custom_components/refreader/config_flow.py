import re
from aiohttp import ClientError

try:
    import voluptuous as vol
except ImportError:
    import probatio as vol
from homeassistant import config_entries
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .const import DOMAIN, HOSTS, LOCAL, REPOSITORY, bridge_url


class RefreaderFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        return await self._form("user", user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._form(
            "reconfigure", user_input, self._get_reconfigure_entry()
        )

    async def _form(self, step, user_input, entry=None):
        old = entry.data if entry else {}
        target = old.get("installation", LOCAL if entry else REPOSITORY)
        errors = {}
        if user_input is not None:
            target = user_input["installation"]
            token = user_input.get("bridge_token") or old.get("bridge_token", "")
            data = {"installation": target, "bridge_token": token}
            if target not in HOSTS or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
                errors["base"] = "invalid_auth"
            else:
                try:
                    async with async_get_clientsession(self.hass).post(
                        bridge_url(data),
                        json={"user": "bridge-check", "op": "hello", "payload": {}},
                        headers={"Authorization": "Bearer " + token},
                        timeout=10,
                        allow_redirects=False,
                    ) as response:
                        if response.status == 403:
                            errors["base"] = "invalid_auth"
                        elif response.status != 200 or not (await response.json()).get(
                            "server"
                        ):
                            errors["base"] = "cannot_connect"
                except (TimeoutError, ClientError, ValueError):
                    errors["base"] = "cannot_connect"
                if not errors:
                    if entry:
                        return self.async_update_reload_and_abort(
                            entry, data_updates=data
                        )
                    return self.async_create_entry(
                        title="Refreader library sync", data=data
                    )
        token_field = (
            vol.Optional("bridge_token") if entry else vol.Required("bridge_token")
        )
        return self.async_show_form(
            step_id=step,
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("installation", default=target): vol.In(list(HOSTS)),
                    token_field: selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    ),
                }
            ),
        )
