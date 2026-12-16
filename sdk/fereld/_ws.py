"""WebSocket connection helper that sends credentials in a header, never in the URL."""

import websockets


def _major_version() -> int:
    try:
        return int(str(websockets.__version__).split(".")[0])
    except (AttributeError, ValueError):
        return 0


def connect_authenticated(url: str, token: str, **kwargs):
    """Opens a WebSocket with `Authorization: Bearer <token>`.

    websockets 14+ takes `additional_headers`; older releases take `extra_headers`.
    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if _major_version() >= 14:
        return websockets.connect(url, additional_headers=headers, **kwargs)
    return websockets.connect(url, extra_headers=headers, **kwargs)
