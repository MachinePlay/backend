from pathlib import Path
from typing import Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.fields import PlayableTimeControl, TimeControl

DEV_SECRET_KEY = "dev-insecure-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    tc: PlayableTimeControl = Field(
        default=TimeControl("30+0.3"), validation_alias="MACHINEPLAY_TC"
    )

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

    # What /admin sizes with du (those that exist), and the docker daemon it
    # lists images from. The defaults are prod's.
    admin_disk_paths: list[Path] = [
        Path(p)
        for p in (
            "/nix/store",
            "/var/lib/docker",
            "/var/lib/docker-registry",
            "/var/db/mongodb",
            "/var/log/journal",
            "/var/backups/machineplay",
            "/var/cache/nginx",
            "/var/www/machineplay",
            # Before .local: node_modules is hard links into pnpm's store there.
            "/root/backend",
            "/root/frontend",
            "/root/machineplay",
            "/root/.local",
            "/root/.cache",
            "/srv",
            "/home/saegl",
        )
    ]
    docker_socket: str = "/var/run/docker.sock"

    mongo_url: str = "mongodb://localhost:27017"
    mongo_db: str = "machineplay"

    # Signs session cookies.
    secret_key: str = DEV_SECRET_KEY
    cookie_secure: bool = False

    github_client_id: str = ""
    github_client_secret: str = ""
    # Must match the GitHub OAuth app's "Authorization callback URL".
    oauth_redirect_uri: str = "http://localhost:8000/auth/github/callback"
    frontend_url: str = "http://localhost:5173"
    # Credentialed CORS needs explicit origins, never "*". The env var is a
    # JSON array.
    cors_origins: list[str] = ["http://localhost:5173", "https://machineplay.org"]

    @model_validator(mode="after")
    def _require_secret_key_in_prod(self) -> Self:
        if self.cookie_secure and self.secret_key == DEV_SECRET_KEY:
            raise ValueError("SECRET_KEY must be set when COOKIE_SECURE is on")
        return self


settings = Settings()
