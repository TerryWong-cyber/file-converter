# Mandatory File Service test adapter; existing processing fixtures are retained.
import pytest
from fake_files import install

from app.file_service_client import FileServiceClient, FileServiceError


@pytest.fixture(autouse=True)
def file_service(monkeypatch):
    return install(monkeypatch, FileServiceClient, FileServiceError, "converter")
