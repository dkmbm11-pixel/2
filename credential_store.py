# -*- coding: utf-8 -*-
"""Windows DPAPI-backed local storage for Binance and GitHub credentials."""
from __future__ import annotations

import ctypes
import os
import tempfile
from ctypes import wintypes
from pathlib import Path


class CredentialStoreError(RuntimeError):
    """Raised when a local encrypted credential cannot be read or written."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _credential_path(filename: str) -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise CredentialStoreError("Windows LOCALAPPDATA is not available.")
    return Path(local_app_data) / "BTC_Liquidity_Hunter" / filename


def credential_file_path() -> Path:
    """Return the encrypted Binance API key path."""
    return _credential_path("binance_api_key.dpapi")


def github_token_file_path() -> Path:
    """Return the encrypted GitHub upload token path."""
    return _credential_path("github_upload_token.dpapi")


def _make_blob(data: bytes):
    buffer = ctypes.create_string_buffer(data)
    blob = _DATA_BLOB(
        len(data),
        ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)),
    )
    return blob, buffer


def _protect(data: bytes, description="BTC Liquidity Hunter credential") -> bytes:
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
        description,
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


def _save_encrypted(value: str, path: Path, description: str, label: str) -> Path:
    secret = (value or "").strip()
    if not secret:
        raise CredentialStoreError("%s is empty." % label)

    encrypted = _protect(secret.encode("utf-8"), description)
    temp_name = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".credential-", suffix=".tmp", dir=str(path.parent))
        with os.fdopen(fd, "wb") as handle:
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except OSError as exc:
        raise CredentialStoreError("Could not save encrypted %s: %s" % (label, exc)) from exc
    finally:
        if temp_name:
            try:
                if os.path.exists(temp_name):
                    os.remove(temp_name)
            except OSError:
                pass
    return path


def _load_encrypted(path: Path, label: str) -> str:
    if not path.exists():
        return ""
    try:
        encrypted = path.read_bytes()
        if not encrypted:
            raise CredentialStoreError("Saved %s file is empty." % label)
        return _unprotect(encrypted).decode("utf-8").strip()
    except CredentialStoreError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise CredentialStoreError("Could not read saved %s: %s" % (label, exc)) from exc


def _delete_encrypted(path: Path, label: str) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise CredentialStoreError("Could not delete saved %s: %s" % (label, exc)) from exc


def save_api_key(api_key: str) -> Path:
    """Encrypt and save the Binance API key outside the repository."""
    return _save_encrypted(
        api_key, credential_file_path(),
        "BTC Liquidity Hunter Binance API key", "Binance API key",
    )


def load_api_key() -> str:
    """Load the Binance API key; return empty string when none exists."""
    return _load_encrypted(credential_file_path(), "Binance API key")


def delete_api_key() -> None:
    """Delete the encrypted Binance API key file."""
    _delete_encrypted(credential_file_path(), "Binance API key")


def save_github_token(token: str) -> Path:
    """Encrypt and save the GitHub token used only for report uploads."""
    return _save_encrypted(
        token, github_token_file_path(),
        "BTC Liquidity Hunter GitHub report upload token", "GitHub upload token",
    )


def load_github_token() -> str:
    """Load the GitHub report upload token; return empty string when absent."""
    return _load_encrypted(github_token_file_path(), "GitHub upload token")


def delete_github_token() -> None:
    """Delete the encrypted GitHub report upload token file."""
    _delete_encrypted(github_token_file_path(), "GitHub upload token")
