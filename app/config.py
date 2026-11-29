from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    tc: str = Field(default="30+0.3", validation_alias="MACHINEPLAY_TC")

    # `registry_host` is the public hostname engines are tagged with, and the
    # token `aud`. `registry_issuer` must match the registry's
    # `auth.token.issuer`. The key/cert pair signs tokens; each is given inline
    # or by path, and the file wins.
    registry_host: str = "registry.machineplay.org"
    registry_issuer: str = "machineplay-auth"
    registry_auth_key: str = ""
    registry_auth_key_file: Path | None = None
    # Embedded in each token's `x5c` header: distribution v3 doesn't trust
    # `kid`-only tokens against its rootcertbundle.
    registry_auth_cert: str = ""
    registry_auth_cert_file: Path | None = None
    registry_token_ttl: int = 300
    # Where the backend deletes manifests of removed engines; empty skips that.
    registry_api_url: str = ""

    mongo_url: str = "mongodb://localhost:27017"
    mongo_db: str = "machineplay"

    # Signs session cookies. MUST be overridden in production.
    secret_key: str = "dev-insecure-change-me"
    cookie_secure: bool = False

    github_client_id: str = ""
    github_client_secret: str = ""
    # Must match the GitHub OAuth app's "Authorization callback URL".
    oauth_redirect_uri: str = "http://localhost:8000/auth/github/callback"
    frontend_url: str = "http://localhost:5173"
    # Credentialed CORS needs explicit origins, never "*". The env var is a
    # JSON array.
    cors_origins: list[str] = ["http://localhost:5173", "https://machineplay.org"]


settings = Settings()
