from dataclasses import dataclass
import os

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    app_env: str = os.getenv("APP_ENV", "development")
    cors_origins: str = os.getenv(
        "CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    )
    space_track_identity: str = os.getenv("SPACE_TRACK_IDENTITY", "")
    space_track_password: str = os.getenv("SPACE_TRACK_PASSWORD", "")
    discos_token: str = os.getenv("DISCOS_TOKEN", "")
    nasa_api_key: str = os.getenv("NASA_API_KEY", "DEMO_KEY")

    def cors_origins_list(self) -> list[str]:
        # A browser Origin header never ends in a slash, so a
        # configured "https://example.com/" matched nothing and
        # that origin silently failed CORS. Strip the slash (an
        # entry that is only slashes is no origin at all) and list
        # a repeated origin once, first spelling wins.
        origins = (
            origin.strip().rstrip("/")
            for origin in self.cors_origins.split(",")
        )
        return list(dict.fromkeys(origin for origin in origins if origin))

    def has_space_track_credentials(self) -> bool:
        return bool(self.space_track_identity and self.space_track_password)

    def has_discos_credentials(self) -> bool:
        return bool(self.discos_token)


settings = Settings()
