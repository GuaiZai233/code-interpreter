"""
/network-policy endpoint for Gateway service.
Allows, revokes and reads public network access for the sessions of an owner and profile.
"""
from loguru import logger as l
from pydantic import BaseModel

from gateway.fastapis.tagged_api_router import TaggedAPIRouter
from gateway.models.worker import WorkerPool
from gateway.utils.http_exceptions import raise_bad_request

router = TaggedAPIRouter(prefix="/network-policy", tag="Network policy")

SUPPORTED_PROFILES = {"go-builder", "action-runtime", "minimal"}


class NetworkPolicyRequest(BaseModel):
    profile: str
    owner: str
    public_allowed: bool


class NetworkPolicyResponse(BaseModel):
    profile: str
    owner: str
    public_allowed: bool
    revoked_workers: int = 0


def _validate(profile: str, owner: str) -> None:
    if profile not in SUPPORTED_PROFILES:
        raise_bad_request(f"Unsupported profile: {profile}")
    if not owner.strip():
        raise_bad_request("owner must not be empty")


@router.get("", response_model=NetworkPolicyResponse)
async def get_network_policy(profile: str, owner: str) -> NetworkPolicyResponse:
    """
    Read whether public networking is currently allowed for (owner, profile).

    Anything that was never explicitly allowed (including after losing the policy file) reads
    as not allowed. Read-only: callers use it to confirm the policy before relying on it.
    """
    _validate(profile, owner)
    allowed = await WorkerPool.get_public_network_policy(profile, owner)
    return NetworkPolicyResponse(profile=profile, owner=owner, public_allowed=allowed)


@router.put("", response_model=NetworkPolicyResponse)
async def set_network_policy(request: NetworkPolicyRequest) -> NetworkPolicyResponse:
    """
    Allow or revoke public network access for one (owner, profile).

    Sessions created with an `owner` may only use `network=public` while the policy of their
    (owner, profile) is explicitly allowed; otherwise the request is rejected with 403. The
    decision is persisted, so a gateway restart does not widen access. Revoking
    (`public_allowed=false`) atomically destroys every live public worker of that owner and
    profile. Other owners, other profiles and isolated workers are not touched, and sessions
    without an owner are not governed by the policy. The call is idempotent.
    """
    _validate(request.profile, request.owner)
    revoked = await WorkerPool.set_public_network_policy(request.profile, request.owner, request.public_allowed)
    l.info(
        f"Network policy: profile={request.profile} owner={request.owner} "
        f"public_allowed={request.public_allowed} revoked_workers={revoked}"
    )
    return NetworkPolicyResponse(
        profile=request.profile,
        owner=request.owner,
        public_allowed=request.public_allowed,
        revoked_workers=revoked,
    )
