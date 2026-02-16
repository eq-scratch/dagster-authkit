"""
AWS ALB OIDC Authentication Backend

Reads the JWT injected by AWS Application Load Balancer after OIDC authentication
(e.g., Auth0). The ALB handles the full OIDC flow; this backend only decodes the
resulting token to extract identity and group claims for RBAC enforcement.

Expected Header:
- x-amzn-oidc-data: JWT signed by ALB with ES256, containing user claims from the IdP

Group -> Role Mapping:
Configure via DAGSTER_AUTH_ALB_ROLE_MAP (JSON):
  {"dagster-admins":"ADMIN","dagster-editors":"EDITOR","dagster-launchers":"LAUNCHER","dagster-viewers":"VIEWER"}

AWS ALB JWT public keys are fetched from:
  https://public-keys.auth.elb.<region>.amazonaws.com/<kid>
"""

import json
import logging
import time
from typing import Any, Dict, List, Optional
from urllib.request import urlopen

from dagster_authkit.auth.backends.base import AuthBackend, AuthUser, Role

logger = logging.getLogger(__name__)

# Cache ALB public keys: kid -> (pem_bytes, fetch_timestamp)
_key_cache: Dict[str, tuple] = {}
_KEY_CACHE_TTL = 3600  # 1 hour


def _fetch_alb_public_key(region: str, kid: str) -> bytes:
    """
    Fetch the ALB signing public key for a given key ID.

    Keys are cached in-memory for up to 1 hour to avoid repeated HTTP calls.

    Args:
        region: AWS region (e.g., us-east-1)
        kid: Key ID from the JWT header

    Returns:
        PEM-encoded public key bytes
    """
    now = time.monotonic()

    cached = _key_cache.get(kid)
    if cached:
        pem, fetched_at = cached
        if now - fetched_at < _KEY_CACHE_TTL:
            return pem

    url = f"https://public-keys.auth.elb.{region}.amazonaws.com/{kid}"
    logger.debug(f"Fetching ALB public key: {url}")

    with urlopen(url, timeout=5) as resp:
        pem = resp.read()

    _key_cache[kid] = (pem, now)
    return pem


class ALBOIDCAuthBackend(AuthBackend):
    """
    Authentication backend for AWS ALB OIDC integration.

    Decodes the x-amzn-oidc-data JWT header injected by ALB after a successful
    OIDC login (Auth0, Okta, etc.). Maps IdP group claims to dagster-authkit roles.

    All configuration comes from dagster_authkit.utils.config.
    No config parsing here -- just uses what's already loaded.
    """

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)

        self.region = config.get("DAGSTER_AUTH_ALB_REGION", "us-east-1")
        self.groups_claim = config.get("DAGSTER_AUTH_ALB_GROUPS_CLAIM", "custom:groups")

        # Role map: group name (lowercase) -> Role
        raw_map = config.get("DAGSTER_AUTH_ALB_ROLE_MAP", "{}")
        if isinstance(raw_map, str):
            try:
                raw_map = json.loads(raw_map)
            except (json.JSONDecodeError, ValueError):
                logger.error(f"Failed to parse DAGSTER_AUTH_ALB_ROLE_MAP: {raw_map}")
                raw_map = {}

        self.role_map: Dict[str, Role] = {}
        for group_name, role_name in raw_map.items():
            try:
                self.role_map[group_name.lower()] = Role[role_name.upper()]
            except KeyError:
                logger.warning(f"Unknown role '{role_name}' in ALB role map, skipping")

        if not self.role_map:
            # Sensible defaults
            self.role_map = {
                "dagster-admins": Role.ADMIN,
                "dagster-editors": Role.EDITOR,
                "dagster-launchers": Role.LAUNCHER,
                "dagster-viewers": Role.VIEWER,
            }
            logger.info("Using default ALB role map (dagster-admins/editors/launchers/viewers)")

        logger.info(
            f"ALBOIDCAuthBackend initialized\n"
            f"  Region: {self.region}\n"
            f"  Groups claim: {self.groups_claim}\n"
            f"  Role map: {self.role_map}"
        )

    def get_name(self) -> str:
        return "alb_oidc"

    def get_user_from_headers(self, headers: Dict[str, str]) -> Optional[AuthUser]:
        """
        Decode the ALB OIDC JWT and return an AuthUser.

        This is the MAIN method used by the middleware in proxy mode.

        Args:
            headers: HTTP headers dict (case-insensitive keys expected)

        Returns:
            AuthUser if JWT is valid, None if missing or invalid
        """
        try:
            import jwt as pyjwt
        except ImportError:
            logger.error(
                "PyJWT is required for alb_oidc backend. "
                "Install with: pip install dagster-authkit[alb]"
            )
            return None

        headers_lower = {k.lower(): v for k, v in headers.items()}
        encoded = headers_lower.get("x-amzn-oidc-data")

        if not encoded:
            logger.warning("Missing x-amzn-oidc-data header")
            return None

        # Decode header to get kid for key lookup
        try:
            jwt_header = pyjwt.get_unverified_header(encoded)
        except pyjwt.exceptions.DecodeError as e:
            logger.error(f"Failed to decode ALB JWT header: {e}")
            return None

        kid = jwt_header.get("kid")
        if not kid:
            logger.error("ALB JWT missing kid in header")
            return None

        # Fetch public key and verify
        try:
            pub_key_pem = _fetch_alb_public_key(self.region, kid)
            pub_key = pyjwt.algorithms.ECAlgorithm.from_pem(pub_key_pem)
        except Exception as e:
            logger.error(f"Failed to fetch/parse ALB public key (kid={kid}): {e}")
            return None

        try:
            claims = pyjwt.decode(
                encoded,
                pub_key,
                algorithms=["ES256"],
                options={"verify_aud": False},
            )
        except pyjwt.ExpiredSignatureError:
            logger.warning("ALB JWT has expired")
            return None
        except pyjwt.InvalidTokenError as e:
            logger.error(f"ALB JWT validation failed: {e}")
            return None

        # Extract identity
        email = claims.get("email", "")
        username = email or claims.get("sub", "unknown")
        full_name = claims.get("name", "") or username

        # Extract groups and map to role
        groups_raw = claims.get(self.groups_claim, [])
        groups = self._normalize_groups(groups_raw)
        role = self._determine_role(groups)

        logger.info(
            f"ALB OIDC auth: {username} ({role.name})\n"
            f"  Email: {email}\n"
            f"  Groups: {groups}"
        )

        return AuthUser(
            username=username,
            role=role,
            email=email,
            full_name=full_name,
        )

    def _normalize_groups(self, groups_raw: Any) -> List[str]:
        """
        Normalize groups claim value to a list of lowercase strings.

        Handles:
        - list of strings (standard)
        - comma-separated string
        - JSON-encoded string
        - single string value
        """
        if isinstance(groups_raw, list):
            return [str(g).strip().lower() for g in groups_raw if g]

        if isinstance(groups_raw, str):
            groups_raw = groups_raw.strip()
            if not groups_raw:
                return []

            # Try JSON array
            if groups_raw.startswith("["):
                try:
                    parsed = json.loads(groups_raw)
                    if isinstance(parsed, list):
                        return [str(g).strip().lower() for g in parsed if g]
                except (json.JSONDecodeError, ValueError):
                    pass

            # Comma-separated
            if "," in groups_raw:
                return [g.strip().lower() for g in groups_raw.split(",") if g.strip()]

            # Single value
            return [groups_raw.lower()]

        return []

    def _determine_role(self, groups: List[str]) -> Role:
        """
        Map groups to the highest matching role.

        Priority: ADMIN > EDITOR > LAUNCHER > VIEWER
        """
        best_role = Role.VIEWER

        for group in groups:
            mapped = self.role_map.get(group)
            if mapped and mapped > best_role:
                best_role = mapped

        if best_role == Role.VIEWER and groups:
            present_groups = [g for g in groups if g in self.role_map]
            if not present_groups:
                logger.warning(
                    f"No group match for: {groups}\n"
                    f"  Configured groups: {list(self.role_map.keys())}\n"
                    f"  Defaulting to VIEWER"
                )

        return best_role

    # ========================================
    # Password Auth NOT Supported
    # ========================================

    def authenticate(self, username: str, password: str) -> Optional[AuthUser]:
        """Not used -- authentication handled by ALB + Auth0."""
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support password authentication.\n"
            "Authentication is handled by AWS ALB OIDC (Auth0).\n"
            "If you're seeing this error, check your AUTH_BACKEND setting."
        )

    def get_user(self, username: str) -> Optional[AuthUser]:
        """Not used -- user data comes from JWT claims."""
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support get_user().\n"
            "User data is extracted from the ALB JWT by middleware.\n"
            "If you're seeing this error, check your middleware implementation."
        )

    # ========================================
    # User Management NOT Supported
    # ========================================

    def add_user(self, *args, **kwargs) -> bool:
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support user management.\n"
            "Users are managed in Auth0."
        )

    def delete_user(self, *args, **kwargs) -> bool:
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support user management.\n"
            "Users are managed in Auth0."
        )

    def change_password(self, *args, **kwargs) -> bool:
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support password changes.\n"
            "Passwords are managed in Auth0."
        )

    def list_users(self) -> list:
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support user listing.\n"
            "Query Auth0 Management API directly."
        )

    def change_role(self, *args, **kwargs) -> bool:
        raise NotImplementedError(
            "ALBOIDCAuthBackend does not support role changes.\n"
            "Roles are determined by Auth0 group membership."
        )
