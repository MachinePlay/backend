import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.main import app, lifespan
from app.registry import service as registry


def test_secure_cookies_require_a_real_secret_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("COOKIE_SECURE", "true")
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setenv("SECRET_KEY", "real")
    assert Settings(_env_file=None).secret_key == "real"  # type: ignore[call-arg]


async def test_prod_boot_fails_without_registry_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cookie_secure", True)
    monkeypatch.setattr(settings, "registry_auth_key", "")
    monkeypatch.setattr(settings, "registry_auth_key_file", None)
    registry.signer.cache_clear()
    with pytest.raises(RuntimeError, match="signing key not configured"):
        async with lifespan(app):
            pass
