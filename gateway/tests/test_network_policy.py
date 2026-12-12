"""
Tests for the /api/v1/network-policy endpoint and the ownership-scoped, persisted policy behind it.
"""
import asyncio
import json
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
HEADERS = {"X-Auth-Token": VALID_TOKEN}
OWNER = "tenant-a"
SEP = chr(0)


@pytest.fixture(autouse=True)
def mock_auth_token(monkeypatch):
    monkeypatch.setattr(meta_config, "AUTH_TOKEN", VALID_TOKEN)


@pytest.fixture
def pool(monkeypatch, tmp_path):
    """A WorkerPool with empty in-memory state, a temp policy file and no docker."""
    policy_file = tmp_path / "network_policy.json"
    monkeypatch.setattr(WorkerPool, "NETWORK_POLICY_FILE", str(policy_file))
    monkeypatch.setattr(WorkerPool, "_state_lock", asyncio.Lock())
    monkeypatch.setattr(WorkerPool, "_workers", {})
    monkeypatch.setattr(WorkerPool, "_pending_destruction", {})
    monkeypatch.setattr(WorkerPool, "_user_to_worker_map", {})
    monkeypatch.setattr(WorkerPool, "_idle_worker_ids", set())
    monkeypatch.setattr(WorkerPool, "_public_policy", {})
    monkeypatch.setattr(WorkerPool, "_shutdown_event", None)
    destroyed = []

    async def fake_destroy(worker):
        destroyed.append(worker.container_id)

    monkeypatch.setattr(WorkerPool, "_destroy_worker", AsyncMock(side_effect=fake_destroy))
    monkeypatch.setattr(WorkerPool, "_create_background_task", lambda coro, name: coro.close())
    monkeypatch.setattr(WorkerPool, "_replenish_idle_pool", AsyncMock())
    return SimpleNamespace(destroyed=destroyed, file=policy_file)


def add_worker(container_id, profile, network_mode, owner=OWNER):
    user = uuid.uuid4()
    worker = SimpleNamespace(
        container_id=container_id, container_name=f"code-worker-{container_id}", profile=profile,
        network_mode=network_mode, owner=owner, user_uuid=user,
    )
    WorkerPool._workers[container_id] = worker
    WorkerPool._user_to_worker_map[user] = container_id
    return worker


def fake_worker(container_id, network_mode):
    return SimpleNamespace(container_id=container_id, container_name=container_id, profile="minimal",
                           network_mode=network_mode, owner=None, user_uuid=None, target_callback_url=None,
                           runtime_callback_url=None, custom_env={}, bind_to_user=lambda *a, **k: None)


def test_network_policy_requires_auth():
    body = {"profile": "minimal", "owner": OWNER, "public_allowed": False}
    assert client.put("/api/v1/network-policy", json=body).status_code == 401
    assert client.get("/api/v1/network-policy", params={"profile": "minimal", "owner": OWNER}).status_code == 401


def test_network_policy_validates_input():
    for body in ({"profile": "nope", "owner": OWNER}, {"profile": "minimal", "owner": "  "}):
        resp = client.put("/api/v1/network-policy", headers=HEADERS, json={**body, "public_allowed": False})
        assert resp.status_code == 400


@pytest.mark.asyncio
async def test_policy_defaults_to_denied_and_is_readable(pool):
    params = {"profile": "minimal", "owner": OWNER}
    resp = client.get("/api/v1/network-policy", headers=HEADERS, params=params)
    assert resp.status_code == 200 and resp.json()["public_allowed"] is False
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    resp = client.get("/api/v1/network-policy", headers=HEADERS, params=params)
    assert resp.json()["public_allowed"] is True


@pytest.mark.asyncio
async def test_public_requires_explicit_allow_for_owned_sessions_only(pool):
    with pytest.raises(PublicNetworkDeniedError):
        await WorkerPool.create_session_for_user(uuid.uuid4(), profile="minimal", network_mode="public", owner=OWNER)

    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    with patch.object(WorkerPool, "_create_worker", AsyncMock(return_value=fake_worker("pub", "public"))):
        worker = await WorkerPool.create_session_for_user(uuid.uuid4(), profile="minimal", network_mode="public", owner=OWNER)
    assert worker.container_id == "pub" and worker.owner == OWNER

    # A different owner is not covered by tenant-a's allowance.
    with pytest.raises(PublicNetworkDeniedError):
        await WorkerPool.create_session_for_user(uuid.uuid4(), profile="minimal", network_mode="public", owner="tenant-b")

    # Sessions without an owner are not governed by the policy (unchanged behaviour).
    with patch.object(WorkerPool, "_create_worker", AsyncMock(return_value=fake_worker("anon", "public"))):
        worker = await WorkerPool.create_session_for_user(uuid.uuid4(), profile="minimal", network_mode="public")
    assert worker.container_id == "anon"


@pytest.mark.asyncio
async def test_revoke_destroys_only_public_workers_of_that_owner_and_profile(pool):
    add_worker("pub1", "minimal", "public")
    add_worker("pub2", "minimal", "public")
    add_worker("iso", "minimal", "isolated")
    add_worker("other-profile", "action-runtime", "public")
    add_worker("other-owner", "minimal", "public", owner="tenant-b")
    add_worker("unowned", "minimal", "public", owner=None)

    revoked = await WorkerPool.set_public_network_policy("minimal", OWNER, False)

    assert revoked == 2
    assert sorted(pool.destroyed) == ["pub1", "pub2"]
    assert set(WorkerPool._workers) == {"iso", "other-profile", "other-owner", "unowned"}
    assert all(cid in WorkerPool._workers for cid in WorkerPool._user_to_worker_map.values())
    assert await WorkerPool.set_public_network_policy("minimal", OWNER, False) == 0


@pytest.mark.asyncio
async def test_isolated_sessions_are_never_blocked(pool):
    with patch.object(WorkerPool, "_create_worker", AsyncMock(return_value=fake_worker("iso", "isolated"))):
        worker = await WorkerPool.create_session_for_user(uuid.uuid4(), profile="minimal", network_mode="isolated", owner=OWNER)
    assert worker.container_id == "iso"


@pytest.mark.asyncio
async def test_public_worker_created_during_revocation_never_commits(pool):
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    user = uuid.uuid4()

    async def slow_create(**kwargs):
        await WorkerPool.set_public_network_policy("minimal", OWNER, False)  # revoked mid-creation
        return fake_worker("late", "public")

    with patch.object(WorkerPool, "_create_worker", AsyncMock(side_effect=slow_create)):
        with pytest.raises(PublicNetworkDeniedError):
            await WorkerPool.create_session_for_user(user, profile="minimal", network_mode="public", owner=OWNER)

    assert "late" not in WorkerPool._workers
    assert user not in WorkerPool._user_to_worker_map
    assert pool.destroyed == ["late"]


@pytest.mark.asyncio
async def test_policy_survives_gateway_restart_and_missing_state_denies(pool, monkeypatch):
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    await WorkerPool.set_public_network_policy("minimal", "tenant-b", False)
    assert json.loads(pool.file.read_text()) == {f"{OWNER}{SEP}minimal": True, f"tenant-b{SEP}minimal": False}

    # Restart: state is reloaded from the file, so neither allow nor deny is lost.
    monkeypatch.setattr(WorkerPool, "_public_policy", WorkerPool._load_network_policy())
    assert await WorkerPool.get_public_network_policy("minimal", OWNER) is True
    assert await WorkerPool.get_public_network_policy("minimal", "tenant-b") is False

    # A stale client cannot restore public access after a revoke that happened before the restart.
    with pytest.raises(PublicNetworkDeniedError):
        await WorkerPool.create_session_for_user(uuid.uuid4(), profile="minimal", network_mode="public", owner="tenant-b")

    # Lost or corrupt file: fail closed.
    pool.file.write_text("{not json")
    assert WorkerPool._load_network_policy() == {}
    pool.file.unlink()
    assert WorkerPool._load_network_policy() == {}


@pytest.mark.asyncio
async def test_failed_persist_does_not_change_policy(pool, monkeypatch):
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)

    def boom(cls):
        raise OSError("disk")

    monkeypatch.setattr(WorkerPool, "_persist_network_policy", classmethod(boom))
    with pytest.raises(OSError):
        await WorkerPool.set_public_network_policy("minimal", OWNER, False)
    assert await WorkerPool.get_public_network_policy("minimal", OWNER) is True


def test_sessions_route_returns_403_and_passes_owner():
    create = AsyncMock(side_effect=PublicNetworkDeniedError("minimal", OWNER))
    with patch("gateway.models.worker.WorkerPool.create_session_for_user", new=create):
        resp = client.post(
            "/api/v1/sessions", headers=HEADERS,
            json={"user_uuid": str(uuid.uuid4()), "profile": "minimal", "network": "public", "owner": OWNER},
        )
    assert resp.status_code == 403
    assert create.call_args.kwargs["owner"] == OWNER


def reusable_worker(container_id, owner):
    user = uuid.uuid4()
    worker = SimpleNamespace(
        container_id=container_id, container_name=f"code-worker-{container_id}", profile="minimal",
        network_mode="public", owner=owner, user_uuid=user, allowed_hosts=[], custom_env={},
        cpu_limit=None, memory_limit_mb=None, target_callback_url=None, runtime_callback_url=None,
        touch=lambda: None,
    )
    WorkerPool._workers[container_id] = worker
    WorkerPool._user_to_worker_map[user] = container_id
    return user, worker


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_owner", [None, "tenant-a"])
async def test_worker_of_another_owner_is_never_reused(pool, previous_owner):
    """Reusing it would leave worker.owner stale and let a later revoke miss it."""
    user, old = reusable_worker("old", previous_owner)
    await WorkerPool.set_public_network_policy("minimal", "tenant-b", True)
    pool.destroyed.clear()

    def bind(*args, **kwargs):
        return None

    fresh = fake_worker("fresh", "public")
    fresh.bind_to_user = bind
    with patch.object(WorkerPool, "_create_worker", AsyncMock(return_value=fresh)):
        worker = await WorkerPool.create_session_for_user(user, profile="minimal", network_mode="public", owner="tenant-b")

    assert worker is fresh and worker.owner == "tenant-b"
    assert pool.destroyed == ["old"], "the worker of the other owner must be destroyed, not reused"
    assert "old" not in WorkerPool._workers

    # Revoking tenant-b now destroys the worker created for it.
    pool.destroyed.clear()
    assert await WorkerPool.set_public_network_policy("minimal", "tenant-b", False) == 1
    assert pool.destroyed == ["fresh"]
    assert not [w for w in WorkerPool._workers.values() if w.network_mode == "public" and w.owner == "tenant-b"]


@pytest.mark.asyncio
async def test_worker_of_the_same_owner_is_still_reused(pool):
    user, existing = reusable_worker("same", "tenant-b")
    await WorkerPool.set_public_network_policy("minimal", "tenant-b", True)
    create = AsyncMock()
    with patch.object(WorkerPool, "_create_worker", create):
        worker = await WorkerPool.create_session_for_user(user, profile="minimal", network_mode="public", owner="tenant-b")
    assert worker is existing
    create.assert_not_called()
