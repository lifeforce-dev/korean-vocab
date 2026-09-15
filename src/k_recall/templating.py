"""Shared Jinja2 environment and packaged asset paths."""

from hashlib import sha256
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

__all__ = ["ASSET_VERSION", "STATIC_DIRECTORY", "static_asset_version", "templates"]

_PACKAGE_DIRECTORY = Path(__file__).parent
STATIC_DIRECTORY: Path = _PACKAGE_DIRECTORY / "static"


def static_asset_version(directory: Path) -> str:
    """Change asset URLs when packaged file names or contents change."""
    digest = sha256()
    for asset in sorted(path for path in directory.rglob("*") if path.is_file()):
        digest.update(asset.relative_to(directory).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(asset.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


ASSET_VERSION: str = static_asset_version(STATIC_DIRECTORY)


def _asset_context(request: Request) -> dict[str, str]:
    return {"asset_version": ASSET_VERSION}


templates: Jinja2Templates = Jinja2Templates(
    directory=_PACKAGE_DIRECTORY / "templates", context_processors=[_asset_context]
)
