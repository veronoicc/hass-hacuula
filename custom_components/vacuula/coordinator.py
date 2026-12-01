"""DataUpdateCoordinator for Vacuula integration."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    VacuulaApiClient,
    VacuulaAuthError,
    VacuulaConnectionError,
    VacuulaError,
)
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    SIGNAL_NEW_ROBOT,
)
from .models import (
    VacuulaData,
    VacuulaMap,
    VacuulaRobot,
    VacuulaRobotState,
    VacuulaZone,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def _run_timestamp(run: dict[str, Any], key: str) -> datetime | None:
    """Read an ISO timestamp from the current or legacy run format."""
    timing = run.get("timing")
    value = timing.get(key) if isinstance(timing, dict) else None
    value = value or run.get(f"{key}_at")
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=UTC)


class VacuulaDataUpdateCoordinator(DataUpdateCoordinator[VacuulaData]):
    """Class to manage fetching Vacuula data from the server."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: VacuulaApiClient,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self.api = api
        self.entry = entry
        self._known_serials: set[str] = set()
        self._robot_event_tasks: dict[str, asyncio.Task[None]] = {}

        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=scan_interval),
        )

    async def _async_update_data(self) -> VacuulaData:
        """Fetch latest data from Vacuula server."""
        try:
            server_info = await self.api.async_get_server_info()
            raw_robots = await self.api.async_get_robots()
        except VacuulaAuthError as err:
            raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
        except (VacuulaConnectionError, VacuulaError) as err:
            raise UpdateFailed(
                f"Error communicating with Vacuula server: {err}"
            ) from err

        previous_robots = self.data.robots if self.data else {}
        previous_states = {serial: robot.state for serial, robot in previous_robots.items()}
        robots: dict[str, VacuulaRobot] = {}
        newly_discovered: list[VacuulaRobot] = []

        for r_dict in raw_robots:
            if not isinstance(r_dict, dict):
                continue

            serial = str(r_dict.get("serial") or r_dict.get("id") or "")
            if not serial:
                continue

            name = str(r_dict.get("name") or f"Robot {serial}")
            model = str(
                r_dict.get("model") or r_dict.get("model_name") or "Vacuula Vacuum"
            )
            robot_type = str(r_dict.get("type") or r_dict.get("robot_type") or "gen3")
            connected = bool(r_dict.get("connected", True))
            firmware = str(r_dict.get("firmware") or r_dict.get("version") or "")

            prev_robot = previous_robots.get(serial)

            # Fetch state if connected
            if connected:
                state = await self.api.async_get_robot_state(
                    serial, robot_type=robot_type
                )
            else:
                state = (
                    prev_robot.state
                    if prev_robot
                    else VacuulaRobotState(action_description="disconnected")
                )

            # Preserve or fetch maps, runs, and zones
            maps: list[VacuulaMap] = []
            zones: dict[str, VacuulaZone] = {}
            boundaries: list[dict[str, Any]] = []
            floormap: dict[str, Any] | None = None
            last_run: dict[str, Any] | None = None
            last_runmap: dict[str, Any] | None = None
            last_clean_area: float | None = None
            last_clean_duration: int | None = None
            total_cleans: int = 0
            active_map_id: str | None = None
            active_map_name: str | None = None

            if prev_robot and (prev_robot.maps or not connected):
                maps = prev_robot.maps
                zones = prev_robot.zones
                boundaries = prev_robot.boundaries
                floormap = prev_robot.floormap
                last_run = prev_robot.last_run
                last_runmap = prev_robot.last_runmap
                last_clean_area = prev_robot.last_clean_area
                last_clean_duration = prev_robot.last_clean_duration
                total_cleans = prev_robot.total_cleans
                if connected:
                    history = await self._async_load_run_history(serial, prev_robot)
                    last_run = history["last_run"]
                    last_runmap = history["last_runmap"]
                    last_clean_area = history["last_clean_area"]
                    last_clean_duration = history["last_clean_duration"]
                    total_cleans = history["total_cleans"]
                active_map_id = prev_robot.active_map_id
                active_map_name = prev_robot.active_map_name
            elif connected:
                map_res = await self._async_load_maps_and_runs(serial, robot_type, prev_robot)
                maps = map_res["maps"]
                zones = map_res["zones"]
                boundaries = map_res["boundaries"]
                floormap = map_res["floormap"]
                last_run = map_res["last_run"]
                last_runmap = map_res["last_runmap"]
                last_clean_area = map_res["last_clean_area"]
                last_clean_duration = map_res["last_clean_duration"]
                total_cleans = map_res["total_cleans"]
                active_map_id = map_res["active_map_id"]
                active_map_name = map_res["active_map_name"]

            # Preserve user preferences across updates
            pref_nav = prev_robot.preferred_navigation_mode if prev_robot else "normal"
            pref_cat = prev_robot.preferred_category if prev_robot else 2
            pref_fan = prev_robot.preferred_fan_speed if prev_robot else "turbo"
            sel_zone = prev_robot.selected_zone if prev_robot else "all"

            robot = VacuulaRobot(
                serial=serial,
                name=name,
                model=model,
                robot_type=robot_type,
                connected=connected,
                firmware=firmware or None,
                state=state,
                maps=maps,
                zones=zones,
                floormap=floormap,
                last_run=last_run,
                last_runmap=last_runmap,
                active_map_id=active_map_id,
                active_map_name=active_map_name,
                boundaries=boundaries,
                preferred_navigation_mode=pref_nav,
                preferred_category=pref_cat,
                preferred_fan_speed=pref_fan,
                selected_zone=sel_zone,
                last_clean_area=last_clean_area,
                last_clean_duration=last_clean_duration,
                total_cleans=total_cleans,
            )
            robots[serial] = robot

            if serial not in self._known_serials:
                newly_discovered.append(robot)
                self._known_serials.add(serial)

        # Preserve state pushed while the HTTP refresh was in progress.
        for serial, robot in robots.items():
            previous = previous_robots.get(serial)
            if (
                robot.is_gen4
                and previous is not None
                and previous.state is not previous_states[serial]
            ):
                robot.state = previous.state

        self._sync_robot_event_tasks(robots)

        # Dispatch signals for any newly discovered robots
        for new_robot in newly_discovered:
            async_dispatcher_send(
                self.hass,
                SIGNAL_NEW_ROBOT.format(self.entry.entry_id),
                new_robot,
            )

        return VacuulaData(
            server_info=server_info,
            robots=robots,
            server_status=True,
        )

    async def _async_load_maps_and_runs(
        self, serial: str, robot_type: str, previous: VacuulaRobot | None = None
    ) -> dict[str, Any]:
        """Fetch all maps, floor detail, historical runs, and zones for a robot."""
        maps = await self.api.async_get_maps(serial)
        zones: dict[str, VacuulaZone] = {}
        boundaries: list[dict[str, Any]] = []
        floormap: dict[str, Any] | None = None
        active_map_id: str | None = None
        active_map_name: str | None = None

        if maps:
            active_m = maps[0]
            active_map_id = active_m.id
            active_map_name = active_m.name
            floormap = await self.api.async_get_map_detail(serial, active_m.id)

        for m in maps:
            map_zones = await self.api.async_get_boundaries(serial, m.id, robot_type)
            for z in map_zones:
                z.map_name = m.name
                zones[f"{m.id}:{z.id}"] = z
                boundaries.append(
                    {
                        "id": z.id,
                        "name": z.name,
                        "type": z.boundary_type,
                        "vertices": z.vertices,
                        "map_id": m.id,
                    }
                )
            m.zones = map_zones

        return {
            "maps": maps,
            "zones": zones,
            "boundaries": boundaries,
            "floormap": floormap,
            "active_map_id": active_map_id,
            "active_map_name": active_map_name,
            **await self._async_load_run_history(serial, previous, refresh_detail=True),
        }

    async def _async_load_run_history(
        self,
        serial: str,
        previous: VacuulaRobot | None = None,
        *,
        refresh_detail: bool = False,
    ) -> dict[str, Any]:
        """Refresh cleaning history independently of floor maps."""
        try:
            runs = await self.api.async_get_runs(serial)
        except VacuulaError as err:
            _LOGGER.debug("Could not refresh cleaning history for %s: %s", serial, err)
            return {
                "last_run": previous.last_run if previous else None,
                "last_runmap": previous.last_runmap if previous else None,
                "last_clean_area": previous.last_clean_area if previous else None,
                "last_clean_duration": previous.last_clean_duration if previous else None,
                "total_cleans": previous.total_cleans if previous else 0,
            }
        total_cleans = len(runs)
        last_run: dict[str, Any] | None = None
        last_runmap: dict[str, Any] | None = None
        last_clean_area: float | None = None
        last_clean_duration: int | None = None

        if runs:
            last_run = runs[0]
            if any(isinstance(run.get("timing"), dict) for run in runs):
                oldest = datetime.min.replace(tzinfo=UTC)
                last_run = max(
                    runs,
                    key=lambda run: (
                        _run_timestamp(run, "end")
                        or _run_timestamp(run, "start")
                        or oldest
                    ),
                )
            run_id = str(last_run.get("id") or last_run.get("run_id") or "")
            if previous and last_run == previous.last_run and not refresh_detail:
                last_runmap = previous.last_runmap
            elif run_id:
                last_runmap = await self.api.async_get_run_detail(serial, run_id)

            stats = last_run.get("stats")
            area_val = stats.get("area") if isinstance(stats, dict) else None
            segments = last_run.get("runs")
            if area_val is None and isinstance(segments, list):
                for segment in reversed(segments):
                    if not isinstance(segment, dict):
                        continue
                    stats = segment.get("stats")
                    if isinstance(stats, dict) and stats.get("area") is not None:
                        area_val = stats["area"]
                        break
            if area_val is None:
                area_val = last_run.get("cleaned_area")
            if area_val is None:
                area_val = last_run.get("area")
            if area_val is not None:
                try:
                    last_clean_area = round(float(area_val), 1)
                except (ValueError, TypeError):
                    pass

            start = _run_timestamp(last_run, "start")
            end = _run_timestamp(last_run, "end")
            if start is not None and end is not None and end >= start:
                last_clean_duration = int((end - start).total_seconds())
            elif last_run.get("duration") is not None:
                try:
                    last_clean_duration = int(last_run["duration"])
                except (ValueError, TypeError):
                    pass

        return {
            "last_run": last_run,
            "last_runmap": last_runmap,
            "last_clean_area": last_clean_area,
            "last_clean_duration": last_clean_duration,
            "total_cleans": total_cleans,
        }

    async def async_refresh_robot_maps(self, serial: str) -> None:
        """Explicitly re-fetch maps, floorplans, and run history for a robot."""
        if not self.data or serial not in self.data.robots:
            return

        robot = self.data.robots[serial]
        res = await self._async_load_maps_and_runs(serial, robot.robot_type, robot)
        robot.maps = res["maps"]
        robot.zones = res["zones"]
        robot.boundaries = res["boundaries"]
        robot.floormap = res["floormap"]
        robot.last_run = res["last_run"]
        robot.last_runmap = res["last_runmap"]
        robot.last_clean_area = res["last_clean_area"]
        robot.last_clean_duration = res["last_clean_duration"]
        robot.total_cleans = res["total_cleans"]
        robot.active_map_id = res["active_map_id"]
        robot.active_map_name = res["active_map_name"]
        self.async_set_updated_data(self.data)

    def _sync_robot_event_tasks(self, robots: dict[str, VacuulaRobot]) -> None:
        """Keep a live state stream for each connected Gen4 robot."""
        connected = {
            serial for serial, robot in robots.items() if robot.connected and robot.is_gen4
        }
        for serial in self._robot_event_tasks.keys() - connected:
            self._robot_event_tasks.pop(serial).cancel()
        for serial in connected:
            task = self._robot_event_tasks.get(serial)
            if task is None or task.done():
                self._robot_event_tasks[serial] = self.entry.async_create_background_task(
                    self.hass,
                    self.api.async_listen_events(
                        self.async_handle_sse_event, serial=serial
                    ),
                    f"{DOMAIN} robot events {serial}",
                )

    async def async_handle_sse_event(self, event_data: dict[str, Any]) -> None:
        """Handle incoming real-time SSE event and update coordinator cache."""
        if not self.data:
            return

        event_name = event_data.get("event")
        serial = event_data.get("serial") or event_data.get("robot_id")

        if not serial or serial not in self.data.robots:
            if event_name in ("robot_registered", "robot_connected", "new_robot"):
                await self.async_request_refresh()
            return

        robot = self.data.robots[serial]

        if event_data.get("type") == "neato.gen4":
            payload = event_data.get("data")
            if not isinstance(payload, dict):
                return
            destination = payload.get("to")
            body = payload.get("body")
            if (
                isinstance(destination, dict)
                and destination.get("service") == "peer.state"
                and isinstance(body, dict)
                and "state" in body
                and "available_commands" in body
            ):
                robot.state = VacuulaRobotState.from_raw(body, robot.robot_type)
                # Keep the periodic history refresh scheduled during state bursts.
                self.async_update_listeners()
        elif event_name in ("map_updated", "run_completed"):
            await self.async_refresh_robot_maps(serial)
        elif (
            "state" in event_data
            or "data" in event_data
            or event_name == "state_changed"
        ):
            raw_state = event_data.get("data") if "data" in event_data else event_data
            if isinstance(raw_state, dict):
                robot.state = VacuulaRobotState.from_raw(raw_state, robot.robot_type)
                self.async_set_updated_data(self.data)
        elif event_name in ("connected", "disconnected"):
            robot.connected = event_name == "connected"
            self.async_set_updated_data(self.data)
