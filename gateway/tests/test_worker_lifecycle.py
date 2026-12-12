"""Runtime worker recycling and concurrent session binding without Docker or real sleeps."""
import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiodocker.exceptions import DockerError
from fastapi import HTTPException

from gateway.models.exceptions import WorkerProvisionError
from gateway.models.shell import ShellExecRequest
from gateway.models.virtual_disk import VirtualDisk
from gateway.models.worker import Worker, WorkerPool

OWNER = "example-owner"


@pytest.fixture
def pool(monkeypatch, tmp_path):
    state = SimpleNamespace(now=100, destroyed=[], docker=MagicMock())
    monkeypatch.setattr("gateway.models.worker.time", SimpleNamespace(time=lambda: state.now))
    monkeypatch.setattr(WorkerPool, "WORKER_IDLE_TIMEOUT", 10)
    monkeypatch.setattr(WorkerPool, "NETWORK_POLICY_FILE", str(tmp_path / "policy.json"))
    monkeypatch.setattr(WorkerPool, "_state_lock", asyncio.Lock())
    monkeypatch.setattr(WorkerPool, "_workers", {})
    monkeypatch.setattr(WorkerPool, "_pending_destruction", {})
    monkeypatch.setattr(WorkerPool, "_user_to_worker_map", {})
    monkeypatch.setattr(WorkerPool, "_idle_worker_ids", set())
    monkeypatch.setattr(WorkerPool, "_public_policy", {})
    monkeypatch.setattr(WorkerPool, "_shutdown_event", None)
    monkeypatch.setattr(WorkerPool, "_creation_semaphore", MagicMock(spec=asyncio.Semaphore))
    monkeypatch.setattr(WorkerPool, "_create_background_task", lambda coro, name: coro.close())
    monkeypatch.setattr(WorkerPool, "_is_container_alive", AsyncMock(return_value=True))
    containers = {}

    def container(container_id):
        async def delete(*, force):
            assert force
            state.destroyed.append(container_id)

        if container_id not in containers:
            containers[container_id] = SimpleNamespace(delete=AsyncMock(side_effect=delete))
        return containers[container_id]

    state.docker.containers.container = container
    monkeypatch.setattr(WorkerPool, "_docker", state.docker)
    return state


def fake_worker(container_id, network_mode):
    return Worker(
        container_id=container_id, container_name=f"code-worker-{container_id}",
        internal_url=f"http://{container_id}:8000", vdisk=MagicMock(spec=VirtualDisk),
        network_mode=network_mode,
    )


def add_worker(container_id, network_mode="isolated", owner=None):
    worker = fake_worker(container_id, network_mode)
    worker.owner = owner
    worker.bind_to_user(uuid.uuid4(), network_mode=network_mode)
    WorkerPool._workers[container_id] = worker
    WorkerPool._user_to_worker_map[worker.user_uuid] = container_id
    return worker


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,owner", [("isolated", None), ("public", None), ("public", OWNER), ("allowlist", OWNER)])
async def test_last_operation_restarts_idle_clock_even_on_cancellation(pool, monkeypatch, mode, owner):
    worker = add_worker("running", mode, owner)
    started = asyncio.Queue()
    http = MagicMock()

    async def result():
        reply = asyncio.get_running_loop().create_future()
        started.put_nowait(reply)
        return await reply

    http.post.return_value.__aenter__.return_value = SimpleNamespace(status=200, json=result)
    monkeypatch.setattr(Worker, "get_http_session", lambda: http)
    request = ShellExecRequest(command="true")
    first = asyncio.create_task(worker.shell_exec(request))
    reply = await asyncio.wait_for(started.get(), timeout=2)
    second = asyncio.create_task(worker.shell_exec(request))
    await asyncio.wait_for(started.get(), timeout=2)
    pool.now += 20
    await WorkerPool._recycle_once()
    assert not pool.destroyed
    reply.set_result({"exit_code": 0, "stdout": "done"})
    assert (await first).stdout == "done"
    pool.now += 20
    await WorkerPool._recycle_once()
    assert not pool.destroyed
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert worker.last_active_timestamp == pool.now
    pool.now += 10
    await WorkerPool._recycle_once()
    assert not pool.destroyed
    pool.now += 1
    await WorkerPool._recycle_once()
    assert pool.destroyed == ["running"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["execute", "upload_files", "export_files"])
@pytest.mark.parametrize("fail", [False, True])
async def test_operations_receive_full_idle_window_after_completion(pool, monkeypatch, method, fail):
    worker = add_worker("busy")
    started = asyncio.Event()
    finish = asyncio.get_running_loop().create_future()

    async def operation(*args):
        started.set()
        return await finish

    if method == "execute":
        http = MagicMock()
        http.post.return_value.__aenter__.return_value = SimpleNamespace(
            status=200, text=operation, json=AsyncMock(return_value={"result_text": "ok"}),
        )
        monkeypatch.setattr(Worker, "get_http_session", lambda: http)
        task = asyncio.create_task(worker.execute("1", timeout=60))
    else:
        fs = SimpleNamespace(upload_files=operation, export_files=operation)
        monkeypatch.setattr(Worker, "_get_sandbox_fs", lambda self: fs)
        args = ([], 1024) if method == "upload_files" else ([],)
        task = asyncio.create_task(getattr(worker, method)(*args))
    await asyncio.wait_for(started.wait(), timeout=2)
    pool.now += 20
    await WorkerPool._recycle_once()
    assert not pool.destroyed
    if fail:
        finish.set_exception(RuntimeError("operation failed"))
        with pytest.raises(RuntimeError, match="operation failed"):
            await task
    else:
        finish.set_result("ok" if method == "execute" else ["ok"])
        result = await task
        assert (result.data.result_text if method == "execute" else result[0]) == "ok"
    assert worker.last_active_timestamp == pool.now
    await WorkerPool._recycle_once()
    assert not pool.destroyed
    pool.now += 11
    await WorkerPool._recycle_once()
    assert pool.destroyed == ["busy"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["revoke", "release"])
async def test_explicit_removal_does_not_wait_for_idle(pool, cleanup):
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    worker = add_worker("busy", "public", OWNER)
    async with worker._operation():
        if cleanup == "revoke":
            assert await WorkerPool.set_public_network_policy("minimal", OWNER, False) == 1
        else:
            await worker.release()
        assert pool.destroyed == ["busy"]
        assert WorkerPool.get_worker_by_user(worker.user_uuid) is None
    with pytest.raises(HTTPException) as error:
        await worker.upload_files([], 1024)
    assert error.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_result", [None, DockerError(404, "gone")], ids=["deleted", "already-gone"])
async def test_failed_idle_cleanup_retains_disk_and_capacity_until_confirmed(pool, retry_result):
    old = add_worker("idle")
    pool.now += 11
    delete = pool.docker.containers.container(old.container_id).delete
    delete.side_effect = [DockerError(500, "busy"), retry_result]
    release = WorkerPool._creation_semaphore.release
    await WorkerPool._recycle_once()
    assert not WorkerPool.get_workers() and WorkerPool.get_worker_by_user(old.user_uuid) is None
    assert not old._destroyed
    old.vdisk.destroy.assert_not_awaited()
    release.assert_not_called()
    await WorkerPool._recycle_once()
    await asyncio.gather(WorkerPool._destroy_worker(old), WorkerPool._destroy_worker(old))
    await WorkerPool._recycle_once()
    assert delete.await_count == 2 and old._destroyed
    assert not WorkerPool._pending_destruction
    old.vdisk.destroy.assert_awaited_once()
    release.assert_called_once()


@pytest.mark.asyncio
async def test_cancelled_release_is_retried_and_concurrent_cleanup_releases_once(pool):
    worker = add_worker("cancelled")
    delete = pool.docker.containers.container(worker.container_id).delete
    started = asyncio.Event()
    finish = asyncio.Event()

    async def blocked_delete(**kwargs):
        started.set()
        await finish.wait()

    delete.side_effect = blocked_delete
    releasing = asyncio.create_task(worker.release())
    await asyncio.wait_for(started.wait(), timeout=2)
    releasing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await releasing
    assert not WorkerPool.get_workers()
    worker.vdisk.destroy.assert_not_awaited()
    WorkerPool._creation_semaphore.release.assert_not_called()

    started.clear()
    retry = asyncio.create_task(WorkerPool._recycle_once())
    await asyncio.wait_for(started.wait(), timeout=2)
    duplicate = asyncio.create_task(WorkerPool._destroy_worker(worker))
    finish.set()
    await asyncio.gather(retry, duplicate)
    assert delete.await_count == 2 and not WorkerPool._pending_destruction
    worker.vdisk.destroy.assert_awaited_once()
    WorkerPool._creation_semaphore.release.assert_called_once()


@pytest.mark.asyncio
async def test_cancelled_disk_waiter_never_detaches_a_reused_loop_device(pool, monkeypatch):
    worker = add_worker("old")
    device = "/dev/loop7"
    worker.vdisk = VirtualDisk(
        container_name=worker.container_name, vdisks_base_dir="/virtual_disks",
        worker_mounts_dir="/worker_mounts", size_mb=1, loop_device=device,
    )
    owners = {device: worker.container_id}
    detached = []
    applied = asyncio.Event()
    finish = asyncio.Event()

    async def detach(cmd, *, check):
        # The kernel has freed the number, but the subprocess has not returned yet.
        detached.append(owners.pop(cmd[-1]))
        applied.set()
        await finish.wait()
        return b"", b""

    run = AsyncMock(side_effect=detach)
    monkeypatch.setattr("gateway.models.virtual_disk.run_cmd", run)
    monkeypatch.setattr("gateway.models.virtual_disk.async_os.path.exists", AsyncMock(return_value=False))
    releasing = asyncio.create_task(worker.release())
    await asyncio.wait_for(applied.wait(), timeout=2)
    owners[device] = add_worker("replacement").container_id
    releasing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await releasing

    retry_started = asyncio.Event()

    async def retry():
        retry_started.set()
        await WorkerPool._destroy_worker(worker)

    retrying = asyncio.create_task(retry())
    await asyncio.wait_for(retry_started.wait(), timeout=2)
    assert not retrying.done()
    WorkerPool._creation_semaphore.release.assert_not_called()
    finish.set()
    await asyncio.wait_for(retrying, timeout=2)
    await WorkerPool._recycle_once()
    run.assert_awaited_once_with(["losetup", "-d", device], check=False)
    assert detached == ["old"] and owners[device] == "replacement"
    assert worker.loop_device is None and worker._destroyed
    assert pool.destroyed == ["old"] and not WorkerPool._pending_destruction
    WorkerPool._creation_semaphore.release.assert_called_once()


@pytest.mark.asyncio
async def test_hung_delete_times_out_without_stalling_later_idle_sweeps(pool, monkeypatch):
    # A zero test deadline fires at the first suspension, without a wall-clock sleep.
    monkeypatch.setattr(Worker, "DOCKER_DELETE_TIMEOUT", 0.0)
    stuck = add_worker("stuck")
    other = add_worker("other")
    delete = pool.docker.containers.container(stuck.container_id).delete

    async def hang(**kwargs):
        await asyncio.Event().wait()

    delete.side_effect = hang
    await asyncio.wait_for(stuck.release(), timeout=2)
    assert WorkerPool.get_worker_by_user(stuck.user_uuid) is None
    assert WorkerPool._pending_destruction == {"stuck": stuck}
    WorkerPool._creation_semaphore.release.assert_not_called()
    await asyncio.wait_for(WorkerPool._recycle_once(), timeout=2)
    assert not pool.destroyed
    pool.now += 11
    await asyncio.wait_for(WorkerPool._recycle_once(), timeout=2)
    assert delete.await_count == 3 and not stuck._destroyed
    assert WorkerPool._pending_destruction == {"stuck": stuck}
    stuck.vdisk.destroy.assert_not_awaited()
    assert other._destroyed and pool.destroyed == ["other"]
    WorkerPool._creation_semaphore.release.assert_called_once()

    delete.side_effect = DockerError(404, "gone")
    await WorkerPool._recycle_once()
    assert stuck._destroyed and not WorkerPool._pending_destruction
    stuck.vdisk.destroy.assert_awaited_once()
    assert WorkerPool._creation_semaphore.release.call_count == 2


@pytest.mark.asyncio
async def test_replacement_cleanup_retry_preserves_the_new_session(pool, monkeypatch):
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    old = add_worker("previous")
    delete = pool.docker.containers.container(old.container_id).delete
    delete.side_effect = [DockerError(500, "busy"), None]
    fresh = fake_worker("fresh", "public")
    monkeypatch.setattr(WorkerPool, "_create_worker", AsyncMock(return_value=fresh))
    assert await WorkerPool.create_session_for_user(old.user_uuid, network_mode="public", owner=OWNER) is fresh
    old.vdisk.destroy.assert_not_awaited()
    await WorkerPool._recycle_once()
    assert delete.await_count == 2 and old._destroyed
    assert WorkerPool.get_worker_by_user(old.user_uuid) is fresh
    fresh.vdisk.destroy.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_start_rollback_retains_resources_until_container_deleted(pool, monkeypatch):
    for method in ("create", "attach_loop", "format", "destroy"):
        monkeypatch.setattr(VirtualDisk, method, AsyncMock())
    monkeypatch.setattr(WorkerPool, "MAX_CREATION_RETRIES", 0)
    container = SimpleNamespace(id="failed-start", start=AsyncMock(side_effect=DockerError(500, "start failed")))
    pool.docker.containers.create_or_replace = AsyncMock(return_value=container)
    delete = pool.docker.containers.container(container.id).delete
    delete.side_effect = [DockerError(500, "busy"), None]
    with pytest.raises(RuntimeError, match="after all retries"):
        await WorkerPool._create_worker(network_mode="public")
    container.start.assert_awaited_once()
    VirtualDisk.destroy.assert_not_awaited()
    WorkerPool._creation_semaphore.release.assert_not_called()
    await WorkerPool._recycle_once()
    assert delete.await_count == 2
    VirtualDisk.destroy.assert_awaited_once()
    WorkerPool._creation_semaphore.release.assert_called_once()


@pytest.mark.asyncio
async def test_late_implicit_creation_cannot_overwrite_public_replacement(pool, monkeypatch):
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    old = add_worker("previous")
    fresh = fake_worker("fresh", "public")
    late = fake_worker("late", "isolated")
    deleting = asyncio.Event()
    creating = asyncio.Event()
    finish = asyncio.Event()

    async def delete(**kwargs):
        deleting.set()
        await creating.wait()

    async def create(**kwargs):
        if kwargs:
            return fresh
        creating.set()
        await finish.wait()
        return late

    pool.docker.containers.container(old.container_id).delete.side_effect = delete
    monkeypatch.setattr(WorkerPool, "_create_worker", create)
    user = old.user_uuid
    replacement = asyncio.create_task(WorkerPool.create_session_for_user(user, network_mode="public", owner=OWNER))
    await asyncio.wait_for(deleting.wait(), timeout=2)
    implicit = asyncio.create_task(WorkerPool.get_worker_for_user(user))
    assert await asyncio.wait_for(replacement, timeout=2) is fresh
    finish.set()
    with pytest.raises(WorkerProvisionError, match="changed"):
        await implicit
    assert pool.destroyed == ["late"]
    assert WorkerPool.get_worker_by_user(user) is fresh
    assert await WorkerPool.set_public_network_policy("minimal", OWNER, False) == 1
    assert pool.destroyed == ["late", "fresh"]
    assert not WorkerPool.get_workers() and not WorkerPool.get_user_to_worker_map()


@pytest.mark.asyncio
async def test_idle_rebind_after_cleanup_cannot_displace_a_concurrent_session(pool, monkeypatch):
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    old = add_worker("previous", "public", OWNER)
    idle = fake_worker("idle", "isolated")
    WorkerPool._workers[idle.container_id] = idle
    WorkerPool._idle_worker_ids.add(idle.container_id)
    winner = fake_worker("winner", "public")
    monkeypatch.setattr(WorkerPool, "_create_worker", AsyncMock(return_value=winner))

    async def competing_session(**kwargs):
        await WorkerPool.create_session_for_user(old.user_uuid, network_mode="public", owner=OWNER)

    pool.docker.containers.container(old.container_id).delete.side_effect = competing_session
    with pytest.raises(WorkerProvisionError, match="changed"):
        await WorkerPool.create_session_for_user(old.user_uuid, network_mode="isolated")
    assert WorkerPool.get_worker_by_user(old.user_uuid) is winner
    assert WorkerPool._idle_worker_ids == {"idle"} and idle.user_uuid is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["revoke", "release"])
async def test_cleanup_of_stale_public_worker_preserves_new_binding(pool, cleanup):
    old = add_worker("old", "public", OWNER)
    new = fake_worker("new", "isolated")
    new.bind_to_user(old.user_uuid)
    WorkerPool._workers[new.container_id] = new
    WorkerPool._user_to_worker_map[old.user_uuid] = new.container_id
    if cleanup == "revoke":
        assert await WorkerPool.set_public_network_policy("minimal", OWNER, False) == 1
    else:
        await WorkerPool.release_worker(old)
    assert pool.destroyed == ["old"]
    assert WorkerPool.get_worker_by_user(old.user_uuid) is new


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["public", "isolated", "allowlist"])
async def test_concurrent_replacements_do_not_orphan_the_winning_session(pool, monkeypatch, mode):
    await WorkerPool.set_public_network_policy("minimal", OWNER, True)
    old = add_worker("previous", "none")
    winner = fake_worker("winner", "public")
    loser = fake_worker("loser", mode)

    async def competing_create(**kwargs):
        with patch.object(WorkerPool, "_create_worker", AsyncMock(return_value=winner)):
            await WorkerPool.create_session_for_user(old.user_uuid, network_mode="public", owner=OWNER)
        return loser

    monkeypatch.setattr(WorkerPool, "_create_worker", competing_create)
    with pytest.raises(WorkerProvisionError, match="changed"):
        await WorkerPool.create_session_for_user(old.user_uuid, network_mode=mode, owner=OWNER)
    assert pool.destroyed == ["previous", "loser"]
    assert WorkerPool.get_worker_by_user(old.user_uuid) is winner
    assert set(WorkerPool._workers) == {"winner"}
