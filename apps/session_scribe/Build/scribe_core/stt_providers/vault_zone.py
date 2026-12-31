"""
scribe_core/stt_providers/vault_zone.py

Additive encrypted "providers" zone inside Vault v2:
  - Zone key header: <vault_dir>/zone_providers.hdr
    (fresh 32-byte random key wrapped under K_master via AES-256-GCM with AAD=b"zone_providers",
    mirroring zone_identity.hdr and zone_biometric.hdr exactly — zero changes to vault.hdr!).
  - Lazy creation on first write so pre-change vaults open completely unchanged.
  - One-time encrypted-as-is backup copy next to the vault before first zone write:
    <vault_parent>/backup_before_providers_<YYYYMMDD_HHMMSS>/
  - Every file written atomically, immediately re-read & decrypted to verify;
    on any failure newly-created partial files are removed so the vault stays untouched.
  - Encrypted records under <vault_dir>/zone_providers/:
      providers.keys.enc      (AAD: b"zone_providers:keys")
      providers.settings.enc  (AAD: b"zone_providers:settings")
      providers.pin.enc       (AAD: b"zone_providers:pin")      -- Argon2id hash + salt (NO plaintext PIN)
      providers.throttle.enc  (AAD: b"zone_providers:throttle") -- 5 wrong tries -> 15 min lockout
  - Keyed-HMAC audit log events (target_id="SYSTEM", zero keys, zero key lengths, zero PINs):
      PROVIDER_KEY_ADDED, PROVIDER_KEY_REMOVED, PROVIDER_KEY_REPLACED,
      KEY_PREVIEW_SHOWN, PIN_SET, PIN_CHANGED, PIN_FAILED, PIN_LOCKED, EVENT_PROVIDER_SET.
  - Per-event provider choice saved in manifest.json (names only, atomic + backup, keeps manifest_uuid).
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from scribe_core.vault_crypto import (
    AES_KEY_LEN,
    ARGON2_SALT_LEN,
    DEFAULT_ARGON2_MEMORY_COST_KIB,
    DEFAULT_ARGON2_PARALLELISM,
    DEFAULT_ARGON2_TIME_COST,
    TamperError,
    VaultCryptoError,
    aes_gcm_decrypt,
    aes_gcm_encrypt,
    atomic_write_bytes,
    derive_argon2id_key,
    zero_buffer,
)
from .base import mask_api_keys
from .keystore import LOCAL_FALLBACK_MODEL_ID, ProviderKeyStore, get_key_store

ZONE_HDR_FILENAME = "zone_providers.hdr"
ZONE_DIR_NAME = "zone_providers"
KEYS_FILENAME = "providers.keys.enc"
SETTINGS_FILENAME = "providers.settings.enc"
PIN_FILENAME = "providers.pin.enc"
THROTTLE_FILENAME = "providers.throttle.enc"

AAD_ZONE_KEY = b"zone_providers"
AAD_KEYS = b"zone_providers:keys"
AAD_SETTINGS = b"zone_providers:settings"
AAD_PIN = b"zone_providers:pin"
AAD_THROTTLE = b"zone_providers:throttle"

PIN_MAX_ATTEMPTS = 5
PIN_LOCKOUT_SECONDS = 15 * 60  # 15 minutes
_PIN_RE = re.compile(r"^\d{6}$")

# Lighter Argon2id defaults only when vault itself is initialized with low test cost
_PROD_PIN_TIME_COST = 4
_PROD_PIN_MEM_KIB = 65536  # 64 MiB
_PROD_PIN_PARALLELISM = 2


def format_preview_key(raw_key: str) -> str:
    """
    Format a key strictly for the PIN-protected temporary preview:
      - len < 12: last 4 chars only (e.g. '••••cab9')
      - len >= 12: first 2 + bullets + last 4 (max 6 visible chars, e.g. 'sk•••••••••••cab9')
    """
    k = (raw_key or "").strip()
    if not k:
        return ""
    if len(k) < 12:
        if len(k) <= 4:
            return "••••"
        return f"••••{k[-4:]}"
    dots = "•" * min(12, max(6, len(k) - 6))
    return f"{k[:2]}{dots}{k[-4:]}"


def validate_pin_format(pin: str) -> Tuple[bool, str]:
    p = (pin or "").strip()
    if not _PIN_RE.match(p):
        return False, "PIN must be exactly 6 digits (0-9)."
    return True, ""


def get_event_provider_config(event_root: str) -> Optional[Dict[str, Any]]:
    """Read per-event transcription provider choice (names only) from manifest.json."""
    if not event_root:
        return None
    mpath = os.path.join(event_root, "scribe", "manifest.json")
    if not os.path.isfile(mpath):
        return None
    try:
        with open(mpath, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        cfg = data.get("transcription_provider")
        if not isinstance(cfg, dict) or not cfg.get("model_id"):
            return None
        return {
            "provider_id": str(cfg.get("provider_id") or "local"),
            "model_id": str(cfg.get("model_id") or LOCAL_FALLBACK_MODEL_ID),
            "fallback_order": [str(x) for x in cfg.get("fallback_order", []) if isinstance(x, str)],
            "updated_utc": str(cfg.get("updated_utc") or ""),
        }
    except Exception:
        return None


class ProvidersVaultZone:
    """
    Encrypted per-vault storage for API keys, provider consent/defaults,
    fallback order, 6-digit Argon2id PIN hash, and persisted wrong-PIN throttle.
    """

    def __init__(
        self,
        vault: Any,
        fallback_keystore: Optional[ProviderKeyStore] = None,
        clock_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.vault = vault
        self.fallback_keystore = fallback_keystore or get_key_store()
        self._clock = clock_fn or time.time
        self._lock = threading.RLock()

    @property
    def vault_dir(self) -> str:
        return os.path.abspath(self.vault.vault_dir)

    @property
    def zone_hdr_path(self) -> str:
        return os.path.join(self.vault_dir, ZONE_HDR_FILENAME)

    @property
    def zone_dir(self) -> str:
        return os.path.join(self.vault_dir, ZONE_DIR_NAME)

    @property
    def keys_path(self) -> str:
        return os.path.join(self.zone_dir, KEYS_FILENAME)

    @property
    def settings_path(self) -> str:
        return os.path.join(self.zone_dir, SETTINGS_FILENAME)

    @property
    def pin_path(self) -> str:
        return os.path.join(self.zone_dir, PIN_FILENAME)

    @property
    def throttle_path(self) -> str:
        return os.path.join(self.zone_dir, THROTTLE_FILENAME)

    def _require_unlocked(self) -> None:
        if self.vault is None or not self.vault.is_unlocked():
            raise PermissionError("Voice Vault is locked. Unlock the vault to access API keys.")

    def _get_master_key(self) -> bytes:
        self._require_unlocked()
        return self.vault._hierarchy.get_master_key_bytes()

    def _pin_kdf_params(self) -> Tuple[int, int, int]:
        # Match vault test-cost calibration when running synthetic fast tests
        tc = int(getattr(self.vault, "time_cost", DEFAULT_ARGON2_TIME_COST))
        mc = int(getattr(self.vault, "memory_cost", DEFAULT_ARGON2_MEMORY_COST_KIB))
        pc = int(getattr(self.vault, "parallelism", DEFAULT_ARGON2_PARALLELISM))
        if tc <= 2 and mc <= 8192:
            return max(1, tc), max(1024, mc), max(1, pc)
        return _PROD_PIN_TIME_COST, _PROD_PIN_MEM_KIB, _PROD_PIN_PARALLELISM

    def _audit(self, action: str, details: Optional[Dict[str, Any]] = None) -> None:
        """Append non-secret metadata to the keyed-HMAC audit log."""
        try:
            audit_key = self.vault._hierarchy.get_audit_mac_key()
            safe_details: Dict[str, Any] = {}
            for k, v in (details or {}).items():
                if any(bad in k.lower() for bad in ("key", "secret", "pin", "passphrase", "len", "length", "token")):
                    continue
                safe_details[k] = mask_api_keys(str(v)) if isinstance(v, str) else v
            self.vault.get_audit_log().append_entry(
                audit_key=audit_key,
                action=action,
                target_id="SYSTEM",
                details=safe_details,
            )
        except Exception:
            pass

    def exists_on_disk(self) -> bool:
        return os.path.isfile(self.zone_hdr_path)

    def _backup_vault_before_first_write(self) -> str:
        parent = os.path.dirname(self.vault_dir)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = os.path.join(parent, f"backup_before_providers_{stamp}")
        n = 1
        while os.path.exists(backup_dir):
            backup_dir = os.path.join(parent, f"backup_before_providers_{stamp}_{n}")
            n += 1
        shutil.copytree(self.vault_dir, backup_dir)
        return backup_dir

    def _get_zone_key(self, create_if_missing: bool = False) -> Optional[bytearray]:
        master = self._get_master_key()
        if os.path.isfile(self.zone_hdr_path):
            with open(self.zone_hdr_path, "rb") as fh:
                blob = fh.read()
            raw = aes_gcm_decrypt(master, blob, aad=AAD_ZONE_KEY)
            return bytearray(raw)
        if not create_if_missing:
            return None
        # First write into a pre-change vault: make encrypted-as-is backup copy first!
        self._backup_vault_before_first_write()
        new_key = secrets.token_bytes(AES_KEY_LEN)
        wrapped = aes_gcm_encrypt(master, new_key, aad=AAD_ZONE_KEY)
        created_dir = not os.path.isdir(self.zone_dir)
        try:
            os.makedirs(self.zone_dir, exist_ok=True)
            atomic_write_bytes(self.zone_hdr_path, wrapped)
            # Re-read & verify immediately
            with open(self.zone_hdr_path, "rb") as fh:
                verify_blob = fh.read()
            verify_raw = aes_gcm_decrypt(master, verify_blob, aad=AAD_ZONE_KEY)
            if not hmac.compare_digest(verify_raw, new_key):
                raise TamperError("Providers zone header verification failed.")
            return bytearray(new_key)
        except Exception:
            if os.path.isfile(self.zone_hdr_path):
                try:
                    os.remove(self.zone_hdr_path)
                except OSError:
                    pass
            if created_dir and os.path.isdir(self.zone_dir):
                shutil.rmtree(self.zone_dir, ignore_errors=True)
            raise

    def _read_json_record(self, path: str, aad: bytes) -> Dict[str, Any]:
        self._require_unlocked()
        if not os.path.isfile(path) or not os.path.isfile(self.zone_hdr_path):
            return {}
        zk = self._get_zone_key(create_if_missing=False)
        if zk is None:
            return {}
        try:
            with open(path, "rb") as fh:
                blob = fh.read()
            pt = aes_gcm_decrypt(bytes(zk), blob, aad=aad)
            data = json.loads(pt.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        finally:
            zero_buffer(zk)

    def _write_json_record(self, path: str, aad: bytes, payload: Dict[str, Any]) -> None:
        self._require_unlocked()
        zk = self._get_zone_key(create_if_missing=True)
        assert zk is not None
        prev_bytes: Optional[bytes] = None
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                prev_bytes = fh.read()
        try:
            os.makedirs(self.zone_dir, exist_ok=True)
            raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
            enc = aes_gcm_encrypt(bytes(zk), raw, aad=aad)
            atomic_write_bytes(path, enc)
            # Re-read & verify round-trip
            with open(path, "rb") as fh:
                chk_blob = fh.read()
            chk_pt = aes_gcm_decrypt(bytes(zk), chk_blob, aad=aad)
            if json.loads(chk_pt.decode("utf-8")) != payload:
                raise TamperError(f"Round-trip verification failed for {os.path.basename(path)}.")
        except Exception:
            if prev_bytes is not None:
                try:
                    atomic_write_bytes(path, prev_bytes)
                except Exception:
                    pass
            elif os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise
        finally:
            zero_buffer(zk)

    # ------------------------------------------------------------------
    # API Keys CRUD (never stored in plaintext, never logged)
    # ------------------------------------------------------------------

    def list_vault_key_meta(self) -> Dict[str, Dict[str, str]]:
        """Return {provider_id: {'label': ..., 'added_utc': ...}} (NO key material)."""
        with self._lock:
            rec = self._read_json_record(self.keys_path, AAD_KEYS)
        out: Dict[str, Dict[str, str]] = {}
        for pid, entry in rec.items():
            if isinstance(entry, dict) and entry.get("api_key"):
                out[pid] = {
                    "label": str(entry.get("label") or pid),
                    "added_utc": str(entry.get("added_utc") or ""),
                }
        return out

    def get_key_source(self, provider_id: str) -> str:
        """Return 'vault' | 'env' | 'dpapi' | 'none' (requires unlocked vault for 'vault')."""
        pid = (provider_id or "").strip().lower()
        if self.vault is not None and self.vault.is_unlocked():
            with self._lock:
                rec = self._read_json_record(self.keys_path, AAD_KEYS)
            entry = rec.get(pid)
            if isinstance(entry, dict) and entry.get("api_key"):
                return "vault"
        _k, src, _m4 = self.fallback_keystore.get_api_key_info(pid)
        if src == "env":
            return "env"
        if src == "dpapi":
            return "dpapi"
        return "none"

    def get_api_key_bytearray(self, provider_id: str) -> Tuple[bytearray, str]:
        """
        Return (mutable_bytearray_key, source) where source is 'vault' | 'dpapi' | 'env' | 'none'.
        Callers should call zero_buffer() on the returned bytearray once used.
        """
        pid = (provider_id or "").strip().lower()
        if self.vault is not None and self.vault.is_unlocked():
            with self._lock:
                rec = self._read_json_record(self.keys_path, AAD_KEYS)
            entry = rec.get(pid)
            if isinstance(entry, dict) and entry.get("api_key"):
                return bytearray(str(entry["api_key"]).strip().encode("utf-8")), "vault"
        key, src, _m4 = self.fallback_keystore.get_api_key_info(pid)
        if key:
            return bytearray(key.encode("utf-8")), src
        return bytearray(), "none"

    def get_api_key(self, provider_id: str) -> str:
        buf, _src = self.get_api_key_bytearray(provider_id)
        try:
            return buf.decode("utf-8")
        finally:
            zero_buffer(buf)

    def set_api_key(self, provider_id: str, api_key: str, label: str = "") -> None:
        pid = (provider_id or "").strip().lower()
        clean = (api_key or "").strip()
        if not pid:
            raise ValueError("provider_id is required.")
        if not clean:
            raise ValueError("API key cannot be empty.")
        with self._lock:
            rec = self._read_json_record(self.keys_path, AAD_KEYS)
            is_replace = pid in rec and bool(rec[pid].get("api_key"))
            rec[pid] = {
                "api_key": clean,
                "label": label.strip() or pid,
                "added_utc": datetime.now(timezone.utc).isoformat(),
            }
            self._write_json_record(self.keys_path, AAD_KEYS, rec)
        self._audit("PROVIDER_KEY_REPLACED" if is_replace else "PROVIDER_KEY_ADDED", {"provider": pid})

    def remove_api_key(self, provider_id: str) -> bool:
        pid = (provider_id or "").strip().lower()
        with self._lock:
            rec = self._read_json_record(self.keys_path, AAD_KEYS)
            if pid not in rec:
                return False
            rec.pop(pid, None)
            self._write_json_record(self.keys_path, AAD_KEYS, rec)
        self._audit("PROVIDER_KEY_REMOVED", {"provider": pid})
        return True

    def import_from_fallback(self, provider_id: str) -> Tuple[bool, str]:
        """
        Copy a key found in Build\\.env or the old DPAPI file into the encrypted vault.
        NEVER modifies or deletes the original source!
        """
        pid = (provider_id or "").strip().lower()
        self._require_unlocked()
        key, src, _m4 = self.fallback_keystore.get_api_key_info(pid)
        if not key or src == "none":
            return False, f"No fallback key found for {pid}."
        self.set_api_key(pid, key, label=f"{pid} (imported from {src})")
        return True, f"Imported {pid} key from {src} into vault. Original source was left untouched."

    # ------------------------------------------------------------------
    # Provider Settings inside Vault (allow-audio OFF by default, default model, fallback)
    # ------------------------------------------------------------------

    def _get_settings(self) -> Dict[str, Any]:
        if self.vault is None or not self.vault.is_unlocked():
            return {}
        with self._lock:
            return self._read_json_record(self.settings_path, AAD_SETTINGS)

    def _save_settings(self, data: Dict[str, Any]) -> None:
        with self._lock:
            self._write_json_record(self.settings_path, AAD_SETTINGS, data)

    def is_provider_allowed(self, provider_id: str) -> bool:
        pid = (provider_id or "").strip().lower()
        if pid == "local":
            return True
        if self.vault is not None and self.vault.is_unlocked() and self.exists_on_disk():
            s = self._get_settings()
            if isinstance(s.get("allow_audio"), dict) and pid in s["allow_audio"]:
                return bool(s["allow_audio"][pid])
        return self.fallback_keystore.is_provider_allowed(pid)

    def set_provider_allowed(self, provider_id: str, allowed: bool) -> None:
        pid = (provider_id or "").strip().lower()
        if pid == "local":
            return
        with self._lock:
            s = self._get_settings()
            allow = dict(s.get("allow_audio", {}))
            allow[pid] = bool(allowed)
            s["allow_audio"] = allow
            if not allowed and isinstance(s.get("fallback_order"), list):
                s["fallback_order"] = ProviderKeyStore._normalize_fallback_order(s["fallback_order"], allow)
            self._save_settings(s)

    def get_default_model(self) -> Optional[str]:
        if self.vault is not None and self.vault.is_unlocked() and self.exists_on_disk():
            val = self._get_settings().get("default_model")
            if val:
                return str(val).strip()
        return self.fallback_keystore.get_default_model()

    def set_default_model(self, model_id: Optional[str]) -> None:
        with self._lock:
            s = self._get_settings()
            if model_id:
                s["default_model"] = str(model_id).strip()
            else:
                s.pop("default_model", None)
            self._save_settings(s)

    def get_fallback_order(self) -> List[str]:
        if self.vault is not None and self.vault.is_unlocked() and self.exists_on_disk():
            s = self._get_settings()
            raw = s.get("fallback_order", [])
            allow = s.get("allow_audio", {})
            if isinstance(raw, list):
                return ProviderKeyStore._normalize_fallback_order(raw, allow)
        return self.fallback_keystore.get_fallback_order()

    def set_fallback_order(self, order: Sequence[str]) -> List[str]:
        with self._lock:
            s = self._get_settings()
            allow = dict(s.get("allow_audio", {}))
            norm = ProviderKeyStore._normalize_fallback_order(order, allow)
            s["fallback_order"] = norm
            self._save_settings(s)
        return norm

    def get_provider_endpoint(self, provider_id: str) -> str:
        pid = (provider_id or "").strip().lower()
        if self.vault is not None and self.vault.is_unlocked() and self.exists_on_disk():
            eps = self._get_settings().get("endpoints", {})
            if isinstance(eps, dict) and eps.get(pid):
                return str(eps[pid]).strip()
        return self.fallback_keystore.get_provider_endpoint(pid)

    def set_provider_endpoint(self, provider_id: str, endpoint: str) -> None:
        pid = (provider_id or "").strip().lower()
        with self._lock:
            s = self._get_settings()
            eps = dict(s.get("endpoints", {}))
            ep = (endpoint or "").strip()
            if ep:
                eps[pid] = ep
            else:
                eps.pop(pid, None)
            s["endpoints"] = eps
            self._save_settings(s)

    # ------------------------------------------------------------------
    # 6-digit Preview PIN (Argon2id hash inside vault + persisted throttle)
    # ------------------------------------------------------------------

    def is_pin_set(self) -> bool:
        self._require_unlocked()
        with self._lock:
            rec = self._read_json_record(self.pin_path, AAD_PIN)
        return bool(rec.get("salt_b64") and rec.get("hash_b64"))

    def set_pin(self, pin: str) -> Tuple[bool, str]:
        self._require_unlocked()
        if self.is_pin_set():
            return False, "PIN is already set. Use Change PIN with your vault passphrase."
        ok, err = validate_pin_format(pin)
        if not ok:
            return False, err
        salt = secrets.token_bytes(ARGON2_SALT_LEN)
        tc, mc, pc = self._pin_kdf_params()
        digest = derive_argon2id_key(pin.strip(), salt, time_cost=tc, memory_cost_kib=mc, parallelism=pc)
        payload = {
            "salt_b64": base64.b64encode(salt).decode("ascii"),
            "hash_b64": base64.b64encode(digest).decode("ascii"),
            "time_cost": tc,
            "memory_cost_kib": mc,
            "parallelism": pc,
            "set_utc": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._write_json_record(self.pin_path, AAD_PIN, payload)
            self._write_json_record(self.throttle_path, AAD_THROTTLE, {"failed_attempts": 0, "locked_until_epoch": 0.0})
        self._audit("PIN_SET", {"scope": "preview"})
        return True, "6-digit preview PIN saved inside vault."

    def change_pin(self, vault_passphrase: str, new_pin: str) -> Tuple[bool, str]:
        """Changing the PIN requires the vault passphrase (no TOTP)."""
        self._require_unlocked()
        ok, err = validate_pin_format(new_pin)
        if not ok:
            return False, err
        # Verify vault passphrase against header (does not touch existing vault keys/throttle)
        try:
            from scribe_core.key_hierarchy import KeyHierarchyManager

            verifier = KeyHierarchyManager(self.vault_dir)
            verifier.unlock_vault(vault_passphrase)
            verifier.lock_vault()
        except Exception:
            return False, "Vault passphrase was incorrect."

        salt = secrets.token_bytes(ARGON2_SALT_LEN)
        tc, mc, pc = self._pin_kdf_params()
        digest = derive_argon2id_key(new_pin.strip(), salt, time_cost=tc, memory_cost_kib=mc, parallelism=pc)
        payload = {
            "salt_b64": base64.b64encode(salt).decode("ascii"),
            "hash_b64": base64.b64encode(digest).decode("ascii"),
            "time_cost": tc,
            "memory_cost_kib": mc,
            "parallelism": pc,
            "set_utc": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._write_json_record(self.pin_path, AAD_PIN, payload)
            self._write_json_record(self.throttle_path, AAD_THROTTLE, {"failed_attempts": 0, "locked_until_epoch": 0.0})
        self._audit("PIN_CHANGED", {"scope": "preview"})
        return True, "Preview PIN changed."

    def get_pin_lockout_remaining_sec(self) -> int:
        self._require_unlocked()
        with self._lock:
            th = self._read_json_record(self.throttle_path, AAD_THROTTLE)
        until = float(th.get("locked_until_epoch", 0.0) or 0.0)
        rem = until - self._clock()
        return max(0, int(round(rem))) if rem > 0 else 0

    def verify_pin(self, pin: str) -> Tuple[bool, str, int]:
        """
        Verify *pin* against stored Argon2id hash.
        Returns (ok, message, lockout_remaining_sec).
        5 consecutive wrong attempts lock preview for 15 minutes (persisted inside vault).
        """
        self._require_unlocked()
        rem = self.get_pin_lockout_remaining_sec()
        if rem > 0:
            mins = max(1, (rem + 59) // 60)
            return False, f"Preview locked after too many wrong PINs. Try again in {mins} min ({rem} s).", rem

        with self._lock:
            rec = self._read_json_record(self.pin_path, AAD_PIN)
            if not rec.get("salt_b64") or not rec.get("hash_b64"):
                return False, "No preview PIN is set yet.", 0

            ok_fmt, _ = validate_pin_format(pin)
            matched = False
            if ok_fmt:
                salt = base64.b64decode(rec["salt_b64"])
                expected = base64.b64decode(rec["hash_b64"])
                got = derive_argon2id_key(
                    pin.strip(),
                    salt,
                    time_cost=int(rec.get("time_cost", _PROD_PIN_TIME_COST)),
                    memory_cost_kib=int(rec.get("memory_cost_kib", _PROD_PIN_MEM_KIB)),
                    parallelism=int(rec.get("parallelism", _PROD_PIN_PARALLELISM)),
                )
                matched = hmac.compare_digest(got, expected)

            th = self._read_json_record(self.throttle_path, AAD_THROTTLE)
            if matched:
                if th.get("failed_attempts", 0) or th.get("locked_until_epoch", 0.0):
                    self._write_json_record(self.throttle_path, AAD_THROTTLE, {"failed_attempts": 0, "locked_until_epoch": 0.0})
                return True, "PIN verified.", 0

            attempts = int(th.get("failed_attempts", 0)) + 1
            if attempts >= PIN_MAX_ATTEMPTS:
                until = self._clock() + PIN_LOCKOUT_SECONDS
                self._write_json_record(
                    self.throttle_path,
                    AAD_THROTTLE,
                    {"failed_attempts": attempts, "locked_until_epoch": until},
                )
                self._audit("PIN_LOCKED", {"attempts": attempts, "lockout_sec": PIN_LOCKOUT_SECONDS})
                return False, f"Too many wrong PINs ({PIN_MAX_ATTEMPTS}). Preview locked for 15 minutes.", PIN_LOCKOUT_SECONDS

            self._write_json_record(
                self.throttle_path,
                AAD_THROTTLE,
                {"failed_attempts": attempts, "locked_until_epoch": 0.0},
            )
            left = PIN_MAX_ATTEMPTS - attempts
            self._audit("PIN_FAILED", {"attempts": attempts})
            return False, f"Incorrect PIN. {left} attempt(s) left before 15-minute lockout.", 0

    def reveal_key_preview(self, provider_id: str, pin: str) -> Tuple[bool, str, str, int]:
        """
        Verify PIN and return (ok, masked_preview, message, lockout_remaining_sec).
        Never returns full key, logs KEY_PREVIEW_SHOWN with provider ID only.
        """
        self._require_unlocked()
        ok, msg, lock_rem = self.verify_pin(pin)
        if not ok:
            return False, "", msg, lock_rem
        buf, src = self.get_api_key_bytearray(provider_id)
        try:
            if not buf:
                return False, "", f"No API key found for {provider_id}.", 0
            preview = format_preview_key(buf.decode("utf-8"))
        finally:
            zero_buffer(buf)
        self._audit("KEY_PREVIEW_SHOWN", {"provider": provider_id, "source": src})
        return True, preview, "Preview unlocked for 10 seconds.", 0

    # ------------------------------------------------------------------
    # Per-Event Provider Choice (manifest.json — names only, NEVER keys)
    # ------------------------------------------------------------------

    def set_event_provider_config(
        self,
        event_root: str,
        provider_id: str,
        model_id: str,
        fallback_order: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Save event provider choice inside manifest.json atomically with backup; preserves manifest_uuid."""
        self._require_unlocked()
        if not event_root or not os.path.isdir(event_root):
            raise FileNotFoundError(f"Event folder not found: {event_root}")
        scribe_dir = os.path.join(event_root, "scribe")
        mpath = os.path.join(scribe_dir, "manifest.json")
        if not os.path.isfile(mpath):
            raise FileNotFoundError("Save the manifest in Stage 2 first.")

        with open(mpath, "r", encoding="utf-8") as fh:
            data = json.load(fh)

        pid = (provider_id or "local").strip().lower()
        mid = (model_id or LOCAL_FALLBACK_MODEL_ID).strip()
        # Filter fallback list to allowed providers only, always ending with local Whisper
        allow_map = {p: self.is_provider_allowed(p) for p in ("openai", "groq", "deepgram", "nvidia")}
        allow_map["local"] = True
        raw_fb = list(fallback_order) if fallback_order is not None else self.get_fallback_order()
        norm_fb = ProviderKeyStore._normalize_fallback_order(raw_fb, allow_map)

        cfg = {
            "provider_id": pid,
            "model_id": mid,
            "fallback_order": norm_fb,
            "updated_utc": datetime.now(timezone.utc).isoformat(),
        }
        data["transcription_provider"] = cfg

        # Backup existing manifest before atomic replace
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak_path = os.path.join(scribe_dir, f"manifest.bak.{stamp}.json")
        shutil.copy2(mpath, bak_path)

        tmp_path = f"{mpath}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp_path, mpath)

        event_id = str(data.get("event_id") or data.get("manifest_uuid") or os.path.basename(event_root))
        self._audit("EVENT_PROVIDER_SET", {"event_id": event_id, "provider": pid, "model": mid})
        return cfg
