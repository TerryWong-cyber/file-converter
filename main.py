"""Compatibility entry point: uvicorn main:app --port 8000."""

from app.main import app

__all__ = ["app"]
