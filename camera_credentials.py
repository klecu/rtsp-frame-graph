"""Store RTSP passwords in the operating system credential store."""

import sys
from urllib.parse import urlsplit


def credential_service(url):
    parts = urlsplit(url)
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    return f"RTSP Frame Graph ({host}:{parts.port or 554})"


def system_keyring():
    # Use a native backend directly so app credentials cannot fall back to a file.
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring
        return WinVaultKeyring()
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
        return Keyring()
    if sys.platform.startswith("linux"):
        from keyring.backends.SecretService import Keyring
        return Keyring()
    raise RuntimeError("No supported OS credential store")
