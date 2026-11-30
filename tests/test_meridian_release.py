"""Offline first-release contract; never use a real CLI, token, team or deployment."""

import pytest

from scripts.publish_meridian import NAME, first_release

TEAM = "team_example"
PROJECT = "prj_example"


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_name",
        "wrong_team",
        "wrong_id",
        "wrong_root",
        "custom_domain",
        "existing_deploy",
        "ok",
    ],
)
def test_only_one_explicit_first_deployment_to_the_verified_replay_project(fault):
    calls = []
    files = [{"file": "terminal/runtime.json", "data": '{"transport":"archive"}'}]

    def api(path, body=None):
        calls.append((path, body))
        assert "teamId=" + TEAM in path
        if body is not None:
            assert fault == "ok" and path.startswith("/v13/deployments?")
            assert (
                body["project"] == PROJECT
                and body["target"] == "production"
                and body["files"] == files
            )
            assert (
                body["projectSettings"]["rootDirectory"] == "terminal"
                and "env" not in body
                and "gitSource" not in body
            )
            return {"id": "fixture", "readyState": "QUEUED"}
        if "/domains?" in path:
            return {
                "domains": [
                    {"name": "other.invalid" if fault == "custom_domain" else NAME + ".vercel.app"}
                ],
                "pagination": None,
            }
        if "/v6/deployments?" in path:
            return {"deployments": [{}] if fault == "existing_deploy" else []}
        assert path.startswith("/v9/projects/" + PROJECT + "?")
        return {
            "id": "other" if fault == "wrong_id" else PROJECT,
            "name": "other" if fault == "wrong_name" else NAME,
            "accountId": "other" if fault == "wrong_team" else TEAM,
            "rootDirectory": "." if fault == "wrong_root" else "terminal",
            "buildCommand": "node build.mjs",
            "outputDirectory": "public",
            "framework": None,
        }

    if fault == "ok":
        assert (
            first_release(api, TEAM, PROJECT, files)["id"] == "fixture"
            and sum(b is not None for _, b in calls) == 1
        )
    else:
        with pytest.raises(ValueError):
            first_release(api, TEAM, PROJECT, files)
        assert all(body is None for _, body in calls)
