"""
CEC Macros module for OREI HDMI Matrix integration.

CEC Macros are saved sequences of CEC commands that can be executed with a single tap.
They're the building blocks for automation, enabling power-on/power-off sequences
across multiple devices.

:copyright: (c) 2026 by Custom Integration.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from hub.core.errors import safe_action_error

_LOG = logging.getLogger(__name__)


def _write_blocked(path) -> bool:
    from hub.persistence.startup import is_write_blocked

    return is_write_blocked(path)


def _block_reason(path) -> str | None:
    from hub.persistence.startup import block_reason

    return block_reason(path)


# =============================================================================
# Macro Data Structures
# =============================================================================


@dataclass
class MacroStep:
    """
    A single step in a CEC macro.

    Each step specifies a CEC command to send to one or more targets,
    with an optional delay after the command executes.
    """

    command: str  # CEC command name (e.g., "POWER_ON", "POWER_OFF")
    targets: list[str] = field(default_factory=list)  # Target strings: "input_1", "output_2", etc.
    delay_ms: int = 0  # Delay AFTER this step executes (milliseconds)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "command": self.command,
            "targets": self.targets,
            "delay_ms": self.delay_ms,
        }

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "MacroStep":
        """Create from dictionary."""
        return MacroStep(
            command=data.get("command", ""),
            targets=data.get("targets", []),
            delay_ms=data.get("delay_ms", 0),
        )


@dataclass
class CecMacro:
    """
    A CEC Macro - a named sequence of CEC commands.

    Macros can be executed standalone, assigned to profiles for quick access,
    or triggered via the REST API.
    """

    id: str  # Unique identifier
    name: str  # Display name (e.g., "Movie Night Power On")
    icon: str = "⚡"  # Optional emoji/icon for display
    description: str = ""  # Optional description
    steps: list[MacroStep] = field(default_factory=list)  # Ordered list of steps
    created_at: str = ""  # ISO timestamp
    updated_at: str = ""  # ISO timestamp
    # Surface visibility flags (Phase 7 unification)
    favorite: bool = False  # Show in Quick Actions drawer for one-tap execute
    dashboard_visible: bool = False  # Render as individual card on Dashboard tab
    dashboard_order: int = 0  # Position within the Dashboard card grid
    # Execution behavior flags
    continue_on_error: bool = False  # If True, continue executing remaining steps on failure
    # R2 contract §4: unknown scalar metadata at the record level passes through
    # load/edit/save untouched. Populated by ``from_dict`` from any extra keys
    # the dataclass did not declare; public serializers exclude them.
    _unknown_fields: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self):
        """Set timestamps if not provided."""
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        if not self.created_at:
            self.created_at = now
        if not self.updated_at:
            self.updated_at = now

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization.

        This public projection contains only declared fields. Private storage
        serialization retains extensions independently.
        """
        result: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "icon": self.icon,
            "description": self.description,
            "steps": [step.to_dict() for step in self.steps],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "favorite": self.favorite,
            "dashboard_visible": self.dashboard_visible,
            "dashboard_order": self.dashboard_order,
            "continue_on_error": self.continue_on_error,
        }
        return result

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "CecMacro":
        """Create from dictionary.

        Unknown scalar metadata is preserved in ``_unknown_fields`` and
        retained separately by the private disk writer.
        """
        steps = [MacroStep.from_dict(s) for s in data.get("steps", [])]
        declared_keys = {
            "id",
            "name",
            "icon",
            "description",
            "steps",
            "created_at",
            "updated_at",
            "favorite",
            "dashboard_visible",
            "dashboard_order",
            "continue_on_error",
        }
        unknown = {k: v for k, v in data.items() if k not in declared_keys}
        return CecMacro(
            id=data.get("id", ""),
            name=data.get("name", "Unnamed Macro"),
            icon=data.get("icon", "⚡"),
            description=data.get("description", ""),
            steps=steps,
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
            favorite=data.get("favorite", False),
            dashboard_visible=data.get("dashboard_visible", False),
            dashboard_order=data.get("dashboard_order", 0),
            continue_on_error=data.get("continue_on_error", False),
            _unknown_fields=unknown,
        )

    def update_timestamp(self):
        """Update the updated_at timestamp."""
        self.updated_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")


# =============================================================================
# Macro Manager
# =============================================================================


class MacroManager:
    """
    Manages CEC macros - CRUD operations and execution.

    Macros are stored in cec_macros.json in the config directory.
    """

    def __init__(self, config_dir: str | None = None):
        """
        Initialize macro manager.

        :param config_dir: Configuration directory path
        """
        if config_dir is None:
            config_dir = os.getenv("UC_CONFIG_HOME") or os.getenv("HOME") or "./config"

        self.config_dir = config_dir
        self.macros_file = os.path.join(config_dir, "cec_macros.json")
        self._macros: dict[str, CecMacro] = {}
        self._cec_sender = None  # Set by set_cec_sender()
        self.load()

    def set_cec_sender(self, sender):
        """
        Set the CEC sender function.

        :param sender: Async function(target_type, port, command) -> bool
                       target_type: 'input' or 'output'
                       port: 1-8
                       command: CEC command string
        """
        self._cec_sender = sender

    def load(self) -> bool:
        """Load macros from file."""
        from pathlib import Path

        from hub.persistence.migrations import load_versioned_json
        from persistence import migrate_legacy_file

        migrate_legacy_file(Path(self.macros_file), "cec_macros.json")
        data = load_versioned_json(self.macros_file, default={"macros": []})
        if not os.path.exists(self.macros_file):
            _LOG.info("Macros file not found: %s", self.macros_file)
            return False

        self._macros = {raw["id"]: CecMacro.from_dict(raw) for raw in data["macros"]}
        return True

    def save(self, macros: dict[str, CecMacro] | None = None) -> bool:
        """Save macros to file atomically."""
        if _write_blocked(self.macros_file):
            _LOG.error("Refusing to save cec_macros.json: %s", _block_reason(self.macros_file))
            return False
        try:
            os.makedirs(self.config_dir, exist_ok=True)
            if macros is None:
                macros = self._macros
            data = {"version": 1, "macros": [m.to_dict() for m in macros.values()]}
            from hub.persistence.migrations import save_versioned_json as atomic_write_json

            if not atomic_write_json(self.macros_file, data):
                return False
            _LOG.info("Saved %d macros", len(macros))
            return True
        except Exception as ex:
            _LOG.error("Failed to save macros: %s", ex)
            return False

    # -------------------------------------------------------------------------
    # CRUD Operations
    # -------------------------------------------------------------------------

    def _commit(self, macros: dict[str, CecMacro]) -> None:
        if not self.save(macros):
            raise OSError("Failed to save macros")
        self._macros = macros

    def list_macros(self) -> list[dict[str, Any]]:
        """
        List all macros (summary info).

        :return: List of macro summaries
        """
        return [
            {
                "id": m.id,
                "name": m.name,
                "icon": m.icon,
                "description": m.description,
                "step_count": len(m.steps),
                "created_at": m.created_at,
                "updated_at": m.updated_at,
            }
            for m in self._macros.values()
        ]

    def get_macro(self, macro_id: str) -> CecMacro | None:
        """
        Get a macro by ID.

        :param macro_id: Macro identifier
        :return: CecMacro or None if not found
        """
        return self._macros.get(macro_id)

    def create_macro(
        self,
        name: str,
        steps: list[dict[str, Any]],
        icon: str = "⚡",
        description: str = "",
        macro_id: str | None = None,
    ) -> CecMacro:
        """
        Create a new macro.

        :param name: Macro display name
        :param steps: List of step dictionaries
        :param icon: Optional emoji/icon
        :param description: Optional description
        :param macro_id: Optional ID (generated if not provided)
        :return: Created macro
        """
        if macro_id is None:
            macro_id = f"macro_{uuid.uuid4().hex[:8]}"

        parsed_steps = [MacroStep.from_dict(s) for s in steps]
        macro = CecMacro(
            id=macro_id,
            name=name,
            icon=icon,
            description=description,
            steps=parsed_steps,
        )

        self._commit({**self._macros, macro_id: macro})
        _LOG.info("Created macro: %s (%s)", name, macro_id)
        return macro

    def update_macro(
        self,
        macro_id: str,
        name: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        icon: str | None = None,
        description: str | None = None,
        favorite: bool | None = None,
        dashboard_visible: bool | None = None,
        dashboard_order: int | None = None,
    ) -> CecMacro | None:
        """
        Update an existing macro.

        :param macro_id: Macro identifier
        :param name: New name (optional)
        :param steps: New steps (optional)
        :param icon: New icon (optional)
        :param description: New description (optional)
        :param favorite: Phase 7 — show in Quick Actions drawer (optional)
        :param dashboard_visible: Phase 7 — show as individual Dashboard card
        :param dashboard_order: Phase 7 — position within the Dashboard grid
        :return: Updated macro or None if not found
        """
        macro = self._macros.get(macro_id)
        if macro is None:
            return None

        macro = replace(macro)
        if name is not None:
            macro.name = name
        if icon is not None:
            macro.icon = icon
        if description is not None:
            macro.description = description
        if steps is not None:
            macro.steps = [MacroStep.from_dict(s) for s in steps]
        if favorite is not None:
            macro.favorite = favorite
        if dashboard_visible is not None:
            macro.dashboard_visible = dashboard_visible
        if dashboard_order is not None:
            macro.dashboard_order = dashboard_order

        macro.update_timestamp()
        self._commit({**self._macros, macro_id: macro})
        _LOG.info("Updated macro: %s", macro_id)
        return macro

    # ------------------------------------------------------------------
    # Phase 7: surface-visibility helpers
    # ------------------------------------------------------------------

    def toggle_favorite(self, macro_id: str) -> CecMacro | None:
        """Toggle the favorite flag. Returns the updated macro, or None."""
        macro = self._macros.get(macro_id)
        if macro is None:
            return None
        return self.update_macro(macro_id, favorite=not macro.favorite)

    def toggle_dashboard_visible(self, macro_id: str) -> CecMacro | None:
        """Toggle the dashboard_visible flag. Returns the updated macro."""
        macro = self._macros.get(macro_id)
        if macro is None:
            return None
        return self.update_macro(macro_id, dashboard_visible=not macro.dashboard_visible)

    def list_favorites(self) -> list[CecMacro]:
        """Return all macros marked as favorite, sorted by name."""
        macros = [m for m in self._macros.values() if m.favorite]
        macros.sort(key=lambda m: (m.dashboard_order, m.name.lower()))
        return macros

    def delete_macro(self, macro_id: str) -> bool:
        """
        Delete a macro.

        :param macro_id: Macro identifier
        :return: True if deleted, False if not found
        """
        if macro_id in self._macros:
            macros = self._macros.copy()
            del macros[macro_id]
            self._commit(macros)
            _LOG.info("Deleted macro: %s", macro_id)
            return True
        return False

    # -------------------------------------------------------------------------
    # Execution
    # -------------------------------------------------------------------------

    def _parse_target(self, target: str) -> tuple[str, int]:
        """
        Parse a target string into type and port.

        :param target: Target string like "input_1" or "output_2"
        :return: Tuple of (type, port) e.g., ("input", 1)
        """
        parts = target.split("_")
        if len(parts) != 2:
            raise ValueError(f"Invalid target format: {target}")

        target_type = parts[0]
        if target_type not in ("input", "output"):
            raise ValueError(f"Invalid target type: {target_type}")

        try:
            port = int(parts[1])
            if port < 1 or port > 8:
                raise ValueError(f"Port out of range: {port}")
        except ValueError:
            raise ValueError(f"Invalid port number: {parts[1]}")

        return target_type, port

    async def execute_macro(
        self,
        macro_id: str,
        continue_on_error: bool | None = None,
        timeout_s: float = 300.0,
    ) -> dict[str, Any]:
        """
        Execute a macro.

        :param macro_id: Macro identifier
        :param continue_on_error: Override the saved policy; None uses the macro's policy
        :param timeout_s: Overall execution timeout in seconds (default 300s)
        :return: Execution result with success status and details
        """
        macro = self._macros.get(macro_id)
        if macro is None:
            return {
                "success": False,
                "error": f"Macro not found: {macro_id}",
            }

        if self._cec_sender is None:
            return {
                "success": False,
                "error": "CEC sender not configured",
            }

        if continue_on_error is None:
            continue_on_error = macro.continue_on_error

        _LOG.info("Executing macro: %s (%s)", macro.name, macro_id)

        results = []
        total_steps = len(macro.steps)

        try:
            async with asyncio.timeout(timeout_s):
                for i, step in enumerate(macro.steps):
                    step_result = {
                        "step": i + 1,
                        "command": step.command,
                        "targets": step.targets,
                        "success": True,
                        "errors": [],
                    }

                    # Send command to each target
                    for target in step.targets:
                        try:
                            try:
                                target_type, port = self._parse_target(target)
                            except ValueError as ex:
                                # Target validation is an expected user-facing
                                # refusal, distinct from an unexpected sender error.
                                step_result["success"] = False
                                step_result["errors"].append(f"Error sending to {target}: {ex}")
                                continue
                            success = await self._cec_sender(target_type, port, step.command)
                            if not success:
                                step_result["success"] = False
                                step_result["errors"].append(f"Failed to send {step.command} to {target}")
                        except Exception as ex:
                            message, _ = safe_action_error(ex, f"Macro {macro_id} sending to {target}", logger=_LOG)
                            step_result["success"] = False
                            step_result["errors"].append(f"Error sending to {target}: {message}")

                    results.append(step_result)

                    # Halt if step failed and continue_on_error is False
                    if not step_result["success"] and not continue_on_error:
                        _LOG.info("Macro %s halted at step %d due to failure", macro_id, i + 1)
                        return {
                            "success": False,
                            "macro_id": macro_id,
                            "macro_name": macro.name,
                            "halted_at_step": i + 1,
                            "steps_executed": len(results),
                            "results": results,
                        }

                    # Apply delay if specified and not the last step
                    if step.delay_ms > 0 and i < total_steps - 1:
                        await asyncio.sleep(step.delay_ms / 1000.0)
        except TimeoutError:
            _LOG.warning("Macro %s timed out after %ds", macro_id, timeout_s)
            return {
                "success": False,
                "error": f"Macro execution timed out after {timeout_s}s",
                "results": results,
            }

        # Determine overall success
        all_success = all(r["success"] for r in results)

        _LOG.info("Macro %s completed: %s", macro_id, "success" if all_success else "partial failure")

        return {
            "success": all_success,
            "macro_id": macro_id,
            "macro_name": macro.name,
            "steps_executed": len(results),
            "results": results,
        }

    async def test_macro(self, macro_id: str) -> dict[str, Any]:
        """
        Test a macro (dry run - doesn't actually send commands).

        :param macro_id: Macro identifier
        :return: Test result with validation info
        """
        macro = self._macros.get(macro_id)
        if macro is None:
            return {
                "success": False,
                "error": f"Macro not found: {macro_id}",
            }

        issues = []

        for i, step in enumerate(macro.steps):
            # Validate command
            if not step.command:
                issues.append(f"Step {i + 1}: Missing command")

            # Validate targets
            if not step.targets:
                issues.append(f"Step {i + 1}: No targets specified")

            for target in step.targets:
                try:
                    self._parse_target(target)
                except ValueError as ex:
                    issues.append(f"Step {i + 1}: {str(ex)}")

        return {
            "success": len(issues) == 0,
            "macro_id": macro_id,
            "macro_name": macro.name,
            "step_count": len(macro.steps),
            "issues": issues,
            "estimated_duration_ms": sum(s.delay_ms for s in macro.steps),
        }
