"""
Worker and WorkerPool rich domain models.

Worker composes VirtualDisk and SandboxFileSystem following the composition
pattern. VirtualDisk.destroy() is the single source of truth for cleanup.
"""
import asyncio
import hashlib
import ipaddress
import os as sync_os
import socket
import time
import uuid as uuid_mod
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import Any, ClassVar
from uuid import UUID

import aiohttp
from aiodocker.docker import Docker
from aiodocker.exceptions import DockerError
from aiofiles import os as async_os
from loguru import logger as l
from pydantic import Field, PrivateAttr, ValidationError
from fastapi import HTTPException

from gateway import meta_config
from gateway.utils.aiohttp_client_session_mixin import AioHttpClientSessionClassVarMixin
from gateway.utils.http_exceptions import (
    raise_bad_request,
    raise_gateway_timeout,
    raise_service_unavailable,
)

from .base import ModelBase
from .exceptions import PublicNetworkDeniedError, WorkerPoolShuttingDownError, WorkerProvisionError
from .field_types import Str128, Str256
from .shell import ShellExecRequest, ShellExecResponse
from .files import (
    FileExportItem,
    FileExportResultItem,
    FileUploadItem,
    FileUploadResultItem,
)
from .sandbox_filesystem import SandboxFileSystem
from .virtual_disk import VirtualDisk
from gateway.utils.subprocess import run_cmd


class WorkerStatus(StrEnum):
    IDLE = "idle"
    BUSY = "busy"
    CREATING = "creating"
    ERROR = "error"


class WorkerExecuteResultData(ModelBase):
    """Data from worker execution response."""
    result_text: str | None = None
    result_base64: str | None = None


class WorkerExecuteResult(ModelBase):
    """Result from worker execution."""
    status_code: int
    data: WorkerExecuteResultData | None = None
    text: str


class Worker(ModelBase, AioHttpClientSessionClassVarMixin):
    """
    Rich domain model for a Worker container.

    Worker knows how to manage its own lifecycle including health checks,
    binding to users, and self-destruction. Composes VirtualDisk for disk
    lifecycle and delegates file operations to SandboxFileSystem.

    Inherits AioHttpClientSessionClassVarMixin for shared HTTP session.
    """
    # Constants
    HEALTH_CHECK_TIMEOUT: aiohttp.ClientTimeout = aiohttp.ClientTimeout(total=2.0)
    HEALTH_CHECK_INTERVAL: float = 0.5
    DOCKER_DELETE_TIMEOUT: ClassVar[float] = 30.0

    container_id: Str128
    container_name: Str128
    internal_url: Str256
    status: WorkerStatus = WorkerStatus.CREATING
    vdisk: VirtualDisk
    """Virtual disk resource (composition pattern)."""
    user_uuid: UUID | None = None
    profile: str = "minimal"
    network_mode: str = "isolated"
    owner: str | None = None
    allowed_hosts: list[str] = Field(default_factory=list)
    runtime_callback_url: str | None = None
    target_callback_url: str | None = None
    custom_env: dict[str, str] = Field(default_factory=dict)
    cpu_limit: float | None = None
    memory_limit_mb: int | None = None
    last_active_timestamp: float = Field(default_factory=time.time)
    _destroyed: bool = PrivateAttr(default=False)
    _destroy_lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _disk_cleanup: asyncio.Task[None] | None = PrivateAttr(default=None)
    _active_operations: int = PrivateAttr(default=0)

    model_config = {'arbitrary_types_allowed': True}

    @property
    def loop_device(self) -> str | None:
        """Loop device path (delegates to vdisk)."""
        return self.vdisk.loop_device

    @property
    def mount_point(self) -> str | None:
        """Gateway-side mount point (delegates to vdisk)."""
        return self.vdisk.host_mount_point

    async def health_check(self, timeout: int = 60) -> bool:
        """Performs health check on this worker."""
        start_time = time.time()
        while time.time() - start_time < timeout:
            try:
                async with self.http_session.get(
                    f"{self.internal_url}/api/v1/kernel/health",
                    timeout=self.HEALTH_CHECK_TIMEOUT,
                ) as response:
                    if response.status == 200:
                        l.debug(f"Worker {self.container_name} passed health check.")
                        return True
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(self.HEALTH_CHECK_INTERVAL)
        l.error(f"Worker {self.container_name} failed health check after {timeout}s.")
        return False

    async def destroy(self, docker: Docker) -> bool:
        """Return True only to the caller that completed destruction."""
        async with self._destroy_lock:
            if self._destroyed:
                return False
            if self._disk_cleanup is None:
                l.warning(f"Destroying worker: {self.container_name}")
                try:
                    container = docker.containers.container(self.container_id)
                    async with asyncio.timeout(self.DOCKER_DELETE_TIMEOUT):
                        await container.delete(force=True)
                except DockerError as e:
                    if e.status != 404:
                        raise

                # Only start disk cleanup after Docker confirms the container is gone.
                # A cancelled waiter must not replay losetup -d on a reused device.
                self._disk_cleanup = asyncio.create_task(self.vdisk.destroy(), name=f"cleanup_{self.container_name}")
            await asyncio.shield(self._disk_cleanup)
            self._destroyed = True
            return True

    def bind_to_user(
        self,
        user_uuid: UUID,
        profile: str = "minimal",
        network_mode: str = "isolated",
        allowed_hosts: list[str] | None = None,
        runtime_callback_url: str | None = None,
        target_callback_url: str | None = None,
        custom_env: dict[str, str] | None = None,
    ) -> None:
        """Binds this worker to a user with profile and policy context."""
        self.status = WorkerStatus.BUSY
        self.user_uuid = user_uuid
        self.profile = profile
        self.network_mode = network_mode
        self.allowed_hosts = allowed_hosts or []
        self.runtime_callback_url = runtime_callback_url
        self.target_callback_url = target_callback_url or runtime_callback_url
        self.custom_env = custom_env or {}
        self.last_active_timestamp = time.time()

    def touch(self) -> None:
        """Updates last active timestamp."""
        self.last_active_timestamp = time.time()

    async def release(self) -> None:
        """Releases this worker by destroying it and replenishing the pool."""
        await WorkerPool.release_worker(self)

    def is_timed_out(self, timeout: int) -> bool:
        """Checks if this worker has been idle too long."""
        return time.time() - self.last_active_timestamp > timeout

    @asynccontextmanager
    async def _operation(self) -> AsyncIterator[None]:
        """Reserve this worker against idle recycling, not explicit release or revocation."""
        async with WorkerPool._state_lock:
            if WorkerPool.get_worker_by_id(self.container_id) is not self:
                raise_service_unavailable("Worker has already been released")
            self._active_operations += 1
            self.touch()
        try:
            yield
        finally:
            # No await: cancellation cannot interrupt the last operation's idle reset.
            self._active_operations -= 1
            if not self._active_operations:
                self.touch()

    def _get_sandbox_fs(self) -> SandboxFileSystem:
        """Create a SandboxFileSystem instance for file operations."""
        if not self.mount_point:
            raise RuntimeError(f"Worker {self.container_name} has no mount point")
        return SandboxFileSystem(
            mount_point=self.mount_point,
            file_op_semaphore=WorkerPool.get_file_op_semaphore(),
        )

    async def execute(self, code: str, timeout: float) -> WorkerExecuteResult:
        """Executes code in this worker and returns the result."""
        l.debug(f"Executing code on worker {self.container_name}")
        async with self._operation(), self.http_session.post(
            f"{self.internal_url}/api/v1/kernel/execute",
            json={"code": code},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            text = await response.text()
            l.debug(f"Worker response: status={response.status}, body={text}")

            data = None
            if response.status == 200:
                try:
                    json_data = await response.json()
                    # Let Pydantic handle field validation
                    data = WorkerExecuteResultData(**json_data)
                except (aiohttp.ContentTypeError, ValueError, ValidationError) as e:
                    l.error(f"Worker {self.container_name} returned invalid response: {e}")

            return WorkerExecuteResult(
                status_code=response.status,
                data=data,
                text=text,
            )

    async def upload_files(self, files: list[FileUploadItem], max_size_bytes: int) -> list[FileUploadResultItem]:
        """
        Uploads files to worker sandbox via Gateway dual-mount (zero-copy).

        Delegates to SandboxFileSystem for actual file operations.
        """
        l.debug(f"Uploading {len(files)} file(s) to worker {self.container_name}")
        async with self._operation():
            return await self._get_sandbox_fs().upload_files(files, max_size_bytes)

    async def export_files(self, files: list[FileExportItem]) -> list[FileExportResultItem]:
        """
        Exports files from worker sandbox to OSS via Gateway dual-mount (zero-copy).

        Delegates to SandboxFileSystem for actual file operations.
        """
        l.debug(f"Exporting {len(files)} file(s) from worker {self.container_name}")
        async with self._operation():
            return await self._get_sandbox_fs().export_files(files)

    async def shell_exec(self, request: ShellExecRequest) -> ShellExecResponse:
        """
        Proxies shell execution request to worker container via HTTP.

        Uses an envelope timeout so the worker container has sufficient time
        to reap its process group before Gateway drops the HTTP connection.
        """
        cmd_hash = hashlib.sha256(request.command.encode("utf-8", errors="replace")).hexdigest()[:12]
        l.debug(
            f"Executing shell command on worker {self.container_name}: "
            f"cmd_len={len(request.command)}, cmd_hash={cmd_hash}"
        )
        envelope_timeout = aiohttp.ClientTimeout(total=request.timeout + 5.0)
        try:
            async with self._operation(), self.http_session.post(
                f"{self.internal_url}/api/v1/shell/exec",
                json=request.model_dump(),
                timeout=envelope_timeout,
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    return ShellExecResponse(**data)
                elif response.status in (400, 422):
                    error_detail = await response.text()
                    try:
                        error_json = await response.json()
                        error_detail = error_json.get("detail", error_detail)
                    except Exception:
                        pass
                    if response.status == 400:
                        raise_bad_request(error_detail)
                    else:
                        raise HTTPException(status_code=422, detail=error_detail)
                else:
                    text = await response.text()
                    l.error(f"Worker {self.container_name} shell exec failed: status={response.status}, body={text}")
                    self.status = WorkerStatus.ERROR
                    WorkerPool._create_background_task(
                        WorkerPool.release_worker(self),
                        f"release_failed_worker_{self.container_name}",
                    )
                    raise_service_unavailable(f"Worker returned HTTP {response.status}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            l.error(f"Failed to communicate with worker {self.container_name}: {e}")
            self.status = WorkerStatus.ERROR
            WorkerPool._create_background_task(
                WorkerPool.release_worker(self),
                f"release_unresponsive_worker_{self.container_name}",
            )
            raise_gateway_timeout(f"Worker communication failed: {e}")


class WorkerPool:
    """
    Rich domain model for managing Worker collection.

    Implements the "Virtual-Disk-per-Worker" architecture where each worker
    gets a fixed-size disk image file.

    This class uses classmethod pattern and should never be instantiated.
    """
    # Configuration (defaults from meta_config, refreshed during init)
    WORKER_IMAGE_NAME: ClassVar[str] = getattr(meta_config, "WORKER_IMAGE_NAME", "code-interpreter-worker")
    WORKER_GO_BUILDER_IMAGE_NAME: ClassVar[str] = getattr(meta_config, "WORKER_GO_BUILDER_IMAGE_NAME", "code-interpreter-worker-go-builder")
    WORKER_RUNTIME_IMAGE_NAME: ClassVar[str] = getattr(meta_config, "WORKER_RUNTIME_IMAGE_NAME", "code-interpreter-worker-runtime")
    INTERNAL_NETWORK_NAME: ClassVar[str] = getattr(meta_config, "INTERNAL_NETWORK_NAME", "code-interpreter-workers-isolated-net")
    MIN_IDLE_WORKERS: ClassVar[int] = getattr(meta_config, "MIN_IDLE_WORKERS", 1)
    MAX_TOTAL_WORKERS: ClassVar[int] = getattr(meta_config, "MAX_TOTAL_WORKERS", 10)
    WORKER_IDLE_TIMEOUT: ClassVar[int] = getattr(meta_config, "WORKER_IDLE_TIMEOUT", 300)
    RECYCLING_INTERVAL: ClassVar[int] = getattr(meta_config, "RECYCLING_INTERVAL", 60)
    GATEWAY_INTERNAL_IP: ClassVar[str] = getattr(meta_config, "GATEWAY_INTERNAL_IP", "172.28.0.2")
    WORKER_MAX_DISK_SIZE_MB: ClassVar[int] = getattr(meta_config, "WORKER_MAX_DISK_SIZE_MB", 1024)
    WORKER_CPU: ClassVar[float] = getattr(meta_config, "WORKER_CPU", 1.0)
    WORKER_RAM_MB: ClassVar[int] = getattr(meta_config, "WORKER_RAM_MB", 1024)
    WORKER_PIDS_LIMIT: ClassVar[int] = getattr(meta_config, "WORKER_PIDS_LIMIT", 100)
    # Internet access configuration
    WORKER_INTERNET_ACCESS: ClassVar[bool] = getattr(meta_config, "WORKER_INTERNET_ACCESS", False)
    INTERNET_NETWORK_NAME: ClassVar[str] = getattr(meta_config, "INTERNET_NETWORK_NAME", "code-interpreter-workers-net")
    GATEWAY_INTERNET_NET_IP: ClassVar[str] = getattr(meta_config, "GATEWAY_INTERNET_NET_IP", "172.29.0.2")

    # Constants
    MAX_CREATION_RETRIES: ClassVar[int] = 3
    CREATION_RETRY_DELAY: ClassVar[float] = 1.0
    VDISKS_BASE_DIR: ClassVar[str] = "/virtual_disks"
    WORKER_MOUNTS_DIR: ClassVar[str] = "/worker_mounts"
    """Gateway-side directory for mounting Worker sandbox filesystems"""

    # State
    _docker: ClassVar[Docker | None] = None
    _workers: ClassVar[dict[str, Worker]] = {}
    _pending_destruction: ClassVar[dict[str, Worker]] = {}
    """Detached workers that still own their disk and capacity until Docker confirms deletion."""
    _user_to_worker_map: ClassVar[dict[UUID, str]] = {}
    _idle_worker_ids: ClassVar[set[str]] = set()
    _public_policy: ClassVar[dict[str, bool]] = {}
    """(owner, profile) -> public networking explicitly allowed. Owned sessions may only be created
    with network_mode=public while this is True; absent means denied. Guarded by _state_lock and
    persisted to NETWORK_POLICY_FILE so a gateway restart cannot widen access."""
    NETWORK_POLICY_FILE: ClassVar[str] = "/virtual_disks/network_policy.json"
    _state_lock: ClassVar[asyncio.Lock | None] = None
    _creation_semaphore: ClassVar[asyncio.Semaphore | None] = None
    _file_op_semaphore: ClassVar[asyncio.Semaphore | None] = None
    """Shared semaphore for file upload/export operations across all workers"""
    _is_initializing: ClassVar[bool] = True
    _is_replenishing: ClassVar[bool] = False
    _shutdown_event: ClassVar[asyncio.Event | None] = None
    _volume_host_path: ClassVar[str] = ""

    def __new__(cls, *args, **kwargs) -> "WorkerPool":
        raise RuntimeError(f"{cls.__name__} is a pure classmethod singleton, cannot be instantiated")

    @staticmethod
    def _task_done_callback(task: asyncio.Task[Any]) -> None:
        """Callback to log exceptions from background tasks."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            l.error(f"Background task '{task.get_name()}' failed: {type(exc).__name__}")

    @classmethod
    def _create_background_task(
        cls,
        coro: Coroutine[Any, Any, Any],
        name: str,
    ) -> asyncio.Task[Any]:
        """Creates a background task with exception logging."""
        task = asyncio.create_task(coro, name=name)
        task.add_done_callback(cls._task_done_callback)
        return task

    @classmethod
    def get_file_op_semaphore(cls) -> asyncio.Semaphore:
        """Returns the shared file operation semaphore."""
        assert cls._file_op_semaphore is not None, "WorkerPool not initialized"
        return cls._file_op_semaphore

    @classmethod
    async def init(cls) -> None:
        """Initializes the WorkerPool from meta_config."""
        cls.WORKER_IMAGE_NAME = meta_config.WORKER_IMAGE_NAME
        cls.WORKER_GO_BUILDER_IMAGE_NAME = meta_config.WORKER_GO_BUILDER_IMAGE_NAME
        cls.WORKER_RUNTIME_IMAGE_NAME = meta_config.WORKER_RUNTIME_IMAGE_NAME
        cls.INTERNAL_NETWORK_NAME = meta_config.INTERNAL_NETWORK_NAME
        cls.MIN_IDLE_WORKERS = meta_config.MIN_IDLE_WORKERS
        cls.MAX_TOTAL_WORKERS = meta_config.MAX_TOTAL_WORKERS
        cls.WORKER_IDLE_TIMEOUT = meta_config.WORKER_IDLE_TIMEOUT
        cls.RECYCLING_INTERVAL = meta_config.RECYCLING_INTERVAL
        cls.GATEWAY_INTERNAL_IP = meta_config.GATEWAY_INTERNAL_IP
        cls.WORKER_MAX_DISK_SIZE_MB = meta_config.WORKER_MAX_DISK_SIZE_MB
        cls.WORKER_CPU = meta_config.WORKER_CPU
        cls.WORKER_RAM_MB = meta_config.WORKER_RAM_MB
        cls.WORKER_PIDS_LIMIT = meta_config.WORKER_PIDS_LIMIT
        # Internet access configuration
        cls.WORKER_INTERNET_ACCESS = meta_config.WORKER_INTERNET_ACCESS
        cls.INTERNET_NETWORK_NAME = meta_config.INTERNET_NETWORK_NAME
        cls.GATEWAY_INTERNET_NET_IP = meta_config.GATEWAY_INTERNET_NET_IP

        if cls.WORKER_INTERNET_ACCESS:
            l.warning("Worker internet access is ENABLED. Workers can access public internet (private IPs blocked).")

        cls._docker = Docker()
        cls._workers = {}
        cls._pending_destruction = {}
        cls._user_to_worker_map = {}
        cls._idle_worker_ids = set()
        cls._public_policy = cls._load_network_policy()
        cls._state_lock = asyncio.Lock()
        cls._creation_semaphore = asyncio.Semaphore(cls.MAX_TOTAL_WORKERS)
        cls._file_op_semaphore = asyncio.Semaphore(cls.MAX_TOTAL_WORKERS * 3)
        cls._shutdown_event = asyncio.Event()
        cls._shutdown_event.clear()

        l.info("Initializing worker pool...")
        await async_os.makedirs(cls.VDISKS_BASE_DIR, exist_ok=True)
        await async_os.makedirs(cls.WORKER_MOUNTS_DIR, exist_ok=True)

        try:
            gateway_container = await cls._docker.containers.get(sync_os.environ['HOSTNAME'])
            gateway_mounts = (await gateway_container.show())['Mounts']

            vdisk_mount = next((m for m in gateway_mounts if m['Destination'] == cls.VDISKS_BASE_DIR), None)
            if not vdisk_mount or vdisk_mount.get('Type') != 'volume':
                raise RuntimeError(f"Could not find the named volume mount for {cls.VDISKS_BASE_DIR}")

            volume_name = vdisk_mount['Name']
            volume_info = await (await cls._docker.volumes.get(volume_name)).show()
            cls._volume_host_path = volume_info['Mountpoint']
            l.success(f"Discovered true host path for volume '{volume_name}': {cls._volume_host_path}")
        except (DockerError, KeyError, StopIteration, RuntimeError) as e:
            l.error(f"FATAL: Could not determine the true host path of the virtual_disks volume. Error: {e}")
            raise RuntimeError("Failed to initialize WorkerPool due to volume discovery failure.") from e

        await cls._cleanup_stale_workers()
        await cls._replenish_idle_pool()
        cls._is_initializing = False
        l.info(f"Worker pool initialized. Idle workers: {len(cls._idle_worker_ids)}")

    @classmethod
    async def close(cls) -> None:
        """Shuts down the WorkerPool gracefully."""
        l.info("Shutting down WorkerPool...")
        if cls._shutdown_event:
            cls._shutdown_event.set()

        async with cls._state_lock:
            all_workers = [*cls._workers.values(), *cls._pending_destruction.values()]

        destroy_tasks = [cls._destroy_worker(worker) for worker in all_workers]
        await asyncio.gather(*destroy_tasks, return_exceptions=True)

        if cls._docker:
            await cls._docker.close()
        l.info("WorkerPool shutdown complete.")

    @classmethod
    async def _cleanup_stale_workers(cls) -> None:
        """Removes stale containers, disk files, and mount points from previous runs."""
        l.info("Cleaning up stale resources...")
        try:
            # 1. Clean up stale containers (include stopped/exited/dead containers after reboot)
            old_containers = await cls._docker.containers.list(
                all=True,
                filters={"label": ["managed-by=code-interpreter-gateway"]},
            )
            if old_containers:
                l.warning(f"Found {len(old_containers)} stale worker containers. Cleaning up...")
                cleanup_tasks = [c.delete(force=True) for c in old_containers]
                await asyncio.gather(*cleanup_tasks, return_exceptions=True)

            # 2. Clean up stale virtual disk resources (mount points, loop devices, disk files)
            # Delegates to VirtualDisk.cleanup_stale() which fixes the loop device leak issue
            await VirtualDisk.cleanup_stale(cls.VDISKS_BASE_DIR, cls.WORKER_MOUNTS_DIR)
        except DockerError as e:
            l.error(f"Error during stale resource cleanup: {e}")

    # Timeout for acquiring worker creation semaphore
    SEMAPHORE_ACQUIRE_TIMEOUT: ClassVar[float] = 60.0

    @classmethod
    async def _resolve_allowlist_hosts(cls, allowed_hosts: list[str]) -> tuple[list[str], list[str]]:
        """
        Resolves hostnames in allowed_hosts to IP addresses.
        Returns:
            extra_hosts: list of "hostname:ip" strings for Docker HostConfig.ExtraHosts (/etc/hosts).
            env_allowed_hosts: list of host/port and ip/port entries for worker ALLOWED_HOSTS env.
        """
        extra_hosts: list[str] = []
        env_allowed_hosts: list[str] = []
        loop = asyncio.get_running_loop()

        for item in allowed_hosts:
            item_clean = item.strip()
            if not item_clean:
                continue

            if ":" in item_clean:
                host_part, port_part = item_clean.rsplit(":", 1)
            else:
                host_part = item_clean
                port_part = None

            # Check if host_part is already an IP address
            is_ip = False
            try:
                ipaddress.ip_address(host_part)
                is_ip = True
            except ValueError:
                is_ip = False

            env_allowed_hosts.append(item_clean)

            if is_ip:
                continue

            # Resolve hostname via getaddrinfo (AF_INET for standard IPv4 docker network)
            try:
                addr_infos = await loop.getaddrinfo(host_part, None, family=socket.AF_INET)
                resolved_ips: set[str] = set()
                for info in addr_infos:
                    sockaddr = info[4]
                    if sockaddr and sockaddr[0]:
                        resolved_ips.add(sockaddr[0])

                for ip in sorted(resolved_ips):
                    extra_hosts.append(f"{host_part}:{ip}")
                    if port_part:
                        env_allowed_hosts.append(f"{ip}:{port_part}")
                    else:
                        env_allowed_hosts.append(ip)
            except Exception as e:
                l.warning(f"Could not resolve allowed hostname '{host_part}' for allowlist: {e}")

        # Deduplicate while preserving order
        unique_extra = list(dict.fromkeys(extra_hosts))
        unique_env = list(dict.fromkeys(env_allowed_hosts))
        return unique_extra, unique_env

    @classmethod
    async def _create_worker(
        cls,
        retry_count: int = 0,
        user_uuid: UUID | None = None,
        profile: str = "minimal",
        network_mode: str = "isolated",
        allowed_hosts: list[str] | None = None,
        runtime_callback_url: str | None = None,
        target_callback_url: str | None = None,
        cpu_limit: float | None = None,
        memory_limit_mb: int | None = None,
        custom_env: dict[str, str] | None = None,
    ) -> Worker:
        """
        Creates a new worker container with virtual disk.

        Uses VirtualDisk for disk lifecycle management.
        On failure, cleanup is handled by vdisk.destroy() (single source of truth).
        """
        if cls._shutdown_event and cls._shutdown_event.is_set():
            raise RuntimeError("WorkerPool is shutting down")

        try:
            await asyncio.wait_for(
                cls._creation_semaphore.acquire(),
                timeout=cls.SEMAPHORE_ACQUIRE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            l.error(f"Timed out waiting to acquire worker creation semaphore after {cls.SEMAPHORE_ACQUIRE_TIMEOUT}s")
            raise RuntimeError("Worker pool is at capacity, try again later")

        container_name = f"code-worker-{uuid_mod.uuid4().hex[:12]}"

        # Create VirtualDisk instance (rich domain model)
        vdisk = VirtualDisk(
            container_name=container_name,
            vdisks_base_dir=cls.VDISKS_BASE_DIR,
            worker_mounts_dir=cls.WORKER_MOUNTS_DIR,
            size_mb=cls.WORKER_MAX_DISK_SIZE_MB,
        )

        container = None

        try:
            # Virtual disk lifecycle: create → attach → format → mount
            await vdisk.create()
            loop_device = await vdisk.attach_loop()
            await vdisk.format()

            l.info(f"Creating worker container: {container_name} (profile={profile}, net={network_mode})")
            device_mapping = [{"PathOnHost": loop_device, "PathInContainer": "/dev/vdisk", "CgroupPermissions": "rwm"}]

            # Select image based on profile
            if profile == "go-builder":
                image_name = cls.WORKER_GO_BUILDER_IMAGE_NAME or cls.WORKER_IMAGE_NAME
            elif profile == "action-runtime":
                image_name = cls.WORKER_RUNTIME_IMAGE_NAME or cls.WORKER_IMAGE_NAME
            else:
                image_name = cls.WORKER_IMAGE_NAME

            # Select network based on internet access configuration or network_mode.
            # allowlist mode requires an internet-capable bridge so the container kernel has an L3 default route,
            # while worker entrypoint.sh iptables rules (default OUTPUT DROP + whitelist) enforce the egress policy.
            # INTERNAL_NETWORK_NAME (internal: true) is strictly reserved for isolated and none modes.
            if network_mode in ("public", "allowlist") or cls.WORKER_INTERNET_ACCESS:
                network_name = cls.INTERNET_NETWORK_NAME
                gateway_ip = cls.GATEWAY_INTERNET_NET_IP
            else:
                network_name = cls.INTERNAL_NETWORK_NAME
                gateway_ip = cls.GATEWAY_INTERNAL_IP

            effective_target_callback = target_callback_url or runtime_callback_url
            effective_runtime_callback = runtime_callback_url
            effective_custom_env = dict(custom_env or {})

            if effective_target_callback and user_uuid:
                proxy_url = f"http://{gateway_ip}:3874/api/v1/sessions/{user_uuid}/callback"
                effective_runtime_callback = proxy_url
                effective_custom_env["ACTIONSCAT_RUNTIME_ENDPOINT"] = proxy_url

            extra_hosts: list[str] = []
            env_allowed_hosts = list(allowed_hosts or [])
            if network_mode == "allowlist" and allowed_hosts:
                extra_hosts, env_allowed_hosts = await cls._resolve_allowlist_hosts(allowed_hosts)

            env_list = [
                f"GATEWAY_INTERNAL_IP={gateway_ip}",
                f"WORKER_INTERNET_ACCESS={'true' if (network_mode in ('public', 'allowlist') or cls.WORKER_INTERNET_ACCESS) else 'false'}",
                f"NETWORK_MODE={network_mode}",
            ]
            if effective_runtime_callback:
                env_list.append(f"RUNTIME_CALLBACK_URL={effective_runtime_callback}")
            if env_allowed_hosts:
                env_list.append(f"ALLOWED_HOSTS={','.join(env_allowed_hosts)}")
            if effective_custom_env:
                for k, v in effective_custom_env.items():
                    env_list.append(f"{k}={v}")

            ram_bytes = int((memory_limit_mb if (memory_limit_mb and memory_limit_mb > 0) else cls.WORKER_RAM_MB) * 1024 * 1024)
            nano_cpus = int((cpu_limit if (cpu_limit and cpu_limit > 0) else cls.WORKER_CPU) * 1_000_000_000)

            host_config = {
                'ReadonlyRootfs': True,
                'NetworkMode': network_name,
                'Memory': ram_bytes,
                'NanoCpus': nano_cpus,
                'PidsLimit': cls.WORKER_PIDS_LIMIT,
                # SECURITY DESIGN: Elevated capabilities required for sandbox functionality:
                # - SYS_ADMIN: Required for mounting virtual disk inside container
                # - NET_ADMIN/NET_RAW: Required for network namespace isolation
                # - apparmor:unconfined: Required because custom AppArmor profile not yet implemented
                # Mitigations: ReadonlyRootfs, isolated network, resource limits, virtual disk quota
                'CapAdd': ['SYS_ADMIN', 'NET_ADMIN', 'NET_RAW'],
                'SecurityOpt': ["apparmor:unconfined"],
                'Devices': device_mapping,
                'Tmpfs': {'/tmp': 'size=100m,exec', '/run': 'size=50m'},
            }
            if extra_hosts:
                host_config['ExtraHosts'] = extra_hosts

            container_config = {
                'Image': image_name,
                'Env': env_list,
                'HostConfig': host_config,
                'Labels': {'managed-by': "code-interpreter-gateway"},
            }
            container = await cls._docker.containers.create_or_replace(config=container_config, name=container_name)
            await container.start()

            worker = Worker(
                container_id=container.id,
                container_name=container_name,
                internal_url=f"http://{container_name}:8000",
                status=WorkerStatus.IDLE,
                vdisk=vdisk,
                user_uuid=user_uuid,
                profile=profile,
                network_mode=network_mode,
                allowed_hosts=allowed_hosts or [],
                runtime_callback_url=effective_runtime_callback,
                target_callback_url=effective_target_callback,
                custom_env=effective_custom_env,
                cpu_limit=cpu_limit if (cpu_limit and cpu_limit > 0) else cls.WORKER_CPU,
                memory_limit_mb=memory_limit_mb if (memory_limit_mb and memory_limit_mb > 0) else cls.WORKER_RAM_MB,
            )

            if not await worker.health_check():
                raise RuntimeError("Worker failed health check after creation.")

            # Mount to Gateway for direct sandbox access
            await vdisk.mount_to_host()

            l.success(f"Worker {container_name} created, healthy and mounted.")
            return worker

        except (asyncio.CancelledError, Exception) as e:
            if container is not None:
                # Even a failed start can leave a container holding the disk.
                await cls._destroy_worker(Worker(
                    container_id=container.id, container_name=container_name,
                    internal_url=f"http://{container_name}:8000", vdisk=vdisk,
                ))
            else:
                await vdisk.destroy()
                cls._creation_semaphore.release()
            if isinstance(e, asyncio.CancelledError):
                raise
            l.error(f"Failed to create worker {container_name} on attempt {retry_count + 1}: {e}")
            if retry_count < cls.MAX_CREATION_RETRIES:
                l.warning(f"Retrying worker creation ({retry_count + 1}/{cls.MAX_CREATION_RETRIES})...")
                await asyncio.sleep(cls.CREATION_RETRY_DELAY)
                return await cls._create_worker(
                    retry_count=retry_count + 1,
                    user_uuid=user_uuid,
                    profile=profile,
                    network_mode=network_mode,
                    allowed_hosts=allowed_hosts,
                    runtime_callback_url=runtime_callback_url,
                    target_callback_url=target_callback_url,
                    cpu_limit=cpu_limit,
                    memory_limit_mb=memory_limit_mb,
                    custom_env=custom_env,
                )
            else:
                raise RuntimeError("Failed to create worker after all retries") from e

    @classmethod
    def _detach_worker_locked(cls, worker: Worker, user_uuid: UUID | None = None) -> None:
        """Stop admission and retain cleanup ownership even if the request is cancelled."""
        container_id = worker.container_id
        user_uuid = user_uuid or worker.user_uuid
        if user_uuid and cls._user_to_worker_map.get(user_uuid) == container_id:
            cls._user_to_worker_map.pop(user_uuid)
        cls._workers.pop(container_id, None)
        cls._idle_worker_ids.discard(container_id)
        cls._pending_destruction[container_id] = worker

    @classmethod
    async def _destroy_worker(cls, worker: Worker) -> None:
        """Retry detached and never-published workers until deletion is confirmed."""
        cls._pending_destruction[worker.container_id] = worker
        try:
            if await worker.destroy(cls._docker):
                cls._creation_semaphore.release()
        except Exception as e:
            l.error(f"Cleanup of {worker.container_name} failed; will retry on the next sweep: {e!r}")
            return
        cls._pending_destruction.pop(worker.container_id, None)

    @classmethod
    def _check_binding_available_locked(cls, user_uuid: UUID) -> None:
        """Every path that yielded during provisioning must recheck before binding."""
        if user_uuid in cls._user_to_worker_map:
            raise WorkerProvisionError("Session changed during provisioning; retry later")

    @classmethod
    async def get_worker_for_user(cls, user_uuid: UUID) -> Worker | None:
        """Gets or assigns a worker for a user."""
        if cls._shutdown_event and cls._shutdown_event.is_set():
            raise WorkerPoolShuttingDownError()

        cls._create_background_task(cls._replenish_idle_pool(), "replenish_idle_pool")

        async with cls._state_lock:
            if user_uuid in cls._user_to_worker_map:
                worker_id = cls._user_to_worker_map[user_uuid]
                worker = cls._workers[worker_id]
                worker.touch()
                l.info(f"Reusing existing worker {worker.container_name} for user {user_uuid}")
                return worker

            if cls._idle_worker_ids:
                worker_id = cls._idle_worker_ids.pop()
                worker = cls._workers[worker_id]
                worker.bind_to_user(user_uuid)
                cls._user_to_worker_map[user_uuid] = worker.container_id
                l.info(f"Assigned idle worker {worker.container_name} to user {user_uuid}")
                return worker

        l.info("No idle workers. Creating a new one synchronously for user request.")
        worker = None
        try:
            worker = await cls._create_worker()
            async with cls._state_lock:
                cls._check_binding_available_locked(user_uuid)
                worker.bind_to_user(user_uuid)
                cls._workers[worker.container_id] = worker
                cls._user_to_worker_map[user_uuid] = worker.container_id
            l.info(f"Assigned newly created worker {worker.container_name} to user {user_uuid}")
            return worker
        except (asyncio.CancelledError, WorkerProvisionError):
            if worker is not None:
                await cls._destroy_worker(worker)
            raise
        except Exception as e:
            l.error(f"Failed to create new worker for user request: {e}")
            if worker is not None:
                await cls._destroy_worker(worker)
            raise WorkerProvisionError("Could not provision a new worker environment at this time.") from e

    @classmethod
    async def create_session_for_user(
        cls,
        user_uuid: UUID,
        profile: str = "minimal",
        network_mode: str = "isolated",
        owner: str | None = None,
        allowed_hosts: list[str] | None = None,
        runtime_callback_url: str | None = None,
        cpu_limit: float | None = None,
        memory_limit_mb: int | None = None,
        custom_env: dict[str, str] | None = None,
    ) -> Worker:
        """
        Explicitly provisions or re-binds a session with a target profile and network policy.
        """
        if cls._shutdown_event and cls._shutdown_event.is_set():
            raise WorkerPoolShuttingDownError()

        allowed_hosts = allowed_hosts or []
        custom_env = custom_env or {}
        if network_mode == "public" and not cls._public_allowed(profile, owner):
            raise PublicNetworkDeniedError(profile, owner)
        req_cpu = cpu_limit if (cpu_limit and cpu_limit > 0) else cls.WORKER_CPU
        req_mem = memory_limit_mb if (memory_limit_mb and memory_limit_mb > 0) else cls.WORKER_RAM_MB

        target_callback_url = runtime_callback_url
        if network_mode in ("public", "allowlist") or cls.WORKER_INTERNET_ACCESS:
            gateway_ip = cls.GATEWAY_INTERNET_NET_IP
        else:
            gateway_ip = cls.GATEWAY_INTERNAL_IP

        expected_proxy_url = f"http://{gateway_ip}:3874/api/v1/sessions/{user_uuid}/callback" if target_callback_url else None
        expected_custom_env = dict(custom_env or {})
        if expected_proxy_url:
            expected_custom_env["ACTIONSCAT_RUNTIME_ENDPOINT"] = expected_proxy_url

        # 1. Check if user already has an active worker
        old_worker_to_destroy = None
        async with cls._state_lock:
            if user_uuid in cls._user_to_worker_map:
                worker_id = cls._user_to_worker_map[user_uuid]
                existing_worker = cls._workers.get(worker_id)
                if existing_worker:
                    worker_cpu = existing_worker.cpu_limit if (existing_worker.cpu_limit and existing_worker.cpu_limit > 0) else cls.WORKER_CPU
                    worker_mem = existing_worker.memory_limit_mb if (existing_worker.memory_limit_mb and existing_worker.memory_limit_mb > 0) else cls.WORKER_RAM_MB

                    # Strictly enforce FULL effective policy matching before permitting worker reuse.
                    # If allowed_hosts, cpu_limit, memory_limit_mb, custom_env, profile, network_mode, or runtime_callback_url
                    # differ in any way, fail-recreate to prevent security boundary widening or policy bypass.
                    callback_matched = (
                        existing_worker.target_callback_url == target_callback_url
                        or existing_worker.runtime_callback_url == runtime_callback_url
                        or (expected_proxy_url is not None and existing_worker.runtime_callback_url == expected_proxy_url)
                    )
                    env_matched = (
                        (existing_worker.custom_env or {}) == expected_custom_env
                        or (existing_worker.custom_env or {}) == (custom_env or {})
                    )
                    if (
                        existing_worker.profile == profile
                        and existing_worker.network_mode == network_mode
                        and existing_worker.owner == owner
                        and callback_matched
                        and sorted(existing_worker.allowed_hosts or []) == sorted(allowed_hosts or [])
                        and env_matched
                        and abs(worker_cpu - req_cpu) < 1e-6
                        and worker_mem == req_mem
                    ):
                        existing_worker.touch()
                        l.info(f"Reusing existing worker {existing_worker.container_name} for session {user_uuid}")
                        return existing_worker
                    else:
                        # Policy/profile changed -> must release existing worker to enforce new policy
                        l.info(f"Session policy changed for user {user_uuid}, releasing previous worker {existing_worker.container_name}")
                        cls._detach_worker_locked(existing_worker, user_uuid)
                        old_worker_to_destroy = existing_worker

        if old_worker_to_destroy:
            await cls._destroy_worker(old_worker_to_destroy)

        # 2. If requested is default minimal profile with default network and no special callback/limits,
        # can reuse an idle worker from pool
        if (
            profile == "minimal"
            and network_mode == "isolated"
            and not allowed_hosts
            and not runtime_callback_url
            and not cpu_limit
            and not memory_limit_mb
            and not custom_env
        ):
            async with cls._state_lock:
                cls._check_binding_available_locked(user_uuid)
                if cls._idle_worker_ids:
                    worker_id = cls._idle_worker_ids.pop()
                    worker = cls._workers[worker_id]
                    worker.bind_to_user(
                        user_uuid,
                        profile=profile,
                        network_mode=network_mode,
                        allowed_hosts=allowed_hosts,
                        runtime_callback_url=runtime_callback_url,
                        target_callback_url=target_callback_url,
                        custom_env=custom_env,
                    )
                    cls._user_to_worker_map[user_uuid] = worker.container_id
                    l.info(f"Assigned idle worker {worker.container_name} to user {user_uuid}")
                    return worker

        # 3. Provision a dedicated worker tailored to the session profile and network policy
        worker = None
        try:
            worker = await cls._create_worker(
                user_uuid=user_uuid,
                profile=profile,
                network_mode=network_mode,
                allowed_hosts=allowed_hosts,
                runtime_callback_url=runtime_callback_url,
                target_callback_url=target_callback_url,
                cpu_limit=cpu_limit,
                memory_limit_mb=memory_limit_mb,
                custom_env=custom_env,
            )
            async with cls._state_lock:
                if network_mode == "public" and not cls._public_allowed(profile, owner):
                    # Revoked while this worker was being created: never let it commit.
                    raise PublicNetworkDeniedError(profile, owner)
                cls._check_binding_available_locked(user_uuid)
                worker.owner = owner
                worker.bind_to_user(
                    user_uuid,
                    profile=profile,
                    network_mode=network_mode,
                    allowed_hosts=allowed_hosts,
                    runtime_callback_url=worker.runtime_callback_url,
                    target_callback_url=worker.target_callback_url,
                    custom_env=worker.custom_env,
                )
                cls._workers[worker.container_id] = worker
                cls._user_to_worker_map[user_uuid] = worker.container_id
            l.info(f"Assigned newly provisioned worker {worker.container_name} (profile={profile}, net={network_mode}) to user {user_uuid}")
            return worker
        except (asyncio.CancelledError, PublicNetworkDeniedError, WorkerProvisionError):
            if worker is not None:
                await cls._destroy_worker(worker)
            raise
        except Exception as e:
            l.error(f"Failed to create session worker for user {user_uuid}: {e}")
            if worker is not None:
                await cls._destroy_worker(worker)
            raise WorkerProvisionError("Could not provision a new worker environment for session.") from e

    @staticmethod
    def _policy_key(owner: str, profile: str) -> str:
        return f"{owner}\x00{profile}"

    @classmethod
    def _load_network_policy(cls) -> dict[str, bool]:
        """Loads the persisted policy. A missing file means nothing is allowed; an unreadable one fails closed."""
        import json
        try:
            with open(cls.NETWORK_POLICY_FILE, encoding="utf-8") as f:
                data = json.load(f)
            return {str(k): bool(v) for k, v in data.items()}
        except FileNotFoundError:
            return {}
        except Exception as e:
            l.error(f"Could not read network policy file {cls.NETWORK_POLICY_FILE}: {e}; denying all public access")
            return {}

    @classmethod
    def _persist_network_policy(cls) -> None:
        import json
        import os
        tmp = f"{cls.NETWORK_POLICY_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cls._public_policy, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, cls.NETWORK_POLICY_FILE)

    @classmethod
    async def get_public_network_policy(cls, profile: str, owner: str) -> bool:
        async with cls._state_lock:
            return cls._public_policy.get(cls._policy_key(owner, profile), False)

    @classmethod
    def _public_allowed(cls, profile: str, owner: str | None) -> bool:
        """Unowned sessions are not governed by the policy. Caller holds _state_lock or accepts a racy early check."""
        return not owner or cls._public_policy.get(cls._policy_key(owner, profile), False)

    @classmethod
    async def set_public_network_policy(cls, profile: str, owner: str, allowed: bool) -> int:
        """
        Allows or revokes public network access for the sessions of one (owner, profile).

        The decision is persisted before it takes effect. Revoking is atomic with respect to
        session provisioning: the policy flips and every live public worker of that owner and
        profile is unbound under the state lock, and a public worker still being created is
        rejected when it tries to commit. Other owners and profiles are untouched. Returns the
        number of workers destroyed.
        """
        victims: list[Worker] = []
        async with cls._state_lock:
            previous = dict(cls._public_policy)
            cls._public_policy[cls._policy_key(owner, profile)] = allowed
            try:
                cls._persist_network_policy()
            except Exception:
                cls._public_policy = previous
                raise
            if not allowed:
                for worker in list(cls._workers.values()):
                    if worker.profile == profile and worker.owner == owner and worker.network_mode == "public":
                        cls._detach_worker_locked(worker)
                        victims.append(worker)

        for worker in victims:
            l.info(f"Revoking public network: destroying worker {worker.container_name}")
            await cls._destroy_worker(worker)
        if victims:
            cls._create_background_task(cls._replenish_idle_pool(), "replenish_idle_pool")
        return len(victims)

    @classmethod
    async def release_worker_by_user(cls, user_uuid: UUID) -> None:
        """Releases a user's worker session."""
        async with cls._state_lock:
            worker_to_destroy = cls.get_worker_by_user(user_uuid)
            if worker_to_destroy:
                cls._detach_worker_locked(worker_to_destroy, user_uuid)

        if worker_to_destroy:
            l.info(f"Releasing worker {worker_to_destroy.container_name} from user {user_uuid}")
            await cls._destroy_worker(worker_to_destroy)
            cls._create_background_task(cls._replenish_idle_pool(), "replenish_idle_pool")
        else:
            l.warning(f"No active worker found for user {user_uuid} during release request.")

    @classmethod
    async def release_worker(cls, worker: "Worker") -> None:
        """
        Releases a specific worker instance.
        Idempotent: if worker is already released or being destroyed, ignores.
        """
        async with cls._state_lock:
            if cls._workers.get(worker.container_id) is not worker:
                l.debug(f"Worker {worker.container_name} already removed from pool.")
                return
            cls._detach_worker_locked(worker)

        l.info(f"Releasing worker {worker.container_name}")
        await cls._destroy_worker(worker)
        cls._create_background_task(cls._replenish_idle_pool(), "replenish_idle_pool")

    @classmethod
    async def _replenish_idle_pool(cls) -> None:
        """Ensures minimum idle workers are available."""
        if cls._shutdown_event and cls._shutdown_event.is_set():
            return

        async with cls._state_lock:
            if cls._is_replenishing:
                return
            needed = cls.MIN_IDLE_WORKERS - len(cls._idle_worker_ids)
            if needed <= 0:
                return
            l.info(f"Replenishing idle pool. Need to create {needed} worker(s).")
            cls._is_replenishing = True

        try:
            tasks = [cls._create_worker() for _ in range(needed)]
            new_workers = await asyncio.gather(*tasks, return_exceptions=True)

            async with cls._state_lock:
                for worker in new_workers:
                    if isinstance(worker, Worker):
                        cls._workers[worker.container_id] = worker
                        cls._idle_worker_ids.add(worker.container_id)
                    else:
                        l.error(f"Failed to create worker during replenishment: {worker}")
        except asyncio.CancelledError:
            l.debug("Replenish pool task cancelled")
            raise
        finally:
            async with cls._state_lock:
                cls._is_replenishing = False

    @classmethod
    def get_worker_by_id(cls, worker_id: str) -> Worker | None:
        return cls._workers.get(worker_id)

    @classmethod
    def get_worker_by_user(cls, user_uuid: UUID) -> Worker | None:
        container_id = cls._user_to_worker_map.get(user_uuid)
        if container_id:
            return cls._workers.get(container_id)
        return None

    @classmethod
    def get_active_worker_by_user(cls, user_uuid: UUID) -> Worker | None:
        """Gets active worker bound to user_uuid, if present and not destroyed."""
        worker = cls.get_worker_by_user(user_uuid)
        if worker and not worker._destroyed and worker.status != WorkerStatus.ERROR:
            return worker
        return None

    @classmethod
    async def _is_container_alive(cls, worker: Worker) -> bool:
        """Checks if a worker's Docker container is still running."""
        try:
            container = cls._docker.containers.container(worker.container_id)
            info = await container.show()
            return info["State"]["Running"]
        except DockerError:
            return False

    @classmethod
    async def _recycle_once(cls) -> None:
        """Detach idle or dead workers and retry outstanding deletions."""
        victims: list[Worker] = []
        async with cls._state_lock:
            for worker in cls._workers.values():
                if worker._active_operations:
                    continue
                if worker.is_timed_out(cls.WORKER_IDLE_TIMEOUT):
                    l.warning(f"Worker {worker.container_name} timed out.")
                elif not await cls._is_container_alive(worker):
                    l.warning(f"Worker {worker.container_name} container is dead. Scheduling cleanup.")
                else:
                    continue
                victims.append(worker)

            for worker in victims:
                cls._detach_worker_locked(worker)
            pending = list(cls._pending_destruction.values())

        if pending:
            await asyncio.gather(*(cls._destroy_worker(w) for w in pending))
            cls._create_background_task(cls._replenish_idle_pool(), "replenish_idle_pool")

    @classmethod
    async def recycle_timed_out_workers(cls) -> None:
        """Background task to destroy timed-out and dead workers."""
        while not (cls._shutdown_event and cls._shutdown_event.is_set()):
            await asyncio.sleep(cls.RECYCLING_INTERVAL)
            try:
                await cls._recycle_once()

            except asyncio.CancelledError:
                l.info("Idle worker recycling task cancelled.")
                break
            except Exception as e:
                l.error(f"Error in recycle_timed_out_workers: {e}")

    @classmethod
    def get_workers(cls) -> dict[str, Worker]:
        """Returns a shallow copy of the current workers dict (thread-safe snapshot)."""
        return cls._workers.copy()

    @classmethod
    def get_user_to_worker_map(cls) -> dict[UUID, str]:
        """Returns a shallow copy of the user-to-worker mapping (thread-safe snapshot)."""
        return cls._user_to_worker_map.copy()

    @classmethod
    def get_is_initializing(cls) -> bool:
        """Returns whether the pool is still initializing."""
        return cls._is_initializing

    @classmethod
    def get_docker(cls) -> Docker:
        """Returns the Docker client instance."""
        assert cls._docker is not None, "WorkerPool not initialized"
        return cls._docker
