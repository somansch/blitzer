from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
import homeassistant.helpers.config_validation as cv

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    CONF_HAZARD_UPDATE_INTERVAL,
    CONF_KINDS,
    CONF_TRACKER,
    CONF_TRACKER_RADIUS,
    DEFAULT_TRACKER_RADIUS,
    SEARCH_MODE_TRACKER,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    CONF_ORS_DESTINATION,
    CONF_ORS_START,
    CONF_ORS_VIAS,
    CONF_ROUTE_DISTANCE,
    CONF_ROUTE_DURATION,
    CONF_ROUTE_SERVICE,
    CONF_SEARCH_MODE,
    CONF_WAYPOINTS,
    ROUTE_MODES,
    SEARCH_MODE_ROUTE_ORS,
    DOMAIN,
    KIND_DEFAULTS,
    SERVICE_REFRESH,
    SERVICE_REFRESH_CONTROLS,
    SERVICE_REFRESH_HAZARDS,
    ROUTE_SERVICE_TOMTOM,
    TOMTOM_TOTAL_OWNER,
)
from .api import APIConnectionError, route_view, traffic_box
from .route_match import traffic_along_route
from .bundle import (
    CARD_RESOURCE_PATHS,
    CARD_VERSION_DATA,
    async_install_blueprints,
    async_register_card,
)
from .lovelace_resource import async_unregister as async_unregister_resource
from .ors import async_forget_key
from .tomtom import async_get_usage
from .coordinator import (
    BlitzerdeAPIData,
    BlitzerdeCoordinator,
    hazard_key,
    hazard_reason,
    poi_id,
)

from homeassistant.const import (
    CONF_LOCATION,
    CONF_NAME,
    CONF_COUNT,
    CONF_TYPE,
    CONF_SELECTOR,
    CONF_CONDITION
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.GEO_LOCATION,
    # The two "counts as new for" windows, so they can be set where the
    # sensors they govern are listed rather than only inside the options
    # dialog. See number.py.
    Platform.NUMBER,
    # The reset for the two counters the sensor platform keeps. See button.py.
    Platform.BUTTON,
]

_REFRESH_SCHEMA = vol.Schema({vol.Required(ATTR_CONFIG_ENTRY_ID): str})

# Areas and routes are set up in the interface, and there has never been a
# way to write one in configuration.yaml. Saying so outright turns a
# "blitzer:" block there into a clear message rather than silence.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class RuntimeData:
    """Class to hold your data."""

    coordinator: DataUpdateCoordinator
    cancel_update_listener: Callable


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Put what the download brings with it in place, once for the domain.

    The dashboard card and the blueprint are part of the integration rather
    than two further things to install, so they are set up here - before the
    first area is, and whether or not one is ever added. See bundle.py.
    """
    await async_register_card(hass)
    await async_install_blueprints(hass)
    websocket_api.async_register_command(hass, websocket_route)
    websocket_api.async_register_command(hass, websocket_traffic)
    websocket_api.async_register_command(hass, websocket_card_version)
    # The actions belong to the domain, not to an entry that happens to be
    # up: registered with the first entry's setup, they did not exist while
    # the only entry was still retrying, and an automation got "action not
    # found" instead of "is not running right now".
    for service, handler in (
        (SERVICE_REFRESH_CONTROLS, _async_handle_refresh_controls),
        (SERVICE_REFRESH_HAZARDS, _async_handle_refresh_hazards),
        (SERVICE_REFRESH, _async_handle_refresh),
    ):
        hass.services.async_register(
            DOMAIN,
            service,
            handler,
            schema=_REFRESH_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    return True


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/card_version"})
@callback
def websocket_card_version(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """The version the card is served under right now - what the loader in
    an open page asks after Home Assistant has restarted, to fetch a newer
    card into that page without anyone reloading it."""
    connection.send_result(msg["id"], {"version": hass.data.get(CARD_VERSION_DATA) or 0})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "blitzer/traffic",
        vol.Required("config_entry_id"): str,
        vol.Required("south"): vol.Coerce(float),
        vol.Required("west"): vol.Coerce(float),
        vol.Required("north"): vol.Coerce(float),
        vol.Required("east"): vol.Coerce(float),
        vol.Required("zoom"): vol.Coerce(float),
        # The card's own refresh button: fetched again even if the cache
        # still holds the view.
        vol.Optional("force", default=False): bool,
    }
)
@websocket_api.async_response
async def websocket_traffic(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """The traffic flow in the view a card shows, for the card to colour its
    roads with - fetched on demand, never polled.

    Traffic is stale within minutes, and an entry polls once an hour: an
    hourly snapshot would be a still picture. So the card asks for its own
    view while it is on screen, and this fetches that one box through the
    entry's API client, where the request is counted with the entry's
    others and kept a short while against the next card asking for the same
    view. The box is snapped and the answer left as the endpoint sent it,
    with the box actually asked for, which the card needs to decode it.

    Answers with data set to null, and a reason, rather than an error when
    nothing can be fetched: the card keeps what it has drawn.
    """
    runtime = hass.data.get(DOMAIN, {}).get(msg["config_entry_id"])
    if runtime is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Not a Blitzer.de entry")
        return
    # On a route entry only the route's roads are kept, so only the route's
    # own box is worth asking for: the view cut down to it. A pop-up map
    # that shows the whole route at once is a view far larger than the
    # route itself, and used to be refused as too large.
    narrow = runtime.coordinator.traffic_filter()
    edges = (msg["south"], msg["west"], msg["north"], msg["east"])
    if narrow is not None:
        edges = route_view(edges, runtime.coordinator.waypoints)
        if edges is None:
            connection.send_result(msg["id"], {"data": None, "reason": "outside"})
            return
    box = traffic_box(*edges)
    if box is None:
        connection.send_result(msg["id"], {"data": None, "reason": "too_large"})
        return
    try:
        data, zoom, age = await runtime.coordinator.api.getTraffic(box, msg["zoom"], msg["force"])
    except APIConnectionError:
        connection.send_result(msg["id"], {"data": None, "reason": "unreachable"})
        return
    # On a route entry, only the route's own roads: the view's others are
    # not what that card is about. Geometry over hundreds of runs, so in
    # the executor like the route filter itself.
    if narrow is not None and data is not None:
        data = await hass.async_add_executor_job(traffic_along_route, data, box, narrow[0], narrow[1])
    if age == 0:
        # A request was sent: the entry's request counter has moved, and its
        # sensor should say so now rather than at the next poll.
        runtime.coordinator.async_update_listeners()
    connection.send_result(
        msg["id"],
        {
            "data": data,
            "box": list(box),
            "zoom": zoom,
            "age": age,
            # Cut down to a route: the card bridges holes in a road only
            # then. On an area the picture is never complete anyway.
            "along_route": narrow is not None,
        },
    )


@websocket_api.websocket_command(
    {"type": "blitzer/route", "config_entry_id": str}
)
@callback
def websocket_route(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """The line a route entry searches along, for the card.

    Both route modes: openrouteservice's route, or the straight lines between
    hand-placed waypoints - which is exactly what that entry searches, so it
    is what the card should show.

    Asked for rather than published as an attribute: attributes are written
    to the recorder with every state change, which for a sensor polling once
    a minute would store the same route again every minute. The card asks
    once when it draws its map.

    Answers with points set to null for every other kind of entry, so the
    card can ask about any area without first working out what it is - and
    with what that entry searches instead: the circle's centre and radius,
    or the tracker it follows and the radius around it, for the card to
    show the area while there is nothing reported in it.
    """
    entry = hass.config_entries.async_get_entry(msg["config_entry_id"])
    if entry is None or entry.domain != DOMAIN:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Not a Blitzer.de entry")
        return
    data = entry.data
    mode = data.get(CONF_SEARCH_MODE)
    waypoints = data.get(CONF_WAYPOINTS) or []
    # A live route is the coordinator's, not the entry's: the one the
    # traffic made fastest at the last poll, with its times.
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    coordinator = runtime.coordinator if runtime else None
    live = coordinator.live if coordinator and coordinator.live else None
    if live and coordinator.waypoints:
        waypoints = coordinator.waypoints
    if mode not in ROUTE_MODES or not waypoints:
        area = {"points": None, "mode": mode}
        if mode == SEARCH_MODE_TRACKER:
            area["tracker"] = data.get(CONF_TRACKER)
            area["radius"] = data.get(CONF_TRACKER_RADIUS, DEFAULT_TRACKER_RADIUS)
        else:
            location = data.get(CONF_LOCATION) or {}
            area["center"] = [location.get("latitude"), location.get("longitude")]
            area["radius"] = location.get("radius")
        connection.send_result(msg["id"], area)
        return

    def end(value):
        value = value or {}
        return {
            "latitude": value.get("latitude"),
            "longitude": value.get("longitude"),
            "label": value.get("label", ""),
        }

    # A waypoint route has no named ends: its first and last points are them.
    ors = mode == SEARCH_MODE_ROUTE_ORS
    connection.send_result(
        msg["id"],
        {
            "mode": mode,
            "points": [[p["latitude"], p["longitude"]] for p in waypoints],
            "start": end(data.get(CONF_ORS_START) if ors else waypoints[0]),
            "destination": end(data.get(CONF_ORS_DESTINATION) if ors else waypoints[-1]),
            "vias": [[v["latitude"], v["longitude"]] for v in data.get(CONF_ORS_VIAS, [])],
            "distance": live["distance"] if live and live.get("distance") is not None else data.get(CONF_ROUTE_DISTANCE),
            "duration": live["duration"] if live and live.get("duration") is not None else data.get(CONF_ROUTE_DURATION),
            **(
                {
                    "live": {
                        "delay": live.get("delay"),
                        "duration_no_traffic": live.get("duration_no_traffic"),
                        "at": live["at"].isoformat() if live.get("at") else None,
                    }
                }
                if live
                else {}
            ),
        },
    )


# The integration has a successor, and its repository closes in 2027. Said
# once per installation under Settings -> System -> Repairs, where it can be
# ignored for good; it goes with the last entry.
SUCCESSOR_ISSUE = "successor"
SUCCESSOR_URL = "https://somansch.github.io/tomtom/{language}docs/moving/"
SUCCESSOR_LANGUAGES = ("de", "fr")


@callback
def _async_announce_successor(hass: HomeAssistant) -> None:
    """Tell whoever still runs Blitzer.de that TomTom has taken over, with the
    way there behind "Learn more"."""
    language = str(hass.config.language or "")[:2].lower()
    ir.async_create_issue(
        hass,
        DOMAIN,
        SUCCESSOR_ISSUE,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=SUCCESSOR_ISSUE,
        learn_more_url=SUCCESSOR_URL.format(
            language=f"{language}/" if language in SUCCESSOR_LANGUAGES else ""
        ),
    )


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Set up Integration from a config entry."""

    hass.data.setdefault(DOMAIN, {})
    # Before anything is fetched: an entry blitzer.de does not answer has
    # all the more reason to say so.
    _async_announce_successor(hass)

    # Initialise the coordinator that manages data updates from your api.
    # This is defined in coordinator.py
    coordinator = BlitzerdeCoordinator(hass, config_entry)

    if coordinator.update_interval is None:
        # Nothing polls on a schedule - both intervals are 0 ("manual
        # only"), or nothing is selected to look for. Entities start empty
        # rather than making an API call on every startup/reload; the whole
        # point of manual mode is avoiding automatic requests. The "refresh"
        # and "refresh_hazards" actions populate them.
        coordinator.async_set_updated_data(BlitzerdeAPIData(controls=[]))
    else:
        # Perform an initial data load from api.
        # async_config_entry_first_refresh() is special in that it does not log errors if it fails
        await coordinator.async_config_entry_first_refresh()

        # The API client sets `connected` on its first successful response,
        # so a False here means the initial fetch never got one - retry setup
        # rather than leaving the entry up with nothing in it.
        # Only where a fetch was attempted at all: a live route outside its
        # hours, or a manual-only entry, asks nothing on its first pass.
        if coordinator.attempted_fetch and not coordinator.api.connected:
            raise ConfigEntryNotReady

    # Initialise a listener for config flow options changes.
    # See config_flow for defining an options setting that shows up as configure on the integration.
    cancel_update_listener = config_entry.add_update_listener(_async_update_listener)

    # Add the coordinator and update listener to hass data to make
    hass.data[DOMAIN][config_entry.entry_id] = RuntimeData(
        coordinator, cancel_update_listener
    )

    # Setup platforms (based on the list of entity types in PLATFORMS defined above)
    # This calls the async_setup method in each of your entity type files.
    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS);
    # An entry that stopped being a TomTom route took the month's total with
    # it; another one carries it from here.
    _async_carry_tomtom_total(hass)

    # Return true to denote a successful setup.
    return True


def _coordinator_for(call: ServiceCall) -> BlitzerdeCoordinator:
    """The coordinator of the area/route the call names."""
    hass = call.hass
    entry_id = call.data[ATTR_CONFIG_ENTRY_ID]
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(f"'{entry_id}' is not a Blitzer.de config entry")

    # An entry that exists but is not running has no coordinator to drive.
    # It is a normal enough state to answer properly rather than with a
    # KeyError and a traceback: a tracker entry whose device has not reported
    # a position yet sits in "retrying setup" until it does, and an
    # automation refreshing on a schedule would otherwise fill the log while
    # it waits.
    runtime_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not isinstance(runtime_data, RuntimeData):
        raise ServiceValidationError(
            f"'{entry.title}' is not running right now"
            + (f" ({entry.reason})" if entry.reason else "")
        )
    return runtime_data.coordinator


def _controls_response(coordinator: BlitzerdeCoordinator) -> list[dict]:
    """The controls list of a refresh response - see _async_handle_refresh_controls."""
    controls = coordinator.data.controls if coordinator.data else []
    return [
        {
            "id": str(item.get("backend") or "").split("-")[-1],
            "vmax": item.get("vmax"),
            "city": (item.get("address") or {}).get("city", ""),
            "street": (item.get("address") or {}).get("street", ""),
            "latitude": item.get("lat"),
            "longitude": item.get("lng"),
        }
        for item in controls
    ]


def _hazards_response(coordinator: BlitzerdeCoordinator) -> list[dict]:
    """The hazards list of a refresh response - see _async_handle_refresh_hazards."""
    hazards = coordinator.data.hazards if coordinator.data else []
    return [
        {
            "id": poi_id(item),
            "type": hazard_key(item),
            "reason": hazard_reason(item),
            "city": (item.get("address") or {}).get("city", ""),
            "street": (item.get("address") or {}).get("street") or item.get("street", ""),
            "latitude": item.get("lat"),
            "longitude": item.get("lng"),
        }
        for item in hazards
    ]


def _raise_if_failed(coordinator: BlitzerdeCoordinator) -> None:
    """A refresh that failed says so. The coordinator keeps its last lists
    through a failed fetch, and the action used to hand those back as if
    they were the answer - an automation could not tell."""
    if not coordinator.last_update_success:
        raise HomeAssistantError(
            f"'{coordinator.displayname}' could not be refreshed: {coordinator.last_exception}"
        )


async def _async_handle_refresh(call: ServiceCall) -> ServiceResponse:
    """Both halves of one area/route at once, in a single pass - for a
    route, one request per point instead of one per point per half (see
    coordinator.async_refresh_all). Returns both lists, each shaped as its
    own action would shape it.
    """
    coordinator = _coordinator_for(call)
    await coordinator.async_refresh_all()
    _raise_if_failed(coordinator)
    return {
        "controls": _controls_response(coordinator),
        "hazards": _hazards_response(coordinator),
    }


async def _async_handle_refresh_controls(call: ServiceCall) -> ServiceResponse:
    """Immediately poll one area/route's controls, e.g. from an automation,
    instead of waiting for their next scheduled poll - the point of
    "update_interval: 0" (fully manual polling), but works just as well as
    an on-demand refresh for entries that do poll automatically. Returns
    what it found so an automation can use it directly (e.g. in a
    notification) without a separate template step to read the resulting
    entity states.

    Controls only. The hazards keep whatever they last fetched and cost no
    request here - "blitzer.refresh_hazards" is their counterpart.
    """
    coordinator = _coordinator_for(call)
    await coordinator.async_refresh_kind("controls")
    _raise_if_failed(coordinator)
    return {"controls": _controls_response(coordinator)}


async def _async_handle_refresh_hazards(call: ServiceCall) -> ServiceResponse:
    """The same for one area/route's hazards, and only those.

    ".get()" throughout rather than indexing: a traffic control centre
    report has no postcode, sometimes no city, and carries its road at the
    top level instead of under "address".
    """
    coordinator = _coordinator_for(call)
    await coordinator.async_refresh_kind("hazards")
    _raise_if_failed(coordinator)
    return {"hazards": _hazards_response(coordinator)}


# Entries whose reload is under way - see _async_update_listener.
_RELOADING = f"{DOMAIN}_reloading"


async def _async_update_listener(hass: HomeAssistant, config_entry):
    """Handle config options update."""
    # Almost everything here changes what is fetched or how it is filtered,
    # and the only way to apply that is to build the entry again. The two
    # "counts as new for" windows are the exception - settable from the
    # device page, one step at a time, and changing nothing but a number two
    # sensors report. The coordinator takes those on directly.
    runtime = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if runtime and runtime.coordinator.absorb_windows(config_entry):
        return
    # One reload per change. Saving the options form writes the entry twice
    # - its data, then its options - and each write calls this; the second
    # call found the first one's reload still under way, the old coordinator
    # still in place, and asked for another: every request to Blitzer.de
    # twice.
    reloading = hass.data.setdefault(_RELOADING, set())
    if config_entry.entry_id in reloading:
        return
    reloading.add(config_entry.entry_id)
    try:
        await hass.config_entries.async_reload(config_entry.entry_id)
    finally:
        reloading.discard(config_entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # This is called when you remove your integration or shutdown HA.
    # If you have created any custom services, they need to be removed here too.

    # Remove the config options update listener
    runtime = hass.data[DOMAIN][config_entry.entry_id]
    runtime.cancel_update_listener()
    # An entry going away takes its repair with it - it cannot be failing
    # any more, and a reload starts its count afresh.
    ir.async_delete_issue(hass, DOMAIN, runtime.coordinator.repair_issue_id)
    ir.async_delete_issue(hass, DOMAIN, runtime.coordinator.live_issue_id)

    # Unload platforms
    unload_ok = await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    )

    # Remove the config entry from the hass data object. The month's
    # TomTom total goes with the entry that carried it; see
    # _async_carry_tomtom_total for who takes it on.
    if unload_ok:
        hass.data[DOMAIN].pop(config_entry.entry_id)
        if hass.data[DOMAIN].get(TOMTOM_TOTAL_OWNER) == config_entry.entry_id:
            hass.data[DOMAIN].pop(TOMTOM_TOTAL_OWNER)
            # An entry that is switched off, not removed, takes the total
            # with it just the same: another one carries it from here. Not
            # while Home Assistant itself is stopping.
            if not hass.is_stopping:
                _async_carry_tomtom_total(hass, but=config_entry.entry_id)

    # Return that unloading was successful.
    return unload_ok

async def async_remove_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Forget what the last entry leaves behind.

    Home Assistant takes the entry off its list before calling this, so an
    empty list means nothing of the integration is left. A key saved "for
    further routes" then has nothing left to be for, and a credential should
    not outlive what it was given to. The card's resource entry goes the same
    way: it points at a file this integration serves, so it is ours to take
    back out rather than leave in somebody's resource list.
    """
    if config_entry.data.get(CONF_ROUTE_SERVICE) == ROUTE_SERVICE_TOMTOM:
        (await async_get_usage(hass)).forget(config_entry.entry_id)
    _async_carry_tomtom_total(hass)
    if hass.config_entries.async_entries(DOMAIN):
        return

    ir.async_delete_issue(hass, DOMAIN, SUCCESSOR_ISSUE)
    await async_forget_key(hass)
    await async_unregister_resource(hass, CARD_RESOURCE_PATHS)


@callback
def _async_carry_tomtom_total(hass: HomeAssistant, but: str | None = None) -> None:
    """Give the month's TomTom total a carrier again once the entry that
    carried it is gone - removed, or no longer a TomTom route: the first
    TomTom entry that is up is reloaded and takes it on. One still setting
    up claims it by itself, so only loaded ones are looked at."""
    runtime = hass.data.get(DOMAIN) or {}
    if runtime.get(TOMTOM_TOTAL_OWNER):
        return
    for entry in hass.config_entries.async_entries(DOMAIN):
        if (
            entry.entry_id != but
            and entry.data.get(CONF_ROUTE_SERVICE) == ROUTE_SERVICE_TOMTOM
            and entry.state is ConfigEntryState.LOADED
        ):
            hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
            return


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    """Migrate old entry."""
    _LOGGER.debug("Migrating configuration from version %s", config_entry.version)

    if config_entry.version == 1:
        hass.config_entries.async_update_entry(config_entry, data={
                CONF_NAME: config_entry.data.get(CONF_NAME),
                CONF_COUNT: 9,
                CONF_TYPE: {
                    "mobile": True,
                    "trailer": True,
                    "fixed": False
                },
                CONF_LOCATION: config_entry.data.get(CONF_LOCATION),
                CONF_SELECTOR: config_entry.data.get(CONF_SELECTOR),
                CONF_CONDITION: True
        }, version=4)
    
    if config_entry.version == 2:
        hass.config_entries.async_update_entry(config_entry, data={
                CONF_NAME: config_entry.data.get(CONF_NAME),
                CONF_COUNT: config_entry.data.get(CONF_COUNT),
                CONF_TYPE: {
                    "mobile": True,
                    "trailer": True,
                    "fixed": False
                },
                CONF_LOCATION: config_entry.data.get(CONF_LOCATION),
                CONF_SELECTOR: config_entry.data.get(CONF_SELECTOR),
                CONF_CONDITION: True
        }, version=4)
    
    if config_entry.version == 3:
        hass.config_entries.async_update_entry(config_entry, data={
                CONF_NAME: config_entry.data.get(CONF_NAME),
                CONF_COUNT: config_entry.data.get(CONF_COUNT),
                CONF_TYPE: {
                    "mobile": True,
                    "trailer": True,
                    "fixed": False
                },
                CONF_LOCATION: config_entry.data.get(CONF_LOCATION),
                CONF_SELECTOR: config_entry.data.get(CONF_SELECTOR),
                CONF_CONDITION: True
        }, version=4)

    if config_entry.version == 4:
        # The camera switches were one axis mixing two questions: how a
        # camera is installed, and what it measures. "redlight" sat among
        # the installation forms while being neither, and sixteen different
        # kinds of fixed control shared a single "fixed" switch. Version 5
        # splits them into CONF_TYPE (the form) and CONF_KINDS (the kind).
        old = config_entry.data.get(CONF_TYPE) or {}
        old_fixed = old.get("fixed", False)
        old_redlight = old.get("redlight", False)
        forms = {
            "mobile": old.get("mobile", True),
            "trailer": old.get("trailer", True),
            # A red light camera is a fixed installation; the old code asked
            # for the fixed type codes whenever either switch was on, so
            # either switch has to keep the form on now.
            "fixed": old_fixed or old_redlight,
        }
        kinds = dict(KIND_DEFAULTS)
        if old_fixed and not old_redlight:
            # This combination used to drop everything with a vmax of "/",
            # which is exactly the red light kind.
            kinds["redlight"] = False
        hass.config_entries.async_update_entry(
            config_entry,
            data={**config_entry.data, CONF_TYPE: forms, CONF_KINDS: kinds},
            version=5,
        )

    if config_entry.version == 5:
        # Version 6 changes what an entity is identified by, for two reasons.
        #
        # One: the two halves are now symmetric. The control half used to be
        # the unmarked one - "blitzer-<name>-<id>" against the hazards'
        # "blitzer-hazard-<name>-<id>" - because for years it was the only
        # half there was.
        #
        # Two, and the real bug: the identifier contained the *display name*.
        # Rename an entry and every unique id changed with it, so Home
        # Assistant saw a completely new set of entities and left the old
        # ones behind as orphans. The entry id never changes.
        name = config_entry.data.get(CONF_NAME, "")
        entry_id = config_entry.entry_id
        sensors = {
            f"{DOMAIN}-{name}-total": (f"{DOMAIN}-control-{entry_id}-total", "anzahl_kontrollen"),
            f"{DOMAIN}-hazard-{name}-total": (f"{DOMAIN}-hazard-{entry_id}-total", "anzahl_gefahren"),
            f"{DOMAIN}-all-{name}-total": (f"{DOMAIN}-combined-{entry_id}-total", "anzahl_gesamt"),
        }
        area = slugify(name)

        registry = er.async_get(hass)
        for entry in list(er.async_entries_for_config_entry(registry, config_entry.entry_id)):
            if entry.unique_id in sensors:
                # The three counts are worth carrying across: they hold
                # history, and their entity ids are the ones people put in
                # dashboards. The id is rewritten too, because
                # "sensor.blitzer_blitzer_berlin_total" names the domain
                # twice and says nothing about what it counts.
                new_unique_id, suffix = sensors[entry.unique_id]
                changes = {"new_unique_id": new_unique_id}
                wanted = f"{entry.domain}.{area}_{suffix}"
                # Only claim the id if nothing holds it; a collision raises,
                # and losing the whole migration over a cosmetic rename
                # would be a poor trade.
                if entry.entity_id != wanted and not registry.async_get(wanted):
                    changes["new_entity_id"] = wanted
                registry.async_update_entity(entry.entity_id, **changes)
                continue

            # Every marker on the map is created and removed as the data
            # changes anyway, so none is stable enough to reference. Dropping
            # the registry entry lets the next poll recreate it with the new
            # identifier, the new name and an entity id to match. That works
            # only because the identifier really does change for both halves
            # here: Home Assistant remembers a removed entry and restores its
            # old entity id if the same unique id comes back.
            if entry.domain == "geo_location":
                registry.async_remove(entry.entity_id)

        hass.config_entries.async_update_entry(config_entry, version=6)

    if config_entry.version == 6:
        # Version 7 is about the polling interval, once. Through v3.3.2 a
        # new entry polled every minute; v4.0.0 makes the default an hour,
        # which on its own only reaches entries made after it, and the ones
        # made before would keep their minute - and keep running into
        # Blitzer.de blocking the address that asks too often. So every entry polling faster than
        # the default is set to it, both halves. One set to 0 (on demand
        # only) and one already polling slower are left as they are: both
        # are a choice, and neither is the one that gets blocked.
        data = dict(config_entry.data)
        changed = []
        for key in (CONF_UPDATE_INTERVAL, CONF_HAZARD_UPDATE_INTERVAL):
            try:
                current = int(data.get(key, DEFAULT_UPDATE_INTERVAL))
            except (TypeError, ValueError):
                current = DEFAULT_UPDATE_INTERVAL
            if 0 < current < DEFAULT_UPDATE_INTERVAL:
                data[key] = DEFAULT_UPDATE_INTERVAL
                changed.append(f"{key} {current} -> {DEFAULT_UPDATE_INTERVAL}")
        if changed:
            _LOGGER.warning(
                "%s: polling interval set to the default of %d minutes once, by the "
                "update to v4.0.0 (%s) - shorten it again under Configure if you must, "
                "watching the entry's request count",
                config_entry.title,
                DEFAULT_UPDATE_INTERVAL,
                ", ".join(changed),
            )
        hass.config_entries.async_update_entry(config_entry, data=data, version=7)

    _LOGGER.debug("Migration to configuration version %s successful", config_entry.version)

    return True
