"""
Tests for the /api/v1/network-policy endpoint and the pool-level revocation it drives.
"""
import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from gateway import meta_config
from gateway.main import app
from gateway.models.exceptions import PublicNetworkDeniedError
from gateway.models.worker import WorkerPool

client = TestClient(app)
VALID_TOKEN = meta_config.AUTH_TOKEN or "test-secret-token"


@pytest.fixture(autouse=True)
def mock_auth_token(monkeypatch):
    monkeypatch.setattr(meta_config, "AUTH_TOKEN", VALID_TOKEN)


@pytest.fixture
def pool(monkeypatch):
    """A WorkerPool with empty in-memory state and no docker."""
    monkeypatch.setattr(WorkerPool, "_state_lock", asyncio.Lock())
    monkeypatch.setattr(WorkerPool, "_workers", {})
    monkeypatch.setattr(WorkerPool, "_user_to_worker_map", {})
    monkeypatch.setattr(WorkerPool, "_idle_worker_ids", set())
    monkeypatch.setattr(WorkerPool, "_public_denied_profiles", set())
    monkeypatch.setattr(WorkerPool, "_shutdown_event", None)
    destroyed = []

    async def fake_destroy(worker):
        destroyed.append(worker.container_id)

    monkeypatch.setattr(WorkerPool, "_destroy_worker", AsyncMock(side_effect=fake_destroy))
    monkeypatch.setattr(WorkerPool, "_create_background_task", lambda coro, name: coro.close())
    monkeypatch.setattr(WorkerPool, "_replenish_idle_pool", AsyncMock())
    return SimpleNamespace(destroyed=destroyed)


def add_worker(container_id, profile, network_mode, user=None):
    user = user or uuid.uuid4()
    worker = SimpleNamespace(
        container_id=container_id,
        container_name=f"code-worker-{container_id}",
        profile=profile,
        network_mode=network_mode,
        user_uuid=user,
    )
    WorkerPool._workers[container_id] = worker
    WorkerPool._user_to_worker_map[user] = container_id
    return worker


def test_network_policy_requires_auth():
    resp = client.put("/api/v1/network-policy", json={"profile": "minimal", "public_allowed": False})
    assert resp.status_code == 401


def test_network_policy_rejects_unknown_profile():
    resp = client.put(
        "/api/v1/network-policy",
        headers={"X-Auth-Token": VALID_TOKEN},
        json={"profile": "nope", "public_allowed": False},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_revoke_destroys_only_public_workers_of_the_profile(pool):
    add_worker("pub1", "minimal", "public")
    add_worker("pub2", "minimal", "public")
    add_worker("iso", "minimal", "isolated")
    add_worker("other-profile", "action-runtime", "public")

    revoked = await WorkerPool.set_public_network_policy("minimal", False)

    assert revoked == 2
    assert sorted(pool.destroyed) == ["pub1", "pub2"]
    assert set(WorkerPool._workers) == {"iso", "other-profile"}
    assert "minimal" in WorkerPool._public_denied_profiles
    assert "action-runtime" not in WorkerPool._public_denied_profiles
    assert all(cid in WorkerPool._workers for cid in WorkerPool._user_to_worker_map.values())

    # Idempotent: nothing left to destroy.
    assert await WorkerPool.set_public_network_policy("minimal", False) == 0


@pytest.mark.asyncio
async def test_denied_profile_rejects_public_but_allows_isolated(pool):
    await WorkerPool.set_public_network_policy("minimal", False)
    with pytest.raises(PublicNetworkDeniedError):
        await WorkerPool.create_session_for_user(uuid.uuid4(), profile="minimal", network_mode="public")

    iso_worker = SimpleNamespace(container_id="iso", container_name="iso", profile="minimal",
                                 network_mode="isolated", user_uuid=None, target_callback_url=None,
                                 runtime_callback_url=None, custom_env={}, bind_to_user=lambda *a, **k: None)
    with patch.object(WorkerPool, "_create_worker", AsyncMock(return_value=iso_worker)):
        worker = await WorkerPool.create_session_for_user(uuid.uuid4(), profile="minimal", network_mode="isolated")
    assert worker is iso_worker

    await WorkerPool.set_public_network_policy("minimal", True)
    assert "minimal" not in WorkerPool._public_denied_profiles


@pytest.mark.asyncio
async def test_public_worker_created_during_revocation_never_commits(pool):
    """A request that passed the early check must still be rejected when it commits."""
    user = uuid.uuid4()
    created = SimpleNamespace(container_id="late", container_name="late", profile="minimal",
                              network_mode="public", user_uuid=None, target_callback_url=None,
                              runtime_callback_url=None, custom_env={}, bind_to_user=lambda *a, **k: None)

    async def slow_create(**kwargs):
        await WorkerPool.set_public_network_policy("minimal", False)  # revoked mid-creation
        return created

    with patch.object(WorkerPool, "_create_worker", AsyncMock(side_effect=slow_create)):
        with pytest.raises(PublicNetworkDeniedError):
            await WorkerPool.create_session_for_user(user, profile="minimal", network_mode="public")

    assert "late" not in WorkerPool._workers
    assert user not in WorkerPool._user_to_worker_map
    assert pool.destroyed == ["late"]


def test_sessions_route_returns_403_when_public_is_revoked():
    with patch(
        "gateway.models.worker.WorkerPool.create_session_for_user",
        new=AsyncMock(side_effect=PublicNetworkDeniedError("minimal")),
    ):
        resp = client.post(
            "/api/v1/sessions",
            headers={"X-Auth-Token": VALID_TOKEN},
            json={"user_uuid": str(uuid.uuid4()), "profile": "minimal", "network": "public"},
        )
    assert resp.status_code == 403
