"""Thin FastAPI workbench server for Kestrel v2."""

from .app import create_app

__all__ = ["create_app"]
