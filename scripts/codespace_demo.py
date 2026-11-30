"""GitHub Codespaces adapter for the foreground phone demo."""

from __future__ import annotations

import json
import os
import re
import subprocess
from urllib.parse import urlsplit

import httpx

from scripts.phone_demo import PORT, SetupError, cli, launch

DOMAIN = "app.github.dev"
PORT_HELP = "In the editor's Ports tab, forward 8000 and set its visibility to Private (not Organization or Public). Then run ./demo again."


def forwarded_origin() -> str:
    name = os.getenv("CODESPACE_NAME", "")
    if (
        os.getenv("CODESPACES") != "true"
        or os.getenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN") != DOMAIN
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,56}[a-z0-9])?", name)
    ):
        raise SetupError(
            "Open the branch in a github.com Codespace. No valid forwarded address found."
        )
    return f"https://{name}-{PORT}.{DOMAIN}"


def github_challenges_guest(origin: str) -> bool:
    """Fallback corroboration, not an ACL: organization ports can challenge guests too."""
    try:
        # No cookies, tokens, redirects, environment proxies or response-body logging.
        with httpx.stream(
            "GET",
            origin + "/healthz",
            headers={"Accept": "text/html"},
            trust_env=False,
            follow_redirects=False,
            timeout=8,
        ) as r:
            if r.status_code == 401:
                return True
            u = urlsplit(r.headers.get("location", ""))
            return (
                r.has_redirect_location
                and u.scheme == "https"
                and (u.netloc, u.path)
                in {
                    ("github.dev", "/pf-signin"),
                    ("github.com", "/login"),
                    ("github.com", "/login/oauth/authorize"),
                }
            )
    except (httpx.HTTPError, ValueError):
        return False


def verify_private(origin: str) -> None:
    print("Checking port 8000 with GitHub before starting the worker…", flush=True)
    try:
        p = subprocess.run(
            [
                "gh",
                "codespace",
                "ports",
                "-c",
                os.environ["CODESPACE_NAME"],
                "--json",
                "sourcePort,visibility,browseUrl",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_HOST": "github.com"},
            timeout=20,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        # A repository-scoped Codespaces token need not have port-management access.
        # Never ask for broader credentials. Use GitHub's Ports panel as the ACL source.
        print("The CLI could not read visibility. Open Ports and check the row for 8000.")
        if input("Type Private only if its Visibility is exactly Private: ").strip() != "Private":
            raise SetupError(PORT_HELP) from None
        if not github_challenges_guest(origin):
            raise SetupError("Could not confirm the GitHub sign-in gate. " + PORT_HELP) from None
        return
    try:
        rows = [r for r in json.loads(p.stdout) if r["sourcePort"] == PORT]
        if len(rows) == 1 and rows[0]["visibility"] == "private" and rows[0]["browseUrl"] == origin:
            return
    except (ValueError, KeyError, TypeError):
        pass
    # A shared, missing, ambiguous or mismatched port is never a manual override.
    raise SetupError(PORT_HELP)


def main() -> None:
    launch("Codespaces", forwarded_origin, verify_private, "stop the Codespace")


if __name__ == "__main__":
    cli(main)
