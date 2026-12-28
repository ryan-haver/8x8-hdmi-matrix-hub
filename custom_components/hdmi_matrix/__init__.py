"""The HDMI Matrix integration: an OREI HDMI matrix through the hub's REST API."""

from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import HubClient, HubError
from .config_flow import async_migrate_registry, is_mac, stored_api_key
from .const import CONF_API_KEY, CONF_IP_ADDRESS, CONF_PORT, DOMAIN, LOGGER, PLATFORMS
from .coordinator import HdmiMatrixConfigEntry, HdmiMatrixCoordinator, HdmiMatrixRuntimeData
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services once, whatever the number of entries (HA-06)."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HdmiMatrixConfigEntry) -> bool:
    """Connect to the hub, fetch the first state, and set up the platforms."""
    _async_adopt_options_api_key(hass, entry)
    client = HubClient(
        async_get_clientsession(hass), entry.data[CONF_IP_ADDRESS], entry.data[CONF_PORT],
        entry.data.get(CONF_API_KEY),
    )

    device: dict = {}
    try:
        device = await client.device()
    except HubError as err:  # the matrix may be offline; firmware and MAC are optional
        LOGGER.debug("No device information from the hub yet: %s", err)
    await _async_migrate_unique_id(hass, entry, device.get("mac_address"))

    coordinator = HdmiMatrixCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = HdmiMatrixRuntimeData(client=client, coordinator=coordinator, device=device)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Entity names include the hub's input/output/preset names: reload when they change.
    # The same when a shared scene or its matrix is new, renamed or deleted.
    names = (coordinator.data.names(), coordinator.data.shared_names())

    @callback
    def _names_changed() -> None:
        if coordinator.last_update_success and (coordinator.data.names(), coordinator.data.shared_names()) != names:
            LOGGER.debug("Names changed on the hub; reloading %s", entry.title)
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(coordinator.async_add_listener(_names_changed))
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


@callback
def _async_adopt_options_api_key(hass: HomeAssistant, entry: HdmiMatrixConfigEntry) -> None:
    """Move an API key that earlier versions kept in the options into ``entry.data``.

    The options copy took precedence over ``entry.data`` and was never updated
    by Reconfigure, so a key entered there had no effect. It was the key in
    use, so it is the one kept; an empty one meant "no key". Also removes an
    empty or whitespace-only ``api_key`` left in ``entry.data`` by earlier
    versions. Runs before the update listener is registered, so it does not
    reload the entry.
    """
    api_key = stored_api_key(entry)
    data = {key: value for key, value in entry.data.items() if key != CONF_API_KEY}
    if api_key is not None:
        data[CONF_API_KEY] = api_key
    options = {key: value for key, value in entry.options.items() if key != CONF_API_KEY}
    if data == dict(entry.data) and options == dict(entry.options):
        return
    hass.config_entries.async_update_entry(entry, data=data, options=options)


async def async_unload_entry(hass: HomeAssistant, entry: HdmiMatrixConfigEntry) -> bool:
    """Unload the platforms (the services stay: they belong to the integration)."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_options_updated(hass: HomeAssistant, entry: HdmiMatrixConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_migrate_unique_id(hass: HomeAssistant, entry: HdmiMatrixConfigEntry, mac: str | None) -> None:
    """Adopt a discovered MAC and repair entries moved by older versions."""
    old = entry.unique_id
    if not old or is_mac(old):
        return
    host, port = entry.data[CONF_IP_ADDRESS], entry.data[CONF_PORT]
    new = dr.format_mac(mac) if mac else f"{host}:{port}"
    if old == new or (not mac and old == host):
        return
    if any(e.unique_id == new for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id):
        LOGGER.warning("Another entry already uses matrix %s; keeping %s for %s", new, old, entry.title)
        return

    await async_migrate_registry(hass, entry, old, new)
    hass.config_entries.async_update_entry(entry, unique_id=new)
    LOGGER.info("Matrix %s is now identified by %s", old, new)
