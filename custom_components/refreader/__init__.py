"""Expose the private Refreader app through Home Assistant authentication."""
from aiohttp import ClientError, web
from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN, bridge_url


class SyncView(HomeAssistantView):
    url = "/api/refreader/v1/{op}"
    name = "api:refreader:sync"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    async def post(self, request, op):
        hass = self.hass
        entry = hass.data.get(DOMAIN)
        if not entry:
            raise web.HTTPServiceUnavailable()
        if op not in {"hello","stat","upload","download","push","pull"}:
            raise web.HTTPNotFound()
        payload = await request.json()
        body = {"user": request["hass_user"].id, "op": op, "payload": payload}
        try:
            async with async_get_clientsession(hass).post(
                bridge_url(entry.data), json=body,
                headers={"Authorization":"Bearer " + entry.data["bridge_token"]},
                timeout=90, allow_redirects=False,
            ) as response:
                return web.Response(status=response.status,body=await response.read(),content_type="application/json")
        except (TimeoutError,ClientError):
            raise web.HTTPServiceUnavailable() from None


async def async_setup(hass, config):
    hass.http.register_view(SyncView(hass))
    return True


async def async_setup_entry(hass, entry):
    hass.data[DOMAIN] = entry
    return True


async def async_unload_entry(hass, entry):
    hass.data.pop(DOMAIN,None)
    return True
