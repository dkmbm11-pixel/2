# -*- coding: utf-8 -*-
"""Windows DPAPI-backed local storage for the Binance API key."""
from __future__ import annotations

import ctypes
import os
import tempfile
from ctypes import wintypes
from pathlib import Path


class CredentialStoreError(RuntimeError):
    """Raised when the local encrypted credential cannot be read or written."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def credential_file_path() -> Path:
    """Return a per-Windows-user location outside the application/repository folder."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise CredentialStoreError("Windows LOCALAPPDATA is not available.")
    return Path(local_app_data) / "BTC_Liquidity_Hunter" / "binance_api_key.dpapi"


def _make_blob(data: bytes):
    buffer = ctypes.create_string_buffer(data)
    blob = _DATA_BLOB(
        len(data),
        ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)),
    )
    return blob, buffer


def _protect(data: bytes) -> bytes:
    """Encrypt bytes for the current Windows user with CryptProtectData."""
    if os.name != "nt":
        raise CredentialStoreError("DPAPI credential encryption is available on Windows only.")

    crypt32 = ctypes.WinDLL("Crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32", use_last_error=True)
    input_blob, input_buffer = _make_blob(data)
    output_blob = _DATA_BLOB()
    protect = crypt32.CryptProtectData
    protect.argtypes = [
        ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    protect.restype = wintypes.BOOL

    if not protect(
        ctypes.byref(input_blob),
        "BTC Liquidity Hunter Binance API key",
        None, None, None, 0x1,
        ctypes.byref(output_blob),
    ):
        raise CredentialStoreError("Windows DPAPI encryption failed: %s" % ctypes.WinError(ctypes.get_last_error()))

    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        if output_blob.pbData:
            kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))


def _unprotect(data: bytes) -> bytes:
    """Decrypt bytes only for the Windows user who protected them."""
    if os.name != "nt":
        raise CredentialStoreError("DPAPI credential decryption is available on Windows only.")

    crypt32 = ctypes.WinDLL("Crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32", use_last_error=True)
    input_blob, input_buffer = _make_blob(data)
    output_blob = _DATA_BLOB()
    unprotect = crypt32.CryptUnprotectData
    unprotect.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    unprotect.restype = wintypes.BOOL

    if not unprotect(
        ctypes.byref(input_blob),
        None, None, None, None, 0x1,
        ctypes.byref(output_blob),
    ):
        raise CredentialStoreError("Windows DPAPI decryption failed: %s" % ctypes.WinError(ctypes.get_last_error()))

    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        if output_blob.pbData:
            kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))


def save_api_key(api_key: str) -> Path:
    """Encrypt and atomically save an API key outside the repository."""
    key = (api_key or "").strip()
    if not key:
        raise CredentialStoreError("The Binance API key is empty.")

    encrypted = _protect(key.encode("utf-8"))
    path = credential_file_path()
    temp_name = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".binance-key-", suffix=".tmp", dir=str(path.parent))
        with os.fdopen(fd, "wb") as handle:
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except OSError as exc:
        raise CredentialStoreError("Could not save the encrypted Binance API key: %s" % exc) from exc
    finally:
        if temp_name:
            try:
                if os.path.exists(temp_name):
                    os.remove(temp_name)
            except OSError:
                pass
    return path


def load_api_key() -> str:
    """Load and decrypt the saved key; return an empty string when none exists."""
    path = credential_file_path()
    if not path.exists():
        return ""
    try:
        encrypted = path.read_bytes()
        if not encrypted:
            raise CredentialStoreError("The saved Binance API key file is empty.")
        return _unprotect(encrypted).decode("utf-8").strip()
    except CredentialStoreError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise CredentialStoreError("Could not read the saved Binance API key: %s" % exc) from exc


def delete_api_key() -> None:
    """Delete the saved encrypted key file, if present."""
    path = credential_file_path()
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise CredentialStoreError("Could not delete the saved Binance API key: %s" % exc) from exc
