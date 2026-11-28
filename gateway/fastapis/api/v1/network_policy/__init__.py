"""
/network-policy endpoint for Gateway service.
Allows or revokes public network access for sessions of a profile.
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
    public_allowed: bool


class NetworkPolicyResponse(BaseModel):
    profile: str
    public_allowed: bool
    revoked_workers: int


@router.put("", response_model=NetworkPolicyResponse)
async def set_network_policy(request: NetworkPolicyRequest) -> NetworkPolicyResponse:
    """
    Allow or revoke public network access for one profile.

    Revoking (`public_allowed=false`) atomically destroys every live worker of the
    profile that was created with `network=public` and rejects further public
    session requests for it with 403 until access is allowed again. Workers of other
    profiles, and isolated workers of the same profile, are not touched. The call is
    idempotent. The policy is held in memory and resets when the gateway restarts,
    which also discards all workers.
    """
    if request.profile not in SUPPORTED_PROFILES:
        raise_bad_request(f"Unsupported profile: {request.profile}")
    revoked = await WorkerPool.set_public_network_policy(request.profile, request.public_allowed)
    l.info(
        f"Network policy: profile={request.profile} public_allowed={request.public_allowed} "
        f"revoked_workers={revoked}"
    )
    return NetworkPolicyResponse(
        profile=request.profile,
        public_allowed=request.public_allowed,
        revoked_workers=revoked,
    )
