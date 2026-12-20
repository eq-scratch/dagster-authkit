"""
AWS ALB OIDC Authentication Backend

An Application Load Balancer with an ``authenticate-oidc`` action runs the whole
OIDC login (Okta, Auth0, Cognito, ...) and forwards each request with the user's
claims in a token it signs itself. This backend verifies that token and maps the
user's groups to a role. It handles no passwords and no sessions.

Expected Header:
- x-amzn-oidc-data: JWT signed by the load balancer with ES256

What is checked, in this order:
1. The token header names our load balancer (``signer``). The regional key
   endpoint serves the keys of every load balancer in the region, so a valid
   signature alone only proves that *some* ALB issued the token.
2. The key id (``kid``) has the load balancer's UUID form, before it is put in a URL.
3. The ES256 signature, against the key from
   https://public-keys.auth.elb.<region>.amazonaws.com/<kid>
4. The signed header's ``client`` and ``exp``. The payload may have its own expiry.

Group -> Role Mapping:
Configure via DAGSTER_AUTH_ALB_ROLE_MAP (JSON, group names matched case-insensitively):
  {"dagster-admins":"ADMIN","dagster-editors":"EDITOR","dagster-launchers":"LAUNCHER","dagster-viewers":"VIEWER"}

A user in none of the mapped groups is refused (AccessDeniedError), not given a default role.
"""

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional
from urllib.request import urlopen

from dagster_authkit.auth.backends.base import AccessDeniedError, AuthBackend, AuthUser, Role

logger = logging.getLogger(__name__)

ALB_OIDC_DATA_HEADER = "x-amzn-oidc-data"

_SIGNER_PATTERN = re.compile(
    r"arn:aws[a-z-]*:elasticloadbalancing:(?P<region>[a-z0-9-]+):\d{12}:loadbalancer/app/[^/\s]+/[0-9a-f]+"
)
_REGION_PATTERN = re.compile(r"[a-z]{2}(-[a-z]+)+-\d+")
_KID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_DEFAULT_ROLE_MAP = {
    "dagster-admins": Role.ADMIN,
    "dagster-editors": Role.EDITOR,
    "dagster-launchers": Role.LAUNCHER,
    "dagster-viewers": Role.VIEWER,
}


class ALBOIDCAuthBackend(AuthBackend):
    """
    Authentication backend for AWS ALB OIDC integration.

    ALL configuration comes from dagster_authkit.utils.config.
    Invalid configuration raises ValueError here, so a misconfigured server
    does not start.
    """

    # A key id always names the same key and load balancers rotate keys rarely,
    # so a few entries with no expiry are enough.
    KEY_CACHE_SIZE = 32
    # A P-256 public key in PEM is under 200 bytes.
    KEY_MAX_BYTES = 4096
    KEY_FETCH_TIMEOUT_SECONDS = 5
    # After a failed download no other key is fetched for this long. The fetch
    # blocks the server, and without the pause a caller could trigger one per
    # request by sending made-up key ids.
    KEY_FETCH_COOLDOWN_SECONDS = 10
    CLOCK_SKEW_LEEWAY_SECONDS = 10

    def __init__(self, config: Dict[str, Any]):
        """
        Initialise the backend from the ALB settings.

        Args:
            config: Dict from ``AuthConfig`` containing the expected signer,
                    region, groups claim and role map.

        Raises:
            ValueError: If the signer, the region or the role map is missing or invalid.
        """
        super().__init__(config)

        # Checked here, not per request: without these every request would get
        # a 401 from a server that looks healthy.
        try:
            import cryptography  # noqa: F401
            import jwt  # noqa: F401
        except ImportError as e:
            raise ValueError(
                "PyJWT and cryptography are required for the alb_oidc backend. "
                "Install with: pip install 'dagster-authkit[alb]'"
            ) from e

        self.expected_signer = (config.get("DAGSTER_AUTH_ALB_EXPECTED_SIGNER") or "").strip()
        signer_match = _SIGNER_PATTERN.fullmatch(self.expected_signer)
        if not signer_match:
            raise ValueError(
                "DAGSTER_AUTH_BACKEND=alb_oidc requires DAGSTER_AUTH_ALB_EXPECTED_SIGNER to be "
                "the ARN of the Application Load Balancer that authenticates users "
                "(arn:aws:elasticloadbalancing:<region>:<account>:loadbalancer/app/<name>/<id>). "
                "Without it a token issued by any other load balancer in the region would be accepted."
            )

        self.expected_client_id = (config.get("DAGSTER_AUTH_ALB_EXPECTED_CLIENT_ID") or "").strip()
        if not self.expected_client_id:
            raise ValueError(
                "DAGSTER_AUTH_ALB_EXPECTED_CLIENT_ID must identify the OIDC client for this app."
            )

        self.region = (config.get("DAGSTER_AUTH_ALB_REGION") or signer_match["region"]).strip()
        if not _REGION_PATTERN.fullmatch(self.region):
            raise ValueError(f"Invalid DAGSTER_AUTH_ALB_REGION: {self.region!r}")

        self.groups_claim = config.get("DAGSTER_AUTH_ALB_GROUPS_CLAIM") or "custom:groups"
        self.role_map = self._parse_role_map(config.get("DAGSTER_AUTH_ALB_ROLE_MAP"))

        self._keys: "OrderedDict[str, Any]" = OrderedDict()
        self._keys_lock = threading.Lock()
        self._no_fetch_before = 0.0

        logger.info(
            f"ALBOIDCAuthBackend initialized\n"
            f"  Expected signer: {self.expected_signer}\n"
            f"  Region: {self.region}\n"
            f"  Groups claim: {self.groups_claim}\n"
            f"  Role map: { {group: role.name for group, role in self.role_map.items()} }"
        )

    @staticmethod
    def _parse_role_map(raw: Any) -> Dict[str, Role]:
        """
        Parse DAGSTER_AUTH_ALB_ROLE_MAP into {lowercase group name: Role}.

        Args:
            raw: JSON object as a string (or an already-parsed dict). Unset means the defaults.

        Raises:
            ValueError: If the value is not a non-empty JSON object of group -> role name.
        """
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return dict(_DEFAULT_ROLE_MAP)

        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError as e:
                raise ValueError(f"DAGSTER_AUTH_ALB_ROLE_MAP is not valid JSON: {e}") from e

        if not isinstance(raw, dict) or not raw:
            raise ValueError(
                "DAGSTER_AUTH_ALB_ROLE_MAP must be a non-empty JSON object of group name -> role"
            )

        role_map: Dict[str, Role] = {}
        for group_name, role_name in raw.items():
            try:
                role_map[str(group_name).strip().lower()] = Role[str(role_name).upper()]
            except KeyError:
                raise ValueError(
                    f"DAGSTER_AUTH_ALB_ROLE_MAP: unknown role {role_name!r} for group "
                    f"{group_name!r}. Must be one of: {', '.join(role.name for role in Role)}"
                ) from None
        return role_map

    def get_name(self) -> str:
        return "alb_oidc"

    # ========================================
    # ALB-SPECIFIC: Token Verification
    # ========================================

    def get_user_from_headers(self, headers: Dict[str, Any]) -> Optional[AuthUser]:
        """
        Verifies the load balancer's token and returns the user it describes.

        This is the MAIN method used by the middleware in proxy mode.

        Args:
            headers: HTTP headers dict (case-insensitive)

        Returns:
            AuthUser if the token is valid, None if it is missing or does not verify

        Raises:
            AccessDeniedError: If the token is valid but the user is in no mapped group
        """
        headers_lower = {k.lower(): v for k, v in headers.items()}
        token = headers_lower.get(ALB_OIDC_DATA_HEADER)
        if not token or not isinstance(token, str):
            logger.debug("ALB OIDC auth: no usable %s header", ALB_OIDC_DATA_HEADER)
            return None

        claims = self._verify(token)
        if claims is None:
            return None

        email = str(claims.get("email") or "")
        username = email or str(claims.get("sub") or "")
        if not username:
            logger.warning("ALB OIDC auth: token carries neither email nor sub")
            return None
        full_name = str(claims.get("name") or "") or username

        groups = self._normalize_groups(claims.get(self.groups_claim))
        role = self._determine_role(groups)
        if role is None:
            logger.warning(
                "ALB OIDC auth: user '%s' is in no mapped group; access refused", username
            )
            logger.debug("   Groups: %s; expected one of: %s", groups, list(self.role_map.keys()))
            raise AccessDeniedError(
                username, "Your account is not in a group that has access to Dagster."
            )

        # Per-request detail (incl. PII: email, groups) only at DEBUG.
        logger.debug(
            "ALB OIDC auth: user '%s' authenticated\n   Groups: %s\n   Role: %s",
            username,
            groups,
            role.name,
        )

        return AuthUser(username=username, role=role, email=email, full_name=full_name)

    def _verify(self, token: str) -> Optional[Dict[str, Any]]:
        """Returns the token's claims if it was signed by the expected load balancer."""
        import jwt as pyjwt

        try:
            header = pyjwt.get_unverified_header(token)
        except pyjwt.PyJWTError as e:
            logger.warning("ALB OIDC auth: unreadable token header: %s", e)
            return None

        # Checked before any key is fetched: a token from another load balancer
        # (or a made-up one) costs us nothing. The signature covers the header,
        # so a caller cannot put our ARN on a token that another ALB signed.
        if header.get("signer") != self.expected_signer:
            logger.warning(
                "ALB OIDC auth: token signer %r is not the expected load balancer",
                header.get("signer"),
            )
            return None

        kid = header.get("kid")
        if not isinstance(kid, str) or not _KID_PATTERN.fullmatch(kid):
            logger.warning("ALB OIDC auth: token key id is not a load balancer key id")
            return None

        public_key = self._get_public_key(kid)
        if public_key is None:
            return None

        try:
            claims = pyjwt.decode(
                token,
                public_key,
                algorithms=["ES256"],
                leeway=self.CLOCK_SKEW_LEEWAY_SECONDS,
                # ALB puts client and expiry in the signed header. PyJWT also
                # checks an IdP payload expiry if the user info includes one.
                options={"verify_aud": False, "verify_iss": False},
            )
            if header.get("client") != self.expected_client_id:
                logger.warning("ALB OIDC auth: unexpected client ID")
                return None

            expires = header.get("exp")
            if isinstance(expires, str) and re.fullmatch(r"[0-9]{1,12}", expires):
                expires = int(expires)
            if type(expires) is not int or expires <= 0 or expires >= 10**12:
                logger.warning("ALB OIDC auth: missing or invalid header expiry")
                return None
            if expires <= time.time() - self.CLOCK_SKEW_LEEWAY_SECONDS:
                raise pyjwt.ExpiredSignatureError("Expired ALB header")
            return claims
        except pyjwt.ExpiredSignatureError:
            logger.warning("ALB OIDC auth: token has expired")
        except (pyjwt.PyJWTError, TypeError, ValueError, OverflowError) as e:
            logger.warning("ALB OIDC auth: token did not verify: %s", e)
        return None

    # ========================================
    # ALB-SPECIFIC: Public Keys
    # ========================================

    def _get_public_key(self, kid: str) -> Optional[Any]:
        """Returns the load balancer's public key for ``kid``, from the cache or the endpoint."""
        with self._keys_lock:
            public_key = self._keys.get(kid)
            if public_key is not None:
                self._keys.move_to_end(kid)
                return public_key

            now = time.monotonic()
            if now < self._no_fetch_before:
                logger.warning("ALB OIDC auth: key %s not fetched, a recent download failed", kid)
                return None

            try:
                from cryptography.hazmat.primitives.serialization import load_pem_public_key

                public_key = load_pem_public_key(self._download_key(kid))
            except Exception:
                self._no_fetch_before = now + self.KEY_FETCH_COOLDOWN_SECONDS
                # The cooldown keeps this to one traceback per pause.
                logger.exception("ALB OIDC auth: failed to fetch public key (kid=%s)", kid)
                return None

            self._keys[kid] = public_key
            while len(self._keys) > self.KEY_CACHE_SIZE:
                self._keys.popitem(last=False)
            return public_key

    def _download_key(self, kid: str) -> bytes:
        """
        Downloads the PEM public key for ``kid`` from the regional endpoint.

        This call blocks. It happens once per key id.

        Raises:
            ValueError: If the response is larger than a public key can be.
            OSError: If the endpoint cannot be reached or answers with an error.
        """
        url = f"https://public-keys.auth.elb.{self.region}.amazonaws.com/{kid}"
        logger.debug("Fetching ALB public key: %s", url)

        with urlopen(url, timeout=self.KEY_FETCH_TIMEOUT_SECONDS) as response:
            pem = response.read(self.KEY_MAX_BYTES + 1)

        if len(pem) > self.KEY_MAX_BYTES:
            raise ValueError(f"public key response for kid={kid} is too large")
        return pem

    # ========================================
    # ALB-SPECIFIC: Groups and Roles
    # ========================================

    def _normalize_groups(self, groups_raw: Any) -> List[str]:
        """
        Normalize the groups claim to a list of lowercase strings.

        Handles:
        - list of strings (standard)
        - JSON-encoded array in a string
        - comma-separated string
        - single string value
        """
        if isinstance(groups_raw, list):
            return [str(g).strip().lower() for g in groups_raw if g]

        if isinstance(groups_raw, str):
            groups_raw = groups_raw.strip()
            if not groups_raw:
                return []

            if groups_raw.startswith("["):
                try:
                    parsed = json.loads(groups_raw)
                    if isinstance(parsed, list):
                        return [str(g).strip().lower() for g in parsed if g]
                except ValueError:
                    pass

            if "," in groups_raw:
                return [g.strip().lower() for g in groups_raw.split(",") if g.strip()]

            return [groups_raw.lower()]

        return []

    def _determine_role(self, groups: List[str]) -> Optional[Role]:
        """
        Maps groups to the highest matching role.

        Returns:
            The strongest role among the user's mapped groups, None if no group is mapped
        """
        roles = [self.role_map[group] for group in groups if group in self.role_map]
        return max(roles) if roles else None

    # ========================================
    # Password Auth NOT Supported
    # ========================================

    def authenticate(self, username: str, password: str) -> Optional[AuthUser]:
        """
        NOT USED. Authentication happens at the load balancer, not here.

        Raises:
            NotImplementedError: Always (passwords handled by the identity provider)
        """
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support password authentication.\n"
            "Authentication is handled by the AWS load balancer and its identity provider.\n"
            "If you're seeing this error, check your AUTH_BACKEND setting."
        )

    def get_user(self, username: str) -> Optional[AuthUser]:
        """
        NOT USED. User data comes from the load balancer's token, not database lookups.

        Raises:
            NotImplementedError: Always (user data from the token)
        """
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support get_user().\n"
            "User data is extracted from the load balancer's token by middleware.\n"
            "If you're seeing this error, check your middleware implementation."
        )

    # ========================================
    # User Management NOT Supported
    # (Users managed in the identity provider)
    # ========================================

    def add_user(self, *args, **kwargs) -> bool:
        """Not supported - users managed in the identity provider."""
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support user management.\n"
            "Users are managed in your identity provider."
        )

    def delete_user(self, *args, **kwargs) -> bool:
        """Not supported - users managed in the identity provider."""
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support user management.\n"
            "Users are managed in your identity provider."
        )

    def change_password(self, *args, **kwargs) -> bool:
        """Not supported - passwords managed in the identity provider."""
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support password changes.\n"
            "Passwords are managed in your identity provider."
        )

    def list_users(self) -> List[AuthUser]:
        """Not supported - query the identity provider directly."""
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support user listing.\n"
            "Query your identity provider directly."
        )

    def change_role(self, *args, **kwargs) -> bool:
        """Not supported - roles managed via identity provider groups."""
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support role changes.\n"
            "Roles are determined by group membership in your identity provider."
        )
