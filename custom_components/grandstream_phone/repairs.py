"""Repairs: taking over event URL slots that point at another destination."""

from __future__ import annotations

from typing import Any

from homeassistant import data_entry_flow
from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .event_urls import async_claim_slots


class TakeOverSlotsFlow(ConfirmRepairFlow):
    """Confirm, then point the handset's remaining slots here."""

    def __init__(self, entry_id: str) -> None:
        super().__init__()
        self._entry_id = entry_id

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> data_entry_flow.FlowResult:
        if user_input is None:
            return await super().async_step_confirm(user_input)
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            # The entry is gone, and with it anything to fix.
            return self.async_create_entry(data={})
        # Finishing the flow deletes the issue, so abort instead whenever the
        # slots weren't taken over: the issue stays for another try.
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded", description_placeholders=self._placeholders())
        if not await async_claim_slots(self.hass, entry, take_over=True):
            return self.async_abort(
                reason="take_over_failed", description_placeholders=self._placeholders()
            )
        return self.async_create_entry(data={})

    def _placeholders(self) -> dict[str, str] | None:
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        return dict(issue.translation_placeholders or {}) if issue else None


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    return TakeOverSlotsFlow(str((data or {}).get("entry_id", "")))
