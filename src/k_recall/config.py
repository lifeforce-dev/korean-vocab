"""Application configuration and PostgreSQL URL validation."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL, make_url
from sqlalchemy.exc import ArgumentError

__all__ = [
    "ConfigurationError",
    "Settings",
    "as_async_url",
    "as_sync_url",
    "get_settings",
    "validate_test_database_url",
]

_POSTGRES_DRIVERS = {
    "postgres",
    "postgresql",
    "postgresql+asyncpg",
    "postgresql+psycopg2",
}
_SUPPORTED_QUERY_KEYS = {"application_name", "ssl", "sslmode"}
_SUPPORTED_SSL_MODES = {
    "allow",
    "disable",
    "prefer",
    "require",
    "verify-ca",
    "verify-full",
}
_REDIRECTING_QUERY_KEYS = {
    "database",
    "dbname",
    "host",
    "hostaddr",
    "port",
    "service",
    "servicefile",
    "user",
}


class ConfigurationError(ValueError):
    """Report invalid application configuration without exposing credentials."""


class Settings(BaseSettings):
    """Load server settings from environment variables and an optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str | None = Field(default=None, repr=False)
    test_database_url: str | None = Field(default=None, repr=False)
    publish_token_sha256: SecretStr | None = None
    reader_server_search: bool = False
    database_pool_size: int = Field(default=5, ge=1, le=20)
    database_max_overflow: int = Field(default=5, ge=0, le=20)
    database_pool_recycle_seconds: int = Field(default=300, ge=30, le=3600)


def _parse_postgres_url(value: str | None, setting_name: str) -> URL:
    if value is None or not value:
        raise ConfigurationError(f"{setting_name} is required")
    try:
        url = make_url(value)
    except (ArgumentError, ValueError) as error:
        raise ConfigurationError(
            f"{setting_name} is not a valid database URL"
        ) from error
    if url.drivername not in _POSTGRES_DRIVERS:
        raise ConfigurationError(f"{setting_name} must use PostgreSQL")
    if not url.database:
        raise ConfigurationError(f"{setting_name} must name a database")
    _validate_connection_options(url, setting_name)
    return url


def _validate_connection_options(url: URL, setting_name: str) -> None:
    if any(not isinstance(value, str) for value in url.query.values()):
        raise ConfigurationError(
            f"{setting_name} contains duplicate connection options"
        )
    if set(url.query).difference(_SUPPORTED_QUERY_KEYS):
        raise ConfigurationError(
            f"{setting_name} contains unsupported connection options"
        )
    if "ssl" in url.query and "sslmode" in url.query:
        raise ConfigurationError(f"{setting_name} cannot contain both ssl and sslmode")
    ssl_value = url.query.get("ssl", url.query.get("sslmode"))
    if ssl_value is not None and ssl_value not in _SUPPORTED_SSL_MODES:
        raise ConfigurationError(f"{setting_name} contains an invalid SSL option")


def as_async_url(value: str | None, setting_name: str = "DATABASE_URL") -> URL:
    """Return a validated PostgreSQL URL configured for asyncpg."""
    url = _parse_postgres_url(value, setting_name)
    return _translate_ssl_option(url, setting_name, source="sslmode", target="ssl").set(
        drivername="postgresql+asyncpg"
    )


def as_sync_url(value: str | None, setting_name: str = "DATABASE_URL") -> URL:
    """Return a validated PostgreSQL URL configured for psycopg2."""
    url = _parse_postgres_url(value, setting_name)
    return _translate_ssl_option(url, setting_name, source="ssl", target="sslmode").set(
        drivername="postgresql+psycopg2"
    )


def _translate_ssl_option(
    url: URL, setting_name: str, *, source: str, target: str
) -> URL:
    query = dict(url.query)
    source_value = query.pop(source, None)
    if source_value is not None:
        if not isinstance(source_value, str):
            raise ConfigurationError(
                f"{setting_name} contains duplicate connection options"
            )
        query[target] = source_value
    return url.set(query=query)


def validate_test_database_url(database_url: str, test_database_url: str) -> URL:
    """Reject test URLs that could direct cleanup outside k_recall_test."""
    application_url = _parse_postgres_url(database_url, "DATABASE_URL")
    test_url = _parse_postgres_url(test_database_url, "TEST_DATABASE_URL")

    if set(test_url.query).intersection(_REDIRECTING_QUERY_KEYS):
        raise ConfigurationError(
            "TEST_DATABASE_URL contains connection redirection options"
        )
    if application_url.database == test_url.database:
        raise ConfigurationError("TEST_DATABASE_URL must use a different database")
    if test_url.database != "k_recall_test":
        raise ConfigurationError("TEST_DATABASE_URL must name k_recall_test")

    endpoint_fields = ("host", "port", "username", "password")
    if any(
        getattr(application_url, field) != getattr(test_url, field)
        for field in endpoint_fields
    ):
        raise ConfigurationError(
            "DATABASE_URL and TEST_DATABASE_URL must use the same endpoint "
            "and credentials"
        )
    if application_url.query != test_url.query:
        raise ConfigurationError(
            "DATABASE_URL and TEST_DATABASE_URL must use the same connection options"
        )
    return test_url


@lru_cache
def get_settings() -> Settings:
    """Return one process-wide immutable view of environment configuration."""
    return Settings()
