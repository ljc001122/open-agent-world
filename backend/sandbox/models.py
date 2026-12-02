"""Backend-neutral models for sandbox lifecycle and execution.

These types deliberately contain no Win32 handles or implementation details.  The
API and capability layers can therefore depend on them without learning how the
Windows security boundary is constructed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any, Mapping
from contextvars import ContextVar


# Follows a command through async tasks and native worker threads. WSL carries
# the value explicitly across its process boundary.
execution_command_id: ContextVar[str | None] = ContextVar("sandbox_command_id", default=None)


class _StringEnum(str, Enum):
    def __str__(self) -> str:
        return self.value


class SandboxState(_StringEnum):
    STOPPED = "stopped"
    READY = "ready"
    RUNNING = "running"
    ERROR = "error"


class ResourceAccess(_StringEnum):
    READ_ONLY = "read_only"
    READ_WRITE = "read_write"


@dataclass(frozen=True, slots=True)
class FolderMount:
    """Host-authorized, command-scoped path. Never an Agent tool argument."""
    name: str
    source: str
    access: ResourceAccess = ResourceAccess.READ_ONLY
    kind: str = "folder"
    environment_index: int | None = None

    def __post_init__(self):
        import re
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.name):
            raise ValueError("Invalid folder variable name")
        object.__setattr__(self, "access", ResourceAccess(self.access))
        if self.kind not in ("folder", "file"):
            raise ValueError("Invalid environment path type")
        if self.environment_index is not None and (type(self.environment_index) is not int or self.environment_index < 0):
            raise ValueError("Invalid folder environment operation index")

    @property
    def linux_path(self):
        name = self.name.upper() if self.environment_index is None else f"{self.name.upper()}/operation-{self.environment_index}"
        if self.kind == "file":
            # Keep the original filename/extension for model loaders.
            source = PureWindowsPath(self.source) if PureWindowsPath(self.source).drive else Path(self.source)
            return f"/sandbox/files/{name}/{source.name}"
        return f"/sandbox/folders/{name}"


class SandboxEventType(_StringEnum):
    STATE_CHANGED = "sandbox_state_changed"
    COMMAND_STARTED = "sandbox_command_started"
    STDOUT = "sandbox_stdout"
    STDERR = "sandbox_stderr"
    COMMAND_FINISHED = "sandbox_command_finished"
    RESOURCE_ATTACHED = "sandbox_resource_attached"
    RESOURCE_DETACHED = "sandbox_resource_detached"
    RUNTIME_ERROR = "runtime_error"


@dataclass(frozen=True, slots=True)
class SandboxLimits:
    """Requested command-tree limits; unsupported custom values must fail closed."""

    memory_bytes: int = 2048 * 1024 * 1024
    active_process_limit: int = 64
    default_timeout_seconds: float = 6000.0

    def __post_init__(self) -> None:
        if self.memory_bytes < 16 * 1024 * 1024:
            raise ValueError("memory_bytes must be at least 16 MiB")
        if self.active_process_limit < 1:
            raise ValueError("active_process_limit must be positive")
        if self.default_timeout_seconds <= 0:
            raise ValueError("default_timeout_seconds must be positive")


@dataclass(frozen=True, slots=True)
class ResourceAttachment:
    sandbox_id: str
    resource_id: str
    source: Path
    relative_path: str
    access: ResourceAccess


@dataclass(frozen=True, slots=True)
class SandboxInfo:
    sandbox_id: str
    state: SandboxState
    workspace: PurePath
    attachments: tuple[ResourceAttachment, ...] = ()
    security_boundary: str = "unknown"
    network_enabled: bool = False
    network_transport: str = "none"
    supported_network_modes: tuple[str, ...] = ("disabled",)
    network_reason: str = "This runtime only enforces disabled networking"
    active_command: tuple[str, ...] | None = None
    runtime_id: str = "unknown"
    platform: str = "unknown"
    shell: tuple[str, ...] = ()
    workspace_path: str | None = None
    workspace_access: ResourceAccess = ResourceAccess.READ_WRITE
    resources_path: PurePath | None = None
    available: bool = True
    unavailable_reason: str | None = None
    runtime_locked: bool = True
    network_available: bool = False
    network_status: str = "not_implemented"
    resource_limits_available: bool = True
    resource_limit_reason: str = ""


@dataclass(frozen=True, slots=True)
class CommandResult:
    sandbox_id: str
    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float
    timed_out: bool = False
    cancelled: bool = False
    command_id: str | None = None
    concurrent_commands: tuple[Mapping[str, Any], ...] = ()
    working_directory: str = ""
    saved_outputs: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class SandboxEvent:
    sandbox_id: str
    type: SandboxEventType
    payload: Mapping[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class SandboxError(RuntimeError):
    """Base class for sandbox lifecycle and execution failures."""


class SandboxNotFoundError(SandboxError):
    pass


class SandboxStateError(SandboxError):
    pass


class SandboxOperationError(SandboxError):
    """An operational failure, safe to return without ending an Agent turn."""

    code = "sandbox_operation_failed"
    retryable = False

    def feedback(self):
        return {"ok": False, "error": {"code": self.code,
            "type": type(self).__name__, "message": str(self), "retryable": self.retryable}}


class SandboxPreparationError(SandboxOperationError):
    code = "environment_preparation_failed"


class SandboxSecurityError(SandboxError):
    """A required native security primitive could not be established."""


class SandboxNetworkError(SandboxSecurityError):
    """The isolated egress path failed before the workload could be admitted."""

    code = "network_setup_failed"


class SandboxValidationError(SandboxError, ValueError):
    pass


class SandboxBusyError(SandboxOperationError, SandboxStateError, SandboxValidationError):
    """A temporary shared-resource conflict that the caller can retry."""

    code = "resource_busy"
    retryable = True

