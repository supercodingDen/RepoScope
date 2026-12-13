"""Shared minimum exclusions for tracked and imported paths."""

from pathlib import PurePosixPath

_OPERATOR_FILES = frozenset(
    {
        "api_token",
        "openai_api_key",
        "postgres_password",
        "app_database_password",
        "restic_password",
        "production.env",
        "backup.env",
    }
)


def sensitive_path(value: str) -> bool:
    path = PurePosixPath(value.casefold())
    return (
        path.name.startswith(".env")
        or path.name in _OPERATOR_FILES
        or path.name.endswith((".pem", ".key", ".p12", ".secret", ".token", ".env"))
        or "secrets" in path.parts[:-1]
    )
