"""Shared protocol compatibility key between BlackboxMic server and clients."""

from blackboxmic import __version__

COMPAT_KEY = f"bbm-{__version__}"
