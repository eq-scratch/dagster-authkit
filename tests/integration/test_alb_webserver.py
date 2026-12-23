"""ALB roles on a patched Dagster webserver and an isolated, synthetic job."""

import secrets

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from dagster._core.test_utils import instance_for_test
from dagster_graphql.test.utils import define_out_of_process_workspace
from dagster_webserver.webserver import DagsterWebserver
from starlette.testclient import TestClient

from dagster_authkit.auth.backends.alb_oidc import ALBOIDCAuthBackend
from dagster_authkit.core.patch import apply_patches
from dagster_authkit.core.registry import BackendRegistry
from dagster_authkit.utils.config import config
from tests.integration.test_run_attribution_integration import (
    JOB_SELECTOR,
    LAUNCH_RUN,
    REPO_FILE,
    REPO_FN_NAME,
    REPO_NAME,
)
from tests.test_auth_alb_oidc import ALB_CONFIG, OTHER_SIGNER, _pem, make_token

QUERY = {"query": "{ repositoriesOrError { ... on RepositoryConnection { nodes { name } } } }"}
LAUNCH = {"query": LAUNCH_RUN, "variables": {"p": {"selector": JOB_SELECTOR}}}


@pytest.fixture(scope="module")
def server():
    """Use the real backend entry point. Only the AWS key download is replaced."""
    key = ec.generate_private_key(ec.SECP256R1())
    apply_patches()
    with pytest.MonkeyPatch.context() as mp:
        for name, value in {
            **ALB_CONFIG,
            "AUTH_BACKEND": "alb_oidc",
            "DAGSTER_AUTH_ALB_SESSION_COOKIE": "ExampleAuthCookie",
            "DAGSTER_AUTH_ALB_GROUPS_CLAIM": "groups",
            "DAGSTER_AUTH_ALB_ROLE_MAP": '{"engineering":"LAUNCHER"}',
            "DAGSTER_AUTH_SERVICE_TOKEN": secrets.token_urlsafe(32),
            "DAGSTER_AUTH_SERVICE_TOKEN_ROLE": "VIEWER",
        }.items():
            mp.setattr(config, name, value)
        mp.setattr(BackendRegistry, "_instances", {})
        mp.setattr(ALBOIDCAuthBackend, "_download_key", lambda self, kid: _pem(key))
        with instance_for_test(
            synchronous_run_launcher=True, synchronous_run_coordinator=True
        ) as instance:
            with define_out_of_process_workspace(REPO_FILE, REPO_FN_NAME, instance) as workspace:
                with TestClient(DagsterWebserver(workspace).create_asgi_app()) as client:
                    yield client, key, instance


def test_health_and_unauthenticated_requests(server):
    client, _, _ = server
    assert client.get("/auth/health?type=ready").json() == {"ready": True}
    assert client.get("/auth/health?type=live").json() == {"alive": True}
    assert client.get("/").status_code == 401
    assert client.get("/server_info").status_code == 401
    assert client.post("/graphql", json=QUERY).status_code == 401


@pytest.mark.parametrize(
    ("header", "groups", "status"),
    [
        ({"signer": OTHER_SIGNER}, ["engineering"], 401),
        ({"client": "different-app"}, ["engineering"], 401),
        ({"exp": 1}, ["engineering"], 401),
        ({}, ["unknown"], 403),
    ],
)
def test_refused_identity(server, header, groups, status):
    client, key, _ = server
    token = make_token(key, claims={"groups": groups}, header=header)
    headers = {
        "x-amzn-oidc-data": token,
        config.DAGSTER_AUTH_SERVICE_TOKEN_HEADER: config.DAGSTER_AUTH_SERVICE_TOKEN,
    }
    assert client.get("/", headers=headers).status_code == status
    assert client.post("/graphql", json=QUERY, headers=headers).status_code == status


def test_viewer_service_token_is_read_only(server):
    client, _, instance = server
    before = instance.get_runs_count()
    headers = {config.DAGSTER_AUTH_SERVICE_TOKEN_HEADER: config.DAGSTER_AUTH_SERVICE_TOKEN}
    result = client.post("/graphql", json=QUERY, headers=headers)
    nodes = result.json()["data"]["repositoriesOrError"]["nodes"]
    assert REPO_NAME in {node["name"] for node in nodes}
    denied = client.post("/graphql", json=LAUNCH, headers=headers)
    assert denied.json()["data"]["launchRun"]["cls_name"] == "AccessControlError"
    assert (
        client.post("/report_asset_materialization/example", headers=headers, json={}).status_code
        == 403
    )
    assert instance.get_runs_count() == before


def test_launcher_can_open_ui_and_run_job(server):
    client, key, instance = server
    headers = {"x-amzn-oidc-data": make_token(key)}
    assert client.get("/", headers=headers).status_code == 200
    result = client.post("/graphql", json=LAUNCH, headers=headers).json()
    assert "errors" not in result, result
    launch = result["data"]["launchRun"]
    assert launch["__typename"] == "LaunchRunSuccess", launch
    assert instance.get_run_by_id(launch["run"]["runId"]).is_success


def test_logout_expires_every_cookie_shard(server):
    client, key, _ = server
    response = client.get(
        "/auth/logout",
        headers={
            "x-amzn-oidc-data": make_token(key),
            "cookie": "ExampleAuthCookie-0=a; ExampleAuthCookie-1=b; unrelated=c",
        },
    )
    assert response.status_code == 200
    expired = {
        value.split("=", 1)[0]
        for value in response.headers.get_list("set-cookie")
        if "Max-Age=0" in value
    }
    assert expired == {"ExampleAuthCookie-0", "ExampleAuthCookie-1"}
