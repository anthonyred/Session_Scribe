"""
gui_qt/controllers/roster_controller.py

Pure-Python controller for Event Roster, Global Session Roster, and Session Config dialogs.
ZERO PySide6 imports. Never logs speaker names.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from scribe_core.event_roster_manager import EventRosterManager
from scribe_core.multi_speaker import ALLOWED_ROLES, RosterMember
from scribe_core.session_grouper import SessionInfo
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_vault import VoiceVault


class RosterController:
    """Pure-Python orchestration for Qt Roster & Session Config dialogs."""

    ALLOWED_ROLES = list(ALLOWED_ROLES)

    def __init__(self, vault: VoiceVault) -> None:
        self.vault = vault
        self.storage = VaultV2StorageEngine(vault)
        self.roster_mgr = EventRosterManager(self.storage)

    def worker_load_event_roster(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        event_id: str,
    ) -> Dict[str, Any]:
        emit_progress(35, "Loading vault profiles and event roster...")
        available = self.roster_mgr.get_available_vault_people() if self.vault.is_unlocked() else []
        roster = self.roster_mgr.load_event_roster(event_id) if (event_id and self.vault.is_unlocked()) else []
        emit_progress(100, "Loaded roster.")
        return {"available": available, "roster": roster, "unlocked": self.vault.is_unlocked()}

    def worker_save_event_roster(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        event_id: str,
        roster_items: List[Dict[str, Any]],
    ) -> Tuple[bool, str]:
        if not self.vault.is_unlocked():
            return False, "Unlock the Voice Vault to save the event roster."
        emit_progress(45, "Encrypting event alias map into Vault v2...")
        self.roster_mgr.save_event_roster(event_id, roster_items)
        emit_progress(100, "Event roster saved.")
        return True, f"Saved {len(roster_items)} speaker(s) to event roster."

    def next_alias(self, current_roster: List[Dict[str, Any]]) -> str:
        existing = [r.get("alias", "") for r in current_roster if r.get("alias")]
        return EventRosterManager.assign_next_alias(existing)

    def apply_session_config(
        self,
        session: SessionInfo,
        session_type: str,
        solo_alias: str,
        panel_host_alias: str,
        panelist_aliases: List[str],
    ) -> SessionInfo:
        """Apply Solo or Panel structure using event-roster aliases only."""
        if session_type == "panel":
            session.session_type = "panel"
            session.speaker_mode = "panel"
            session.host = {"alias": panel_host_alias, "role": "Host"} if panel_host_alias else None
            session.panelists = [
                {"alias": a, "role": "Panelist"}
                for a in panelist_aliases
                if a and a != panel_host_alias
            ]
        else:
            session.session_type = "solo"
            session.speaker_mode = "single"
            session.expected_speaker = {"alias": solo_alias, "role": "Speaker"} if solo_alias else None
            session.host = None
            session.panelists = []
        session.sync_roster_fields()
        return session

    def build_roster_member(self, name: str, role: str) -> RosterMember:
        return RosterMember(name=name.strip(), role=role if role in self.ALLOWED_ROLES else "Speaker")
