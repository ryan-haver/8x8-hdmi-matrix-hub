"""Preset recall buttons, the reboot button and a button for each shared scene."""

from __future__ import annotations

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import PRESET_COUNT
from .coordinator import HdmiMatrixConfigEntry
from .entity import HdmiMatrixEntity, call_hub, port_label, remove_deleted

PARALLEL_UPDATES = 1
#: Before the ID of a shared scene in a unique_id. A preset with the same ID is ``preset_<n>``.
SHARED_SCENE = "shared_scene_"


async def async_setup_entry(
    hass: HomeAssistant, entry: HdmiMatrixConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    entities: list[ButtonEntity] = [HdmiMatrixPresetButton(entry, n) for n in range(1, PRESET_COUNT + 1)]
    entities.append(HdmiMatrixRebootButton(entry))
    if shared := entry.runtime_data.coordinator.data.shared:
        remove_deleted(hass, entry, SHARED_SCENE, shared.scenes)
        entities.extend(HdmiMatrixSharedSceneButton(entry, *scene) for scene in shared.scenes.items())
    async_add_entities(entities)


class HdmiMatrixPresetButton(HdmiMatrixEntity, ButtonEntity):
    """Recall one of the matrix's preset slots."""

    def __init__(self, entry: HdmiMatrixConfigEntry, preset: int) -> None:
        data = entry.runtime_data.coordinator.data
        label = port_label(preset, data.preset_name(preset), f"Preset {preset}")
        super().__init__(entry, f"preset_{preset}", "preset", {"preset": label})
        self.preset = preset

    async def async_press(self) -> None:
        await self._write(self.client.recall_preset(self.preset))


class HdmiMatrixRebootButton(HdmiMatrixEntity, ButtonEntity):
    """Restart the matrix."""

    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: HdmiMatrixConfigEntry) -> None:
        super().__init__(entry, "reboot", "reboot")

    async def async_press(self) -> None:
        # No refresh: the matrix is going away for a while.
        await call_hub(self.client.reboot())


class HdmiMatrixSharedSceneButton(HdmiMatrixEntity, ButtonEntity):
    """Run a scene that spans several matrices."""

    _requires_single_matrix = False

    def __init__(self, entry: HdmiMatrixConfigEntry, scene_id: str, name: str) -> None:
        super().__init__(entry, f"{SHARED_SCENE}{scene_id}", "shared_scene")
        self._attr_name = name
        self.scene_id = scene_id

    async def async_press(self) -> None:
        await self._write(self.client.run_shared_scene(self.scene_id))
