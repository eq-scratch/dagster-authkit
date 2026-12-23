"""
Unit tests for auth/backends/alb_oidc.py

Covers:
- ALBOIDCAuthBackend initialization: signer pin, region, role map validation
- get_user_from_headers: signature, signer, kid, algorithm and expiry checks
- group -> role mapping, and refusal of users with no mapped group
- public key download, caching and the cooldown after a failed download
- ensure password and user-management methods raise NotImplementedError

Tokens are built the way the load balancer builds them: base64url segments
that keep their padding, and a raw (r || s) ES256 signature.
"""

import base64
import json
import time
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from dagster_authkit.auth.backends.alb_oidc import ALBOIDCAuthBackend
from dagster_authkit.auth.backends.base import AccessDeniedError, Role

SIGNER = (
    "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/internal/0123456789abcdef"
)
OTHER_SIGNER = (
    "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/other/fedcba9876543210"
)
CLIENT_ID = "0oaclientid"
ALB_CONFIG = {
    "DAGSTER_AUTH_ALB_EXPECTED_SIGNER": SIGNER,
    "DAGSTER_AUTH_ALB_EXPECTED_CLIENT_ID": CLIENT_ID,
}
KID = "4f6a0e2c-9d1b-4c3e-8a57-1b2c3d4e5f60"
OTHER_KID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _b64(data: bytes) -> str:
    """base64url with padding kept, as the load balancer emits it."""
    return base64.urlsafe_b64encode(data).decode("ascii")


def _pem(private_key) -> bytes:
    return private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def make_token(private_key, claims=None, header=None, drop_header=(), drop_claims=()) -> str:
    """Builds an ES256 token shaped like the ALB's x-amzn-oidc-data."""
    full_header = {
        "typ": "JWT",
        "kid": KID,
        "alg": "ES256",
        "iss": "https://idp.example.com",
        "client": CLIENT_ID,
        "signer": SIGNER,
        "exp": int(time.time()) + 120,
    }
    full_header.update(header or {})
    for key in drop_header:
        full_header.pop(key, None)

    full_claims = {
        "sub": "00u1",
        "email": "jane@example.com",
        "name": "Jane Doe",
        "groups": ["engineering"],
    }
    full_claims.update(claims or {})
    for key in drop_claims:
        full_claims.pop(key, None)

    signing_input = (
        f"{_b64(json.dumps(full_header).encode())}.{_b64(json.dumps(full_claims).encode())}"
    )
    der = private_key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input}.{_b64(signature)}"


class TestALBOIDCAuthBackendInit:
    """Configuration is checked when the backend is built, so a bad value stops the boot."""

    def test_requires_expected_signer(self):
        """Without the load balancer ARN, any ALB in the region could mint a valid token."""
        with pytest.raises(ValueError, match="DAGSTER_AUTH_ALB_EXPECTED_SIGNER"):
            ALBOIDCAuthBackend({})

    def test_rejects_malformed_signer(self):
        """The signer must be an Application Load Balancer ARN."""
        with pytest.raises(ValueError, match="DAGSTER_AUTH_ALB_EXPECTED_SIGNER"):
            ALBOIDCAuthBackend({"DAGSTER_AUTH_ALB_EXPECTED_SIGNER": "my-load-balancer"})

    def test_region_defaults_to_the_signer_region(self):
        """The public key endpoint is regional; the ARN already names the region."""
        signer = SIGNER.replace("us-east-1", "eu-west-1")
        backend = ALBOIDCAuthBackend({**ALB_CONFIG, "DAGSTER_AUTH_ALB_EXPECTED_SIGNER": signer})
        assert backend.region == "eu-west-1"

    def test_region_can_be_overridden(self):
        """An explicit region wins over the one in the ARN."""
        backend = ALBOIDCAuthBackend({**ALB_CONFIG, "DAGSTER_AUTH_ALB_REGION": "us-west-2"})
        assert backend.region == "us-west-2"

    def test_rejects_malformed_region(self):
        """The region goes into a URL, so it must look like a region."""
        with pytest.raises(ValueError, match="DAGSTER_AUTH_ALB_REGION"):
            ALBOIDCAuthBackend(
                {
                    **ALB_CONFIG,
                    "DAGSTER_AUTH_ALB_REGION": "evil.example.com/x",
                }
            )

    def test_requires_client_id(self):
        with pytest.raises(ValueError, match="DAGSTER_AUTH_ALB_EXPECTED_CLIENT_ID"):
            ALBOIDCAuthBackend({"DAGSTER_AUTH_ALB_EXPECTED_SIGNER": SIGNER})

    def test_default_role_map(self):
        """Without a role map the dagster-* group names apply."""
        backend = ALBOIDCAuthBackend(ALB_CONFIG.copy())
        assert backend.role_map == {
            "dagster-admins": Role.ADMIN,
            "dagster-editors": Role.EDITOR,
            "dagster-launchers": Role.LAUNCHER,
            "dagster-viewers": Role.VIEWER,
        }

    def test_role_map_from_json_is_case_insensitive(self):
        """Group names are matched in lowercase; role names in any case."""
        backend = ALBOIDCAuthBackend(
            {
                **ALB_CONFIG,
                "DAGSTER_AUTH_ALB_ROLE_MAP": '{"Platform Admins": "admin", "science": "LAUNCHER"}',
            }
        )
        assert backend.role_map == {"platform admins": Role.ADMIN, "science": Role.LAUNCHER}

    @pytest.mark.parametrize(
        "raw",
        [
            "not json",
            '["dagster-admins"]',
            "{}",
            '{"dagster-admins": "SUPERUSER"}',
            '{"dagster-admins": 40}',
        ],
    )
    def test_rejects_invalid_role_map(self, raw):
        """A role map that cannot be read must not fall back to another one silently."""
        with pytest.raises(ValueError, match="DAGSTER_AUTH_ALB_ROLE_MAP"):
            ALBOIDCAuthBackend({**ALB_CONFIG, "DAGSTER_AUTH_ALB_ROLE_MAP": raw})

    def test_missing_pyjwt_stops_the_boot(self):
        """Without the optional dependency the server must not start and answer 401 forever."""
        with patch.dict("sys.modules", {"jwt": None}):
            with pytest.raises(ValueError, match="dagster-authkit\\[alb\\]"):
                ALBOIDCAuthBackend(ALB_CONFIG.copy())

    def test_get_name(self):
        """Backend reports its registry name."""
        backend = ALBOIDCAuthBackend(ALB_CONFIG.copy())
        assert backend.get_name() == "alb_oidc"


@pytest.fixture(scope="module")
def private_key():
    """The load balancer's signing key."""
    return ec.generate_private_key(ec.SECP256R1())


@pytest.fixture(scope="module")
def other_key():
    """A key the load balancer never published."""
    return ec.generate_private_key(ec.SECP256R1())


class TestALBOIDCGetUserFromHeaders:
    """Token verification and role mapping."""

    @pytest.fixture
    def backend(self, private_key):
        """Backend whose key download returns the load balancer's public key."""
        backend = ALBOIDCAuthBackend(
            {
                **ALB_CONFIG,
                "DAGSTER_AUTH_ALB_GROUPS_CLAIM": "groups",
                "DAGSTER_AUTH_ALB_ROLE_MAP": json.dumps(
                    {
                        "Platform Admins": "ADMIN",
                        "engineering": "LAUNCHER",
                        "science": "LAUNCHER",
                        "readers": "VIEWER",
                    }
                ),
            }
        )
        backend._download_key = MagicMock(return_value=_pem(private_key))
        return backend

    # ----------------------------------------------------------
    # Accepted tokens
    # ----------------------------------------------------------

    def test_valid_token(self, backend, private_key):
        """A token signed by the expected load balancer yields the mapped user."""
        user = backend.get_user_from_headers({"x-amzn-oidc-data": make_token(private_key)})

        assert user.username == "jane@example.com"
        assert user.email == "jane@example.com"
        assert user.full_name == "Jane Doe"
        assert user.role == Role.LAUNCHER
        backend._download_key.assert_called_once_with(KID)

    def test_header_name_is_case_insensitive(self, backend, private_key):
        """HTTP header names carry no case."""
        user = backend.get_user_from_headers({"X-Amzn-Oidc-Data": make_token(private_key)})
        assert user is not None

    def test_token_without_padding(self, backend, private_key):
        """Segments with the padding stripped verify too, if the signature covers them."""
        header, claims, _ = make_token(private_key).split(".")
        signing_input = f"{header.rstrip('=')}.{claims.rstrip('=')}"
        r, s = decode_dss_signature(
            private_key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
        )
        signature = _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big")).rstrip("=")

        user = backend.get_user_from_headers({"x-amzn-oidc-data": f"{signing_input}.{signature}"})
        assert user is not None

    def test_highest_role_wins(self, backend, private_key):
        """A user in several mapped groups gets the strongest role."""
        token = make_token(private_key, {"groups": ["readers", "PLATFORM ADMINS", "science"]})
        user = backend.get_user_from_headers({"x-amzn-oidc-data": token})
        assert user.role == Role.ADMIN

    @pytest.mark.parametrize(
        "groups",
        ["engineering", "other, engineering", '["other", "engineering"]'],
    )
    def test_groups_claim_as_string(self, backend, private_key, groups):
        """Some identity providers send groups as one string."""
        token = make_token(private_key, {"groups": groups})
        user = backend.get_user_from_headers({"x-amzn-oidc-data": token})
        assert user.role == Role.LAUNCHER

    def test_username_falls_back_to_sub(self, backend, private_key):
        """Without an email the subject identifies the user."""
        token = make_token(private_key, drop_claims=("email", "name"))
        user = backend.get_user_from_headers({"x-amzn-oidc-data": token})
        assert user.username == "00u1"
        assert user.email == ""
        assert user.full_name == "00u1"

    # ----------------------------------------------------------
    # Rejected tokens
    # ----------------------------------------------------------

    def test_missing_header(self, backend):
        """No token, no user."""
        assert backend.get_user_from_headers({}) is None
        backend._download_key.assert_not_called()

    @pytest.mark.parametrize("value", ["", "garbage", "a.b.c", "a.b", ["one", "two"]])
    def test_malformed_token(self, backend, value):
        """Anything that is not a token is refused without a key download."""
        assert backend.get_user_from_headers({"x-amzn-oidc-data": value}) is None
        backend._download_key.assert_not_called()

    def test_token_from_another_load_balancer(self, backend, private_key):
        """The regional endpoint serves every ALB's key, so the signer is what tells them apart."""
        token = make_token(private_key, header={"signer": OTHER_SIGNER})
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None
        backend._download_key.assert_not_called()

    def test_token_without_signer(self, backend, private_key):
        """A token that does not name its load balancer is refused."""
        token = make_token(private_key, drop_header=("signer",))
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None
        backend._download_key.assert_not_called()

    @pytest.mark.parametrize("kid", ["", "../../latest/meta-data", "x?y=1", "a" * 36, None])
    def test_kid_that_is_not_a_key_id(self, backend, private_key, kid):
        """The key id goes into a URL, so only the load balancer's UUID form is fetched."""
        token = make_token(private_key, header={"kid": kid})
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None
        backend._download_key.assert_not_called()

    def test_token_signed_by_another_key(self, backend, other_key):
        """A correct signer in the header is worth nothing without the matching signature."""
        token = make_token(other_key)
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    def test_tampered_claims(self, backend, private_key):
        """Changing the claims breaks the signature."""
        header, _, signature = make_token(private_key).split(".")
        forged = _b64(
            json.dumps({"email": "root@example.com", "groups": ["Platform Admins"]}).encode()
        )
        assert (
            backend.get_user_from_headers({"x-amzn-oidc-data": f"{header}.{forged}.{signature}"})
            is None
        )

    def test_symmetric_algorithm_is_refused(self, backend, private_key):
        """A token signed with the public key as an HMAC secret must not verify."""
        import hashlib
        import hmac

        header = _b64(
            json.dumps({"typ": "JWT", "kid": KID, "alg": "HS256", "signer": SIGNER}).encode()
        )
        claims = _b64(
            json.dumps(
                {
                    "email": "jane@example.com",
                    "groups": ["Platform Admins"],
                    "exp": int(time.time()) + 60,
                }
            ).encode()
        )
        signing_input = f"{header}.{claims}".encode("ascii")
        signature = _b64(hmac.new(_pem(private_key), signing_input, hashlib.sha256).digest())

        token = f"{header}.{claims}.{signature}"
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    def test_unsigned_token_is_refused(self, backend):
        """alg=none must not verify."""
        header = _b64(
            json.dumps({"typ": "JWT", "kid": KID, "alg": "none", "signer": SIGNER}).encode()
        )
        claims = _b64(
            json.dumps({"email": "jane@example.com", "groups": ["Platform Admins"]}).encode()
        )
        assert backend.get_user_from_headers({"x-amzn-oidc-data": f"{header}.{claims}."}) is None

    def test_header_expiration_as_string(self, backend, private_key):
        token = make_token(private_key, header={"exp": str(int(time.time()) + 120)})
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}).role == Role.LAUNCHER

    @pytest.mark.parametrize("value", [None, "soon", [], True, 1.5, " 123", "9" * 5000])
    def test_invalid_header_expiration(self, backend, private_key, value):
        token = make_token(private_key, header={"exp": value})
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    def test_expired_header_with_future_payload_expiration(self, backend, private_key):
        now = int(time.time())
        token = make_token(private_key, {"exp": now + 3600}, header={"exp": now - 3600})
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    @pytest.mark.parametrize("client", ["another-application", None, ""])
    def test_wrong_client_on_same_load_balancer(self, backend, private_key, client):
        token = make_token(private_key, header={"client": client})
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    def test_missing_client(self, backend, private_key):
        token = make_token(private_key, drop_header=("client",))
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    def test_expired_token(self, backend, private_key):
        """A token past its expiry is refused."""
        token = make_token(private_key, {"exp": int(time.time()) - 3600})
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    def test_token_without_expiry(self, backend, private_key):
        """An IdP payload expiry cannot replace the ALB header expiry."""
        token = make_token(private_key, {"exp": int(time.time()) + 120}, drop_header=("exp",))
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    def test_token_without_identity(self, backend, private_key):
        """A user with neither email nor subject cannot be named in the audit log."""
        token = make_token(private_key, drop_claims=("email", "sub"))
        assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None

    # ----------------------------------------------------------
    # Users with no mapped group
    # ----------------------------------------------------------

    @pytest.mark.parametrize("groups", [["partners"], [], "", None])
    def test_user_without_a_mapped_group_is_denied(self, backend, private_key, groups):
        """A signed-in user outside every mapped group gets no role, not a default one."""
        token = make_token(private_key, {"groups": groups})
        with pytest.raises(AccessDeniedError) as denied:
            backend.get_user_from_headers({"x-amzn-oidc-data": token})
        assert denied.value.username == "jane@example.com"

    def test_user_without_groups_claim_is_denied(self, backend, private_key):
        """A missing groups claim is the same as no groups."""
        token = make_token(private_key, drop_claims=("groups",))
        with pytest.raises(AccessDeniedError):
            backend.get_user_from_headers({"x-amzn-oidc-data": token})

    # ----------------------------------------------------------
    # Public keys
    # ----------------------------------------------------------

    def test_key_is_downloaded_once(self, backend, private_key):
        """A key id always names the same key, so one download serves every request."""
        for _ in range(3):
            assert backend.get_user_from_headers({"x-amzn-oidc-data": make_token(private_key)})
        backend._download_key.assert_called_once_with(KID)

    def test_failed_download_refuses_the_request(self, backend, private_key):
        """Without the key the token cannot be verified."""
        backend._download_key.side_effect = OSError("no route")
        assert backend.get_user_from_headers({"x-amzn-oidc-data": make_token(private_key)}) is None

    def test_garbage_key_refuses_the_request(self, backend, private_key):
        """A response that is not a public key is treated like a failed download."""
        backend._download_key.return_value = b"<html>not a key</html>"
        assert backend.get_user_from_headers({"x-amzn-oidc-data": make_token(private_key)}) is None

    def test_failed_download_starts_a_cooldown(self, backend, private_key):
        """Unknown key ids cannot be used to make the server fetch on every request."""
        backend._download_key.side_effect = OSError("no route")
        token = make_token(private_key)

        with patch("dagster_authkit.auth.backends.alb_oidc.time.monotonic", return_value=1000.0):
            assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None
            assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is None
        assert backend._download_key.call_count == 1

        backend._download_key.side_effect = None
        backend._download_key.return_value = _pem(private_key)
        with patch("dagster_authkit.auth.backends.alb_oidc.time.monotonic", return_value=1011.0):
            assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is not None
        assert backend._download_key.call_count == 2

    def test_cooldown_does_not_block_cached_keys(self, backend, private_key):
        """A failed download for one key id leaves tokens under a known key id working."""
        known = make_token(private_key)
        assert backend.get_user_from_headers({"x-amzn-oidc-data": known}) is not None

        backend._download_key.side_effect = OSError("no route")
        unknown = make_token(private_key, header={"kid": OTHER_KID})
        assert backend.get_user_from_headers({"x-amzn-oidc-data": unknown}) is None

        assert backend.get_user_from_headers({"x-amzn-oidc-data": known}) is not None

    def test_key_cache_is_bounded(self, backend, private_key):
        """Old keys are dropped once the cache is full."""
        for index in range(backend.KEY_CACHE_SIZE + 5):
            kid = f"00000000-0000-4000-8000-{index:012d}"
            token = make_token(private_key, header={"kid": kid})
            assert backend.get_user_from_headers({"x-amzn-oidc-data": token}) is not None
        assert len(backend._keys) == backend.KEY_CACHE_SIZE

    def test_download_key_reads_the_regional_endpoint(self, private_key):
        """The key comes from the load balancer's regional endpoint, with a bounded read."""
        backend = ALBOIDCAuthBackend(ALB_CONFIG.copy())
        response = MagicMock()
        response.read.return_value = _pem(private_key)
        response.__enter__.return_value = response

        with patch(
            "dagster_authkit.auth.backends.alb_oidc.urlopen", return_value=response
        ) as mock_urlopen:
            assert backend._download_key(KID) == _pem(private_key)

        assert mock_urlopen.call_args.args[0] == (
            f"https://public-keys.auth.elb.us-east-1.amazonaws.com/{KID}"
        )
        assert mock_urlopen.call_args.kwargs["timeout"] > 0
        response.read.assert_called_once_with(backend.KEY_MAX_BYTES + 1)

    def test_download_key_rejects_an_oversized_response(self):
        """A response far larger than a public key is not a public key."""
        backend = ALBOIDCAuthBackend(ALB_CONFIG.copy())
        response = MagicMock()
        response.read.return_value = b"x" * (backend.KEY_MAX_BYTES + 1)
        response.__enter__.return_value = response

        with patch("dagster_authkit.auth.backends.alb_oidc.urlopen", return_value=response):
            with pytest.raises(ValueError):
                backend._download_key(KID)


class TestALBOIDCUnsupportedOperations:
    """Users and passwords live in the identity provider."""

    @pytest.fixture
    def backend(self):
        return ALBOIDCAuthBackend(ALB_CONFIG.copy())

    @pytest.mark.parametrize(
        "call",
        [
            lambda b: b.authenticate("jane", "secret"),
            lambda b: b.get_user("jane"),
            lambda b: b.add_user("jane", "secret", Role.VIEWER),
            lambda b: b.delete_user("jane"),
            lambda b: b.change_password("jane", "secret"),
            lambda b: b.list_users(),
            lambda b: b.change_role("jane", Role.ADMIN),
        ],
    )
    def test_not_supported(self, backend, call):
        """Every password and user-management operation is refused."""
        with pytest.raises(NotImplementedError):
            call(backend)


class TestALBOIDCThroughMiddleware:
    """The real backend behind the real middleware, as the webserver runs them."""

    SERVICE_TOKEN = "s" * 32

    @pytest.fixture
    def backend(self, private_key):
        backend = ALBOIDCAuthBackend(
            {
                **ALB_CONFIG,
                "DAGSTER_AUTH_ALB_GROUPS_CLAIM": "groups",
                "DAGSTER_AUTH_ALB_ROLE_MAP": '{"engineering": "LAUNCHER"}',
            }
        )
        backend._download_key = MagicMock(return_value=_pem(private_key))
        return backend

    async def _request(self, backend, headers):
        """Sends a GraphQL query through the middleware; returns (user or None, status or None)."""
        from dagster_authkit.core.middleware import DagsterAuthMiddleware
        from dagster_authkit.utils.config import config

        reached = []
        sent = []

        async def app(scope, receive, send):
            reached.append(scope["state"].user)

        async def send_fn(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b'{"query": "{ version }"}', "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/graphql",
            # ASGI header names arrive in lowercase.
            "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
            "query_string": b"",
            "server": ("localhost", 3000),
            "client": ("10.0.0.9", 12345),
        }

        with (
            patch.multiple(
                config, AUTH_BACKEND="alb_oidc", DAGSTER_AUTH_SERVICE_TOKEN=self.SERVICE_TOKEN
            ),
            patch("dagster_authkit.core.middleware.get_backend", return_value=backend),
        ):
            await DagsterAuthMiddleware(app)._handle_http(scope, receive, send_fn)

        return (reached[0] if reached else None), (sent[0]["status"] if sent else None)

    @pytest.mark.asyncio
    async def test_signed_in_engineer_reaches_dagster(self, backend, private_key):
        user, _ = await self._request(backend, {"x-amzn-oidc-data": make_token(private_key)})
        assert user.username == "jane@example.com"
        assert user.role == Role.LAUNCHER

    @pytest.mark.asyncio
    async def test_token_from_another_load_balancer_is_unauthorized(self, backend, private_key):
        token = make_token(private_key, header={"signer": OTHER_SIGNER})
        user, status = await self._request(backend, {"x-amzn-oidc-data": token})
        assert user is None
        assert status == 401

    @pytest.mark.asyncio
    async def test_user_outside_every_mapped_group_is_forbidden(self, backend, private_key):
        token = make_token(private_key, {"groups": ["partners"]})
        user, status = await self._request(backend, {"x-amzn-oidc-data": token})
        assert user is None
        assert status == 403

    @pytest.mark.asyncio
    async def test_request_with_nothing_is_unauthorized(self, backend):
        user, status = await self._request(backend, {})
        assert user is None
        assert status == 401

    @pytest.mark.asyncio
    async def test_in_cluster_client_with_service_token_reads(self, backend):
        user, _ = await self._request(backend, {"Dagster-Cloud-Api-Token": self.SERVICE_TOKEN})
        assert user.username == "service-token"
        assert user.role == Role.VIEWER
