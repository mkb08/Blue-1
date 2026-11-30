"""First release of the Meridian replay, using an operator's already signed-in Vercel CLI.

Without --publish this is an offline check: no connector, CLI login or HTTP request.
The first-release guard deliberately refuses other projects and subsequent releases.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
NAME = "meridian-m5-blue1"
COMMIT = "e85ed1ff7f6ba86e23039893ca41b454636f9d59"
FILES = (
    "build.mjs",
    "index.html",
    "desk.css",
    "desk.js",
    "icons.svg",
    "meridian.svg",
    "replay.json",
    "runtime.json",
    "vercel.json",
)
SETTINGS = {
    "framework": None,
    "rootDirectory": "terminal",
    "buildCommand": "node build.mjs",
    "outputDirectory": "public",
    "installCommand": "",
}


def sources():
    # No working-tree glob, env file, operator DB, existing .vercel link or token.
    return [
        {
            "file": "terminal/" + n,
            "data": subprocess.run(
                ["git", "show", f"{COMMIT}:terminal/{n}"], cwd=ROOT, check=True, capture_output=True
            ).stdout.decode("utf-8"),
        }
        for n in FILES
    ]


def first_release(api, team, project, files):
    if not re.fullmatch(r"team_[A-Za-z0-9]+", team) or not re.fullmatch(
        r"prj_[A-Za-z0-9]+", project
    ):
        raise ValueError("Supply the verified Meridian team and project IDs, not names.")
    params = urlencode({"teamId": team})
    base = f"/v9/projects/{project}"
    p = api(f"{base}?{params}")
    if (
        p.get("id"),
        p.get("name"),
        p.get("accountId"),
        p.get("rootDirectory"),
        p.get("outputDirectory"),
        p.get("buildCommand"),
        p.get("framework"),
    ) != (project, NAME, team, "terminal", "public", "node build.mjs", None):
        raise ValueError("Project identity or static build settings differ. Nothing published.")
    domains = api(f"{base}/domains?{params}&limit=100")
    if (domains.get("pagination") or {}).get("next") or {d["name"] for d in domains["domains"]} != {
        NAME + ".vercel.app"
    }:
        raise ValueError("Expected only the fresh Vercel-provided hostname. Nothing published.")
    history = api(f"/v6/deployments?{params}&projectId={project}&limit=1")
    if history["deployments"]:
        raise ValueError("The project already has a deployment. Inspect it instead of retrying.")
    # Use the API's actual projectSettings OBJECT, including on the first release.
    return api(
        f"/v13/deployments?{params}",
        {
            "name": NAME,
            "project": project,
            "target": "production",
            "projectSettings": SETTINGS,
            "files": files,
            "meta": {"meridianRelease": COMMIT},
        },
    )


def main():
    arg = argparse.ArgumentParser(description=__doc__)
    arg.add_argument("--publish", action="store_true")
    arg.add_argument("--team")
    arg.add_argument("--project")
    args = arg.parse_args()
    files = sources()
    print(
        f"{NAME}: {len(files)} public source files pinned to {COMMIT}; build output is seven static assets."
    )
    if not args.publish:
        print("Dry run. No Vercel request made.")
        return
    if not args.team or not args.project:
        arg.error("--publish requires both --team and --project")
    with tempfile.TemporaryDirectory(prefix="meridian-first-release-") as cwd:

        def api(path, body=None):
            cmd = ["vercel", "api", path, "--scope", args.team, "--raw"]
            if body is not None:
                cmd += ["-X", "POST", "--input", "-"]
            result = subprocess.run(
                cmd,
                input=json.dumps(body) if body is not None else "",
                text=True,
                stdout=subprocess.PIPE,
                cwd=cwd,
                check=True,
            )
            response = json.loads(result.stdout)
            if error := response.get("error"):
                raise ValueError(
                    f"Vercel refused the request ({error.get('code', 'error')}). Check the project in Vercel."
                )
            return response

        response = first_release(api, args.team, args.project, files)
        if not response.get("id"):
            raise ValueError("No deployment acknowledgement. Inspect the project before retrying.")
        print("Deployment:", response["id"], "· state:", response.get("readyState", "submitted"))
        print("Check Deployments in the verified project for READY before sharing its hostname.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"Meridian release stopped: {error}")
