import hashlib
import hmac
import secrets

from speaking_reviewer.config import get_settings

KEY_PREFIX = "aisr_"


def generate_api_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(key: str) -> str:
    """Keyed hash (HMAC-SHA256 with the server pepper). Keys are 256-bit random, so no slow KDF is needed."""
    pepper = get_settings().key_pepper
    if not pepper:
        raise RuntimeError("AISR_KEY_PEPPER is not set")
    return hmac.new(pepper.encode(), key.encode(), hashlib.sha256).hexdigest()


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
