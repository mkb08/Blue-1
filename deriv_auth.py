"""Separate legacy-v3 and current OAuth/PKCE adapters. Secrets stay in worker memory."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from pydantic import SecretStr

from config import Settings
from deriv_wire import BrokerError, Pacer, Wire

OPTIONS = "https://api.derivws.com/trading/v1/options"
TOKEN_URL = "https://auth.deriv.com/oauth2/token"
LOGIN_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TOKEN = re.compile(r"^[A-Za-z0-9._~+/=-]{1,4096}$")


def invalid() -> BrokerError:
    return BrokerError(
        "Invalid credentials or redirect fields. Paste a complete redirect URL or one token.",
        "InvalidInput",
    )


@dataclass(frozen=True)
class ReturnedAccount:
    loginid: str
    token: SecretStr = field(repr=False)
    currency: str | None = None


@dataclass(repr=False)
class Credentials:
    accounts: tuple[ReturnedAccount, ...] = ()
    raw: SecretStr | None = None
    code: SecretStr | None = None
    state: str = ""


def parse_credentials(text: str) -> Credentials:
    """Parse, never navigate. Preserve numeric suffix pairing, including sparse indices."""
    text = text.strip()
    if not text or len(text) > 32_768:
        raise invalid()
    if TOKEN.fullmatch(text) and not re.match(
        r"(?:acct\d+|token\d+|cur\d+|code|state|error)=", text
    ):
        return Credentials(raw=SecretStr(text))
    try:
        u = urlsplit(text)
        if u.scheme and u.scheme not in {"http", "https"}:
            raise invalid()
        if u.scheme and not u.netloc:
            raise invalid()
        source = "&".join(filter(None, (u.query, u.fragment))) if u.scheme else text.lstrip("?#")
        pairs = parse_qsl(source, keep_blank_values=True, max_num_fields=200, errors="strict")
    except (ValueError, UnicodeError):
        raise invalid() from None
    groups: dict[int, dict[str, str]] = {}
    seen: dict[str, str] = {}
    for key, val in pairs:
        if key in seen:
            raise invalid()
        seen[key] = val
        m = re.fullmatch(r"(acct|token|cur)([1-9]\d{0,3})", key)
        if m:
            groups.setdefault(int(m[2]), {})[m[1]] = val
        elif re.fullmatch(r"(acct|token|cur)\d+", key):
            raise invalid()
    if "error" in seen:
        raise BrokerError("Sign-in was not granted. Start a new sign-in.", "AccessDenied")
    if "code" in seen:
        if groups or not seen["code"] or not seen.get("state"):
            raise invalid()
        return Credentials(code=SecretStr(seen["code"]), state=seen["state"])
    rows = []
    for _, g in sorted(groups.items()):
        account = g.get("acct", "").upper()
        if not re.fullmatch(r"[A-Z]{1,12}[0-9]{1,20}", account) or not TOKEN.fullmatch(
            g.get("token", "")
        ):
            raise invalid()
        currency = g.get("cur", "").upper() or None
        if currency and not re.fullmatch(r"[A-Z0-9]{2,20}", currency):
            raise invalid()
        rows.append(ReturnedAccount(account, SecretStr(g["token"]), currency))
    if not rows or len({r.loginid for r in rows}) != len(rows):
        raise invalid()
    return Credentials(accounts=tuple(rows), state=seen.get("state", ""))


@dataclass(repr=False)
class LoginAttempt:
    state: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(64))
    until: float = field(default_factory=lambda: time.monotonic() + 600)

    def url(self, cfg: Settings) -> str:
        if cfg.deriv_mode == "v3":
            if not cfg.deriv_app_id:
                raise BrokerError("Configure DERIV_APP_ID for the legacy v3 registration.")
            return "https://oauth.deriv.com/oauth2/authorize?" + urlencode(
                {"app_id": cfg.deriv_app_id, "l": "EN", "brand": "deriv", "state": self.state}
            )
        if not cfg.deriv_client_id:
            raise BrokerError("Configure DERIV_CLIENT_ID for the PKCE registration.")
        if not cfg.oauth_ready:
            raise BrokerError(
                "Register PUBLIC_ORIGIN/auth/callback and use that exact URI on this worker."
            )
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        return "https://auth.deriv.com/oauth2/auth?" + urlencode(
            {
                "response_type": "code",
                "client_id": cfg.deriv_client_id,
                "redirect_uri": cfg.redirect_uri,
                "scope": "trade",
                "state": self.state,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
            }
        )

    def verify(self, returned: str):
        if time.monotonic() >= self.until or not secrets.compare_digest(
            self.state.encode(), returned.encode()
        ):
            raise BrokerError(
                "Sign-in state is missing, expired or incorrect. Start sign-in again.",
                "InvalidState",
            )


@dataclass
class Account:
    id: str
    currency: str
    demo: bool | None
    eligible: bool
    balance: str | None = None
    scopes: frozenset[str] = frozenset()


class DerivIdentity:
    """Credentials and verified directory for exactly one browser session."""

    def __init__(self, cfg: Settings, http: httpx.AsyncClient, pacer: Pacer, dial=Wire.open):
        self.cfg, self.http, self.pacer, self.dial = cfg, http, pacer, dial
        self.accounts: dict[str, Account] = {}
        self.tokens: dict[str, SecretStr] = {}
        self.bearer: SecretStr | None = None
        self.expires: float | None = None
        self.pat = False

    async def _rest(self, method, url, **kwargs):
        try:
            r = await self.http.request(method, url, **kwargs, follow_redirects=False)
            if r.status_code == 401:
                raise BrokerError(
                    "Deriv rejected the credential. Sign in again; for a PAT, check its app ID and revocation status.",
                    "InvalidToken",
                )
            if r.status_code == 403:
                raise BrokerError(
                    "Deriv denied access. Check that the registration and credential allow the trade scope.",
                    "PermissionDenied",
                )
            if not r.is_success:
                raise BrokerError(f"Deriv HTTP request rejected ({r.status_code}).", "HttpError")
            result = r.json(parse_float=Decimal)
            if not isinstance(result, dict):
                raise BrokerError("Invalid response from Deriv.", "HttpError")
            return result
        except (httpx.HTTPError, ValueError):
            raise BrokerError(
                "Deriv HTTP endpoint unavailable or invalid response.", "HttpError"
            ) from None

    def _headers(self):
        if not self.bearer or (self.expires is not None and time.monotonic() >= self.expires):
            raise BrokerError("Deriv token expired. Sign in again.", "InvalidToken")
        h = {"Authorization": "Bearer " + self.bearer.get_secret_value()}
        if self.pat and self.cfg.deriv_pat_app_id:
            h["Deriv-App-ID"] = self.cfg.deriv_pat_app_id
        return h

    async def _legacy_wire(self, token: SecretStr):
        if not self.cfg.deriv_app_id:
            raise BrokerError("Set DERIV_APP_ID to the matching numeric v3 registration.")
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token.get_secret_value())
            or token.get_secret_value() == "MULTI"
        ):
            raise BrokerError("Expected a single v3 token for this registration.", "InvalidToken")
        wire = await self.dial(
            "wss://ws.derivws.com/websockets/v3?app_id=" + self.cfg.deriv_app_id,
            self.pacer,
            self.cfg.ws_timeout_s,
        )
        try:
            auth = await wire.request({"authorize": token.get_secret_value()})
            return wire, auth
        except BaseException:
            await wire.close()
            raise

    async def discover(self, credentials: Credentials, attempt: LoginAttempt | None = None):
        if self.cfg.deriv_mode == "v3":
            if credentials.code or not (credentials.raw or credentials.accounts):
                raise BrokerError("This registration needs v3 credentials, not a PKCE code.")
            pairs = credentials.accounts
            first = next(
                (r for r in pairs if r.loginid.startswith("VRTC")), pairs[0] if pairs else None
            )
            token = first.token if first else credentials.raw
            wire, auth = await self._legacy_wire(token)
            try:
                actual = str(auth["loginid"]).upper()
                if first and first.loginid != actual:
                    raise BrokerError("Token/account mismatch.", "IdentityMismatch")
                rows = await wire.request({"account_list": 1})
                for row in [*auth.get("account_list", []), *rows]:
                    aid = str(row["loginid"]).upper()
                    if not LOGIN_ID.fullmatch(aid):
                        raise invalid()
                    demo = {0: False, 1: True}.get(row.get("is_virtual"))
                    self.accounts[aid] = Account(
                        aid,
                        row.get("currency", ""),
                        demo,
                        row.get("is_disabled") == 0
                        and row.get("account_category") != "wallet"
                        and demo is not None,
                    )
                if actual not in self.accounts or any(
                    r.loginid not in self.accounts for r in pairs
                ):
                    raise BrokerError(
                        "Returned accounts do not match the authorised account directory.",
                        "IdentityMismatch",
                    )
                self.tokens = {r.loginid: r.token for r in pairs} if first else {actual: token}
            finally:
                await wire.close()
        else:
            if credentials.code:
                if not attempt:
                    raise BrokerError("Start PKCE sign-in in this browser first.", "InvalidState")
                attempt.verify(credentials.state)
                response = await self._rest(
                    "POST",
                    TOKEN_URL,
                    data={
                        "grant_type": "authorization_code",
                        "client_id": self.cfg.deriv_client_id,
                        "redirect_uri": self.cfg.redirect_uri,
                        "code": credentials.code.get_secret_value(),
                        "code_verifier": attempt.verifier,
                    },
                )
                ttl = response.get("expires_in")
                if (
                    str(response.get("token_type", "")).lower() != "bearer"
                    or type(ttl) is not int
                    or ttl <= 0
                    or not isinstance(response.get("access_token"), str)
                    or not response["access_token"]
                ):
                    raise BrokerError("Invalid Deriv token exchange response.")
                self.bearer = SecretStr(response["access_token"])
                self.expires = time.monotonic() + ttl
            elif credentials.raw:
                if not self.cfg.deriv_pat_app_id:
                    raise BrokerError(
                        "Configure the matching DERIV_PAT_APP_ID on this worker before using a PAT."
                    )
                self.bearer, self.pat = credentials.raw, True
            else:
                raise BrokerError(
                    "This registration needs a PKCE code or Options bearer, not a v3 redirect."
                )
            directory = await self._rest("GET", OPTIONS + "/accounts", headers=self._headers())
            for row in directory["data"]:
                aid, kind = row["account_id"], row["account_type"]
                if not LOGIN_ID.fullmatch(aid) or kind not in {"real", "demo"}:
                    raise BrokerError("Invalid account directory.")
                # Filter the broker-verified type before mirrors, OTPs or sockets exist.
                # An ID prefix or the operator's observation allowlist is not proof of type.
                if self.cfg.deriv_demo_only and (kind != "demo" or row["status"] != "active"):
                    continue
                self.accounts[aid] = Account(
                    aid,
                    row["currency"],
                    kind == "demo",
                    row["status"] == "active",
                    str(row["balance"]),
                    frozenset({"trade"}),
                )
            if self.cfg.deriv_demo_only and not self.accounts:
                raise BrokerError(
                    "No active Deriv Options demo account was found. No account connected."
                )

    def selectable(self, account_id: str) -> bool:
        return self.accounts[account_id].eligible and bool(self.bearer or account_id in self.tokens)

    async def connect_account(self, account: Account) -> Wire:
        if not self.selectable(account.id):
            raise BrokerError("This account is disabled or has no matching token.")
        if self.cfg.deriv_mode == "v3":
            wire, auth = await self._legacy_wire(self.tokens[account.id])
            try:
                if (
                    str(auth.get("loginid", "")).upper() != account.id
                    or {0: False, 1: True}.get(auth.get("is_virtual")) is not account.demo
                ):
                    raise BrokerError(
                        "Account identity changed during authorisation.", "IdentityMismatch"
                    )
                account.currency = auth["currency"]
                account.scopes = frozenset(auth.get("scopes", ()))
                return wire
            except BaseException:
                await wire.close()
                raise
        data = await self._rest(
            "POST", f"{OPTIONS}/accounts/{account.id}/otp", headers=self._headers()
        )
        url = data["data"]["url"]
        u = urlsplit(url)
        path = "/trading/v1/options/ws/" + ("demo" if account.demo else "real")
        if (u.scheme, u.netloc, u.path) != ("wss", "api.derivws.com", path) or not dict(
            parse_qsl(u.query)
        ).get("otp"):
            raise BrokerError("Invalid account WebSocket URL from Deriv.")
        return await self.dial(url, self.pacer, self.cfg.ws_timeout_s)

    def clear(self):
        self.tokens.clear()
        self.bearer = None
