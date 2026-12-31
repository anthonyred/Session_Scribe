"""
scribe_core/stt_providers/keystore.py

Windows DPAPI-encrypted API key store + non-secret provider consent/default/
fallback settings under %LOCALAPPDATA%\\SessionScribe\\providers\\ (honouring
SESSION_SCRIBE_DATA_DIR for test isolation).

Security guarantees:
- Stored OUTSIDE the repository and OUTSIDE the Voice Vault.
- Reuses vault_crypto.dpapi_protect / dpapi_unprotect (current Windows user).
- Build\\.env and os.environ remain supported as read-only fallbacks/overrides;
  this module NEVER writes or overwrites .env.
- Per-provider "Allow sending audio to this provider" consent is OFF by default
  for every cloud provider; local Whisper is always allowed.
- Optional Whisper prompt glossary sanitization strips person/speaker names.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from scribe_core.vault_crypto import dpapi_protect, dpapi_unprotect
from .base import mask_last4

PROVIDER_DPAPI_ENTROPY = b"SessionScribe_STTProviders_KeyStore_v1"
LOCAL_FALLBACK_MODEL_ID = "whisper-large-v3-turbo"

PROVIDER_ENV_VARS: Dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "groq": "GROQ_API_KEY",
    "deepgram": "DEEPGRAM_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
}


def get_providers_dir(override_dir: Optional[str] = None) -> str:
    """Resolve %LOCALAPPDATA%\\SessionScribe\\providers\\ (honouring SESSION_SCRIBE_DATA_DIR)."""
    if override_dir:
        return os.path.abspath(override_dir)
    data_dir = os.environ.get("SESSION_SCRIBE_DATA_DIR", "").strip()
    if data_dir:
        return os.path.join(os.path.abspath(data_dir), "providers")
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return os.path.join(local_app, "SessionScribe", "providers")
    return os.path.join(os.path.expanduser("~"), ".sessionscribe", "providers")


def _read_dotenv_var(var_name: str, project_root: Optional[str] = None) -> str:
    if not var_name:
        return ""
    env_val = os.environ.get(var_name, "").strip()
    if env_val:
        return env_val
    root = project_root or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env_file = os.path.join(root, ".env")
    if os.path.isfile(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as fh:
                for line in fh:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    if k.strip() == var_name:
                        return v.strip().strip('"').strip("'")
        except OSError:
            pass
    return ""


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def sanitize_glossary_prompt(
    glossary_terms: Optional[Sequence[str]],
    forbidden_names: Sequence[str] = (),
    max_chars: int = 800,
) -> str:
    """
    Build a Whisper-style technical vocabulary hint containing glossary terms ONLY.
    Removes any speaker/person names (case-insensitive substring/token match).
    """
    if not glossary_terms:
        return ""
    forbidden_tokens = set()
    forbidden_phrases = []
    for n in forbidden_names:
        s = (n or "").strip().lower()
        if not s or len(s) < 2:
            continue
        forbidden_phrases.append(s)
        for tok in re.split(r"[^a-z0-9]+", s):
            if len(tok) >= 3:
                forbidden_tokens.add(tok)

    clean: List[str] = []
    for term in glossary_terms:
        t = (term or "").strip()
        if not t:
            continue
        low = t.lower()
        if any(fp in low for fp in forbidden_phrases):
            continue
        toks = set(re.split(r"[^a-z0-9]+", low))
        if toks & forbidden_tokens:
            continue
        if t not in clean:
            clean.append(t)

    joined = ", ".join(clean)
    return joined[:max_chars]


class ProviderKeyStore:
    """Thread-safe DPAPI key store + consent + default model + fallback order."""

    def __init__(self, providers_dir: Optional[str] = None, project_root: Optional[str] = None) -> None:
        self._override_dir = providers_dir
        self._project_root = project_root
        self._lock = threading.Lock()

    @property
    def providers_dir(self) -> str:
        return get_providers_dir(self._override_dir)

    @property
    def keys_path(self) -> str:
        return os.path.join(self.providers_dir, "keys.dpapi.json")

    @property
    def settings_path(self) -> str:
        return os.path.join(self.providers_dir, "settings.json")

    # -- low-level persistence --
    def _load_keys_raw(self) -> Dict[str, str]:
        p = self.keys_path
        if not os.path.isfile(p):
            return {}
        try:
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_keys_raw(self, data: Dict[str, str]) -> None:
        _atomic_write_json(self.keys_path, data)

    def _load_settings_raw(self) -> Dict[str, Any]:
        p = self.settings_path
        if not os.path.isfile(p):
            return {}
        try:
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_settings_raw(self, data: Dict[str, Any]) -> None:
        _atomic_write_json(self.settings_path, data)

    # -- API keys (DPAPI store first, env / Build\.env fallback) --
    def set_api_key(self, provider_id: str, api_key: str) -> None:
        pid = (provider_id or "").strip().lower()
        key = (api_key or "").strip()
        if not pid:
            raise ValueError("provider_id is required")
        if not key:
            self.remove_api_key(pid)
            return
        protected = dpapi_protect(key.encode("utf-8"), entropy=PROVIDER_DPAPI_ENTROPY)
        enc_b64 = base64.b64encode(protected).decode("ascii")
        with self._lock:
            data = self._load_keys_raw()
            data[pid] = enc_b64
            self._save_keys_raw(data)

    def remove_api_key(self, provider_id: str) -> None:
        pid = (provider_id or "").strip().lower()
        with self._lock:
            data = self._load_keys_raw()
            if pid in data:
                data.pop(pid, None)
                self._save_keys_raw(data)

    def get_stored_key_only(self, provider_id: str) -> str:
        pid = (provider_id or "").strip().lower()
        with self._lock:
            enc_b64 = self._load_keys_raw().get(pid, "")
        if not enc_b64:
            return ""
        try:
            blob = base64.b64decode(enc_b64.encode("ascii"))
            raw = dpapi_unprotect(blob, entropy=PROVIDER_DPAPI_ENTROPY)
            return raw.decode("utf-8").strip()
        except Exception:
            return ""

    def get_api_key_info(self, provider_id: str) -> Tuple[str, str, str]:
        """Return (api_key, source, masked_last4). source is 'dpapi' | 'env' | 'none'."""
        pid = (provider_id or "").strip().lower()
        stored = self.get_stored_key_only(pid)
        if stored:
            return stored, "dpapi", mask_last4(stored)
        env_var = PROVIDER_ENV_VARS.get(pid, "")
        env_key = _read_dotenv_var(env_var, project_root=self._project_root) if env_var else ""
        if env_key:
            return env_key, "env", mask_last4(env_key)
        return "", "none", ""

    def get_api_key(self, provider_id: str) -> str:
        key, _src, _mask = self.get_api_key_info(provider_id)
        return key

    # -- Consent (OFF by default for every cloud provider) --
    def is_provider_allowed(self, provider_id: str) -> bool:
        pid = (provider_id or "").strip().lower()
        if pid == "local":
            return True
        with self._lock:
            consent = self._load_settings_raw().get("consent", {})
        return bool(consent.get(pid, False))

    def set_provider_allowed(self, provider_id: str, allowed: bool) -> None:
        pid = (provider_id or "").strip().lower()
        if pid == "local":
            return
        with self._lock:
            settings = self._load_settings_raw()
            consent = dict(settings.get("consent", {}))
            consent[pid] = bool(allowed)
            settings["consent"] = consent
            # Prune disallowed provider entries from fallback_order
            if not allowed and isinstance(settings.get("fallback_order"), list):
                settings["fallback_order"] = self._normalize_fallback_order(
                    settings["fallback_order"], consent
                )
            self._save_settings_raw(settings)

    def get_all_consent(self) -> Dict[str, bool]:
        with self._lock:
            raw = self._load_settings_raw().get("consent", {})
        out = {pid: bool(raw.get(pid, False)) for pid in PROVIDER_ENV_VARS}
        out["local"] = True
        return out

    # -- Saved default model --
    def get_default_model(self) -> Optional[str]:
        with self._lock:
            val = self._load_settings_raw().get("default_model")
        return str(val).strip() if val else None

    def set_default_model(self, model_id: Optional[str]) -> None:
        with self._lock:
            settings = self._load_settings_raw()
            if model_id:
                settings["default_model"] = str(model_id).strip()
            else:
                settings.pop("default_model", None)
            self._save_settings_raw(settings)

    # -- Optional non-secret endpoint override (e.g. Deepgram api.in.deepgram.com) --
    def get_provider_endpoint(self, provider_id: str) -> str:
        pid = (provider_id or "").strip().lower()
        with self._lock:
            eps = self._load_settings_raw().get("endpoints", {})
        return str(eps.get(pid, "") or "").strip()

    def set_provider_endpoint(self, provider_id: str, endpoint: str) -> None:
        pid = (provider_id or "").strip().lower()
        with self._lock:
            settings = self._load_settings_raw()
            eps = dict(settings.get("endpoints", {}))
            ep = (endpoint or "").strip()
            if ep:
                eps[pid] = ep
            else:
                eps.pop(pid, None)
            settings["endpoints"] = eps
            self._save_settings_raw(settings)

    # -- Ordered fallback list (allowed providers only, always ends with local Whisper) --
    @staticmethod
    def _normalize_fallback_order(order: Sequence[str], consent: Dict[str, bool]) -> List[str]:
        cleaned: List[str] = []
        seen = set()
        for item in order:
            s = str(item or "").strip()
            if not s or s in seen:
                continue
            if ":" in s:
                prov = s.split(":", 1)[0].strip().lower()
            elif s.startswith("whisper-"):
                prov = "local"
            else:
                prov = s.lower()
            if prov != "local" and not consent.get(prov, False):
                continue
            if prov == "local":
                continue  # always placed at the end
            seen.add(s)
            cleaned.append(s)
        cleaned.append(LOCAL_FALLBACK_MODEL_ID)
        return cleaned

    def get_fallback_order(self) -> List[str]:
        with self._lock:
            settings = self._load_settings_raw()
            raw_order = settings.get("fallback_order", [])
            consent = settings.get("consent", {})
        return self._normalize_fallback_order(raw_order if isinstance(raw_order, list) else [], consent)

    def set_fallback_order(self, order: Sequence[str]) -> List[str]:
        with self._lock:
            settings = self._load_settings_raw()
            consent = settings.get("consent", {})
            norm = self._normalize_fallback_order(order, consent)
            settings["fallback_order"] = norm
            self._save_settings_raw(settings)
        return norm


_DEFAULT_STORE: Optional[ProviderKeyStore] = None
_DEFAULT_STORE_LOCK = threading.Lock()


def get_key_store() -> ProviderKeyStore:
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = ProviderKeyStore()
        return _DEFAULT_STORE
