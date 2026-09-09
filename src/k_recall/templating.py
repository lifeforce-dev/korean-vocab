"""Shared Jinja2 environment and packaged asset paths."""

from pathlib import Path

from fastapi.templating import Jinja2Templates

__all__ = ["STATIC_DIRECTORY", "templates"]

_PACKAGE_DIRECTORY = Path(__file__).parent
STATIC_DIRECTORY: Path = _PACKAGE_DIRECTORY / "static"
templates: Jinja2Templates = Jinja2Templates(directory=_PACKAGE_DIRECTORY / "templates")
