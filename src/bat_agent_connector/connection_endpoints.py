"""One bounded canonical endpoint validator for setup and source descriptors."""
from urllib.parse import urlsplit


def _parse_endpoint(value):
    if not isinstance(value, str) or any(c.isspace() for c in value) or "?" in value or "#" in value:
        raise ValueError("Invalid endpoint")
    normalized = value.rstrip("/") + "/"
    if len(normalized) > 512:
        raise ValueError("Invalid endpoint")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "wss" or not parsed.hostname or parsed.port == 0 or parsed.username or parsed.password
                or parsed.path not in {"", "/"}):
            raise ValueError
    except ValueError:
        raise ValueError("Invalid endpoint") from None
    return parsed, normalized


def setup_endpoint(value):
    parsed, normalized = _parse_endpoint(value)
    if parsed.port is None:
        raise ValueError("Invalid endpoint")
    return normalized


def endpoint_address(value):
    """Compare accepted WSS URLs by hostname and effective port, without rewriting them."""
    parsed, _ = _parse_endpoint(value)
    if parsed.username is not None or parsed.netloc.endswith(":"):
        raise ValueError("Invalid endpoint")
    return parsed.hostname.lower(), parsed.port if parsed.port is not None else 443
