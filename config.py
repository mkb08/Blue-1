"""Validated, immutable settings. No network I/O or credentials required at import."""

from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class Settings(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True, allow_inf_nan=False
    )
    deriv_mode: Literal["v3", "pkce"] = "v3"
    deriv_app_id: str = Field(default="", pattern=r"^\d{0,20}$")
    deriv_client_id: str = Field(default="", pattern=r"^[\w-]{0,128}$")
    deriv_pat_app_id: str = Field(default="", pattern=r"^[\w-]{0,128}$")
    public_origin: str = "http://localhost:8000"
    deriv_redirect_uri: str = ""
    execution_mode: Literal["off", "demo", "real"] = "off"
    max_stake: Decimal = Field(default=Decimal(1), gt=0, max_digits=16, decimal_places=8)
    quote_ttl_s: float = Field(default=3, gt=0, le=30)
    max_ping_ms: float = Field(default=100, gt=0, le=5000)
    ws_requests_per_second: float = Field(default=5, gt=0, le=50)
    ws_timeout_s: float = Field(default=12, gt=0, le=60)
    max_proposal_streams: int = Field(default=12, ge=1, le=64)
    session_ttl_s: int = Field(default=3600, ge=60, le=86400)
    gemini_api_keys: tuple[SecretStr, ...] = ()
    groq_api_keys: tuple[SecretStr, ...] = ()
    nvidia_api_keys: tuple[SecretStr, ...] = ()
    gemini_models: tuple[str, ...] = ("gemini-flash-latest",)
    groq_models: tuple[str, ...] = ("llama-3.3-70b-versatile",)
    nvidia_models: tuple[str, ...] = ("meta/llama-3.3-70b-instruct",)
    brain_rpm: int = Field(default=8, ge=1, le=1000)
    brain_concurrency: int = Field(default=3, ge=1, le=32)
    brain_deadline_s: float = Field(default=25, gt=0, le=180)
    brain_attempts: int = Field(default=5, ge=1, le=20)

    @field_validator(
        "gemini_api_keys",
        "groq_api_keys",
        "nvidia_api_keys",
        "gemini_models",
        "groq_models",
        "nvidia_models",
        mode="before",
    )
    @classmethod
    def csv(cls, value):
        if isinstance(value, str):
            return tuple(dict.fromkeys(p.strip() for p in value.split(",") if p.strip()))
        return value

    @field_validator("gemini_models", "groq_models", "nvidia_models")
    @classmethod
    def model_ids(cls, values):
        if any(
            not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9./_-]{0,150}", v) or ".." in v for v in values
        ):
            raise ValueError("Invalid model identifier")
        return values

    @field_validator("public_origin", "deriv_redirect_uri")
    @classmethod
    def secure_origin(cls, value, info):
        if not value and info.field_name == "deriv_redirect_uri":
            return value
        u = urlsplit(value)
        if (
            not u.hostname
            or u.username is not None
            or u.password is not None
            or u.fragment
            or u.query
            or any(ch.isspace() for ch in value)
            or "\\" in value
            or not (
                u.scheme == "https"
                or (u.scheme == "http" and u.hostname in {"localhost", "127.0.0.1", "::1"})
            )
        ):
            raise ValueError("Use HTTPS, or HTTP on loopback for development")
        if info.field_name == "public_origin":
            if u.path not in ("", "/"):
                raise ValueError("PUBLIC_ORIGIN cannot contain a path")
            return value.rstrip("/")
        return value

    @property
    def redirect_uri(self) -> str:
        return self.deriv_redirect_uri or self.public_origin + "/auth/callback"

    @classmethod
    def load(cls, file: str | Path = ".env") -> Settings:
        env = {**dotenv_values(file, interpolate=False), **os.environ}
        return cls.model_validate(
            {k: env[k.upper()] for k in cls.model_fields if env.get(k.upper()) is not None}
        )
