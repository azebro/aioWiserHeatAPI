import asyncio
import json
from copy import deepcopy
from os.path import exists

import aiofiles

from ..exceptions import WiserExtraConfigError


class _WiserExtraConfig:
    def __init__(self, config_file: str, hub_name: str):
        self._config_file = config_file + "_" + hub_name
        self._config = {}
        self.loaded = None
        self._write_lock = asyncio.Lock()

    async def async_load_config(self):
        self.loaded = False
        try:
            if exists(self._config_file):
                async with aiofiles.open(self._config_file, mode="r") as config_file:
                    contents = await config_file.read()
                    if contents:
                        self._config = json.loads(contents)
                        self.loaded = (isinstance(self._config, dict) and
                                       all(isinstance(self._config[key], dict)
                                           for key in ("Info", "Rooms", "HotWater")
                                           if key in self._config))
            else:
                await self.async_update_config("Info", "Version", "1.0.0")
                self.loaded = isinstance(self._config, dict)
        except (OSError, EOFError, TypeError, AttributeError, json.JSONDecodeError) as ex:
            raise WiserExtraConfigError("Error loading extra config file") from ex
        return

    async def async_update_config(self, section: str, key: str, value):
        async with self._write_lock:
            if not isinstance(self._config, dict):
                raise WiserExtraConfigError("Error loading extra config file")
            staged = deepcopy(self._config)
            # If section doesn't exist
            if section not in staged:
                staged[section] = {}
            if not isinstance(staged[section], dict):
                raise WiserExtraConfigError("Error loading extra config section")

            # If key not in section
            if key and value:
                if section in ("Rooms", "HotWater"):
                    if key in staged[section] and not isinstance(staged[section][key], dict):
                        raise WiserExtraConfigError("Error loading extra config entry")
                    if not isinstance(value, dict):
                        raise WiserExtraConfigError("Error loading extra config entry")
                if isinstance(staged[section].get(key), dict):
                    staged[section][key].update(value)
                else:
                    staged[section][key] = value

            await self.async_write_config(staged)
            self._publish_config(self._config, staged)

    async def async_remove_config(self, section: str, key: str):
        async with self._write_lock:
            if not isinstance(self._config, dict) or not isinstance(self._config.get(section), dict):
                raise WiserExtraConfigError("Error loading extra config section")
            staged = deepcopy(self._config)
            if key in staged[section] and not isinstance(staged[section][key], dict):
                if section in ("Rooms", "HotWater"):
                    raise WiserExtraConfigError("Error loading extra config entry")
            if key and staged[section].get(key):
                del staged[section][key]

            await self.async_write_config(staged)
            self._publish_config(self._config, staged)

    @staticmethod
    def _publish_config(current, staged):
        # Room consumers retain their entry dictionaries across successful writes.
        for key in list(current):
            if key not in staged:
                if isinstance(current[key], dict):
                    current[key].clear()
                del current[key]
        for key, value in staged.items():
            if isinstance(current.get(key), dict) and isinstance(value, dict):
                _WiserExtraConfig._publish_config(current[key], value)
            else:
                current[key] = value

    async def async_write_config(self, staged=None):
        if staged is None:
            staged = self._config
        if not isinstance(staged, dict):
            raise WiserExtraConfigError("Error loading extra config file")
        # Write to config file
        async with aiofiles.open(self._config_file, mode="w") as config_file:
            try:
                await config_file.write(json.dumps(staged, indent=2))
            except (
                OSError,
                EOFError,
                TypeError,
                AttributeError,
                json.JSONDecodeError,
            ) as ex:
                raise WiserExtraConfigError("Error writing to extra config file") from ex

    def room_config_available(self, room_id) -> bool:
        if not isinstance(self._config, dict):
            return False
        rooms = self._config.get("Rooms", {})
        return (isinstance(rooms, dict) and
                (str(room_id) not in rooms or isinstance(rooms[str(room_id)], dict)))

    # @property
    def config(self, section: str = None, key: str = None):
        try:
            if section:
                if key:
                    data = self._config[section]
                    if not isinstance(data, dict):
                        return None
                    value = data.get(key)
                    if section in ("Rooms", "HotWater") and not isinstance(value, dict):
                        return None
                    return value
                else:
                    value = self._config[section]
                    if section in ("Info", "Rooms", "HotWater") and not isinstance(value, dict):
                        return None
                    return value
            else:
                return self._config
        except:
            return None
