"""Validated, immutable settings. No network I/O or credentials required at import."""

from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True, allow_inf_nan=False
    )
    deriv_mode: Literal["v3", "pkce"] = "v3"
    deriv_app_id: str = Field(default="", pattern=r"^\d{0,20}$")
    deriv_client_id: str = Field(default="", pattern=r"^[\w-]{0,128}$")
    deriv_pat_app_id: str = Field(default="", pattern=r"^[\w-]{0,128}$")
    deriv_demo_only: bool = False  # Optional stricter account boundary for the phone demo.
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
    # New, isolated, local-only Phase 4 worker. Never defaults to a Phase 2 ledger.
    meridian_demo_autostart: bool = False  # Capability only; never persist an On grant.
    meridian_home: str = "var/meridian-m5-blue1"
    meridian_accounts: tuple[str, ...] = ()
    meridian_symbols: tuple[str, ...] = ("R_10", "R_25")
    meridian_quote_budget: int = Field(default=1, ge=0, le=8)
    meridian_model_hash: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    meridian_daily_cap: Decimal = Field(default=Decimal(3), gt=0, max_digits=16, decimal_places=8)
    meridian_arm_s: int = Field(default=300, ge=10, le=1800)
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
        "meridian_accounts",
        "meridian_symbols",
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

    @field_validator("meridian_symbols", "meridian_accounts")
    @classmethod
    def identifiers(cls, items, info):
        if info.field_name == "meridian_symbols" and not 1 <= len(items) <= 8:
            raise ValueError("Select one to eight observed symbols")
        if len(items) > 64 or any(not re.fullmatch(r"[A-Za-z0-9_]{2,30}", s) for s in items):
            raise ValueError("Invalid Meridian identifiers")
        return items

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

    @model_validator(mode="after")
    def demo_observer(self):
        if self.meridian_demo_autostart:
            if not (
                self.deriv_demo_only
                and self.deriv_mode == "pkce"
                and self.execution_mode == "demo"
                and len(self.meridian_accounts) == 1
                and self.max_stake <= 1
                and self.meridian_daily_cap <= 3
                and self.meridian_arm_s <= 300
            ):
                raise ValueError(
                    "Demo Autostart requires one allowlisted Options demo account and bounded demo execution"
                )
        elif self.deriv_demo_only and (self.deriv_mode != "pkce" or self.execution_mode != "off"):
            raise ValueError("The demo observer requires Options/PKCE and execution off")
        return self

    @property
    def redirect_uri(self) -> str:
        return self.deriv_redirect_uri or self.public_origin + "/auth/callback"

    @property
    def oauth_ready(self) -> bool:
        if self.deriv_mode == "v3":
            return bool(self.deriv_app_id)
        return bool(
            self.deriv_client_id and self.redirect_uri == self.public_origin + "/auth/callback"
        )

    @classmethod
    def load(cls, file: str | Path = ".env") -> Settings:
        def provider_names(source):
            # Normalize within each source before merging: process settings win
            # over a local file, even when using the NIM spelling.
            env = dict(source)
            if not env.get("NVIDIA_API_KEYS") and env.get("NVIDIA_NIM_API_KEYS"):
                env["NVIDIA_API_KEYS"] = env["NVIDIA_NIM_API_KEYS"]
            return env

        env = {
            **provider_names(dotenv_values(file, interpolate=False)),
            **provider_names(os.environ),
        }
        return cls.model_validate(
            {k: env[k.upper()] for k in cls.model_fields if env.get(k.upper()) is not None}
        )
