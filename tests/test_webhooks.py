import hashlib
import hmac
from app.api.webhooks import verify_github_signature


def test_valid_github_signature() -> None:
    secret = "test_secret_123"
    payload = b'{"action": "opened", "number": 42}'
    valid_sig = "sha256=" + hmac.new(
        secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()

    assert verify_github_signature(payload, valid_sig, secret) is True


def test_invalid_github_signature() -> None:
    secret = "test_secret_123"
    payload = b'{"action": "opened", "number": 42}'

    assert verify_github_signature(payload, "sha256=deadbeef", secret) is False
    assert verify_github_signature(payload, None, secret) is False
    assert verify_github_signature(payload, "invalid_prefix", secret) is False
