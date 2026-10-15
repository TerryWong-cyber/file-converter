"""Shared REST and MCP operation schemas."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .pdf_images import MAX_IMAGES
from .tabular import MAX_SHEETS


class URLImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_url: str = Field(min_length=1, max_length=16384)
    filename: str | None = Field(default=None, min_length=1, max_length=180)
    purpose: Literal["auto", "convert", "compress"] = "auto"


class ConvertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(min_length=1, max_length=12)
    pages: str = Field(default="", max_length=1000)
    dpi: int = Field(default=150, ge=72, le=300, strict=True)
    quality: int = Field(default=90, ge=50, le=100, strict=True)
    start: float = Field(default=0, ge=0, le=86400, allow_inf_nan=False)
    duration: float = Field(default=5, ge=0.1, le=30, allow_inf_nan=False)
    fps: int = Field(default=12, ge=1, le=30, strict=True)
    width: int = Field(default=480, ge=16, le=1280, strict=True)
    sheets: list[str] | None = Field(default=None, min_length=1, max_length=MAX_SHEETS)
    formula_mode: Literal["values", "formulas"] = "values"
    bundle: Literal["zip", "workbook"] = "zip"


class PackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_ids: list[str] = Field(min_length=1, max_length=10)
    target: Literal["zip", "7z", "tar", "tar.gz", "tar.bz2", "tar.xz"] = "zip"


class MergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_ids: list[str] = Field(min_length=1, max_length=MAX_IMAGES)
    layout: Literal["original", "a4"] = "original"
    dpi: int = Field(default=150, ge=72, le=300, strict=True)
