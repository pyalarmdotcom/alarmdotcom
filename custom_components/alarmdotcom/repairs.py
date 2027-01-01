"""Confirmed cleanup for redundant Alarm.com configuration entries."""

from typing import Any

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant

from . import _recover_empty_duplicate_entry


class DuplicateEntryRepairFlow(RepairsFlow):
    """Recheck ownership and references when the user confirms cleanup."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._repair_data = data

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        """Show a confirmation without executing cleanup."""
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        """Revalidate every safety condition before confirmed removal."""
        if user_input is not None:
            entry = self.hass.config_entries.async_get_entry(self._repair_data["entry_id"])
            if entry is None:
                return self.async_create_entry(data={})
            if await _recover_empty_duplicate_entry(self.hass, entry, self._repair_data["system_id"],
                    confirmed_owner_id=self._repair_data["owner_id"]):
                return self.async_create_entry(data={})
            return self.async_abort(reason="cleanup_not_safe")
        entry = self.hass.config_entries.async_get_entry(self._repair_data["entry_id"])
        owner = self.hass.config_entries.async_get_entry(self._repair_data["owner_id"])
        return self.async_show_form(step_id="confirm",
            description_placeholders={"duplicate": entry.title if entry else "Removed entry",
                                      "owner": owner.title if owner else "Unavailable entry"})


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str,
        data: dict[str, Any] | None) -> RepairsFlow:
    """Create a confirmation flow for the exact issue, never arbitrary entries."""
    if data is None or issue_id != f"duplicate_entry_{data.get('entry_id')}":
        raise ValueError("Unknown Alarm.com repair")
    return DuplicateEntryRepairFlow(data)
