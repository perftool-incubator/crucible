"""Helpers for running Crucible commands in the host execution context."""

import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path


_CONTAINER_RUNTIME_ENVIRONMENT = (
    "CONTAINER_HOST",
    "CONTAINER_CONNECTION",
    "CONTAINERS_STORAGE_CONF",
    "CONTAINERS_CONF",
    "PODMAN_CONNECTIONS_CONF",
    "DOCKER_HOST",
    "SESSION_ID",
    "PYTHONPATH",
    "PYTHONHOME",
    "CRUCIBLE_MCP_HOST_SERVICE_STARTS",
)
_MCP_SESSION_ENVIRONMENT = (
    "CRUCIBLE_MCP_SESSION_ID",
    "CRUCIBLE_MCP_EVENT_FILE",
)
MCP_SERVICE_CGROUP_PARENT = "crucible-mcp.slice"
HOST_PROC_ROOT = Path("/hostproc")
HOST_PROC_MOUNT = f"--mount=type=bind,source=/proc,destination={HOST_PROC_ROOT}"
DEFAULT_HOST_BRIDGE_SOCKET = Path(
    "/var/lib/crucible/mcp/host-bridge/bridge.sock"
)
_HOST_SYSTEM_PATH = (
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
)


def host_context_command(
    command: Sequence[str],
    working_directory: str = "/",
    *,
    host_proc_root: str | Path = "/proc",
) -> list[str]:
    """Enter the host namespaces/root before executing a command."""

    host_init = Path(host_proc_root) / "1"
    host_namespaces = host_init / "ns"

    return [
        "nsenter",
        f"--mount={host_namespaces / 'mnt'}",
        f"--cgroup={host_namespaces / 'cgroup'}",
        f"--net={host_namespaces / 'net'}",
        f"--root={host_init / 'root'}",
        f"--wdns={working_directory}",
        "--",
        *command,
    ]


def host_context_environment(
    environment: Mapping[str, str], *, preserve_mcp_session: bool = False
) -> dict[str, str]:
    """Prepare an environment for commands running in the host root."""

    result = dict(environment)
    for name in _CONTAINER_RUNTIME_ENVIRONMENT:
        result.pop(name, None)
    if not preserve_mcp_session:
        for name in _MCP_SESSION_ENVIRONMENT:
            result.pop(name, None)

    # nsenter switches to the host root but keeps this process's PATH. Make
    # sure host utilities installed in sbin directories remain discoverable.
    path_entries = [
        entry for entry in result.get("PATH", "").split(os.pathsep) if entry
    ]
    result["PATH"] = os.pathsep.join(
        dict.fromkeys((*_HOST_SYSTEM_PATH, *path_entries))
    )
    return result


def host_bridge_command(
    command: Sequence[str],
    socket_path: str | Path = DEFAULT_HOST_BRIDGE_SOCKET,
    working_directory: str = "/",
) -> list[str]:
    """Run an allowlisted host operation through the private host bridge."""

    return [
        sys.executable,
        "-m",
        "crucible_mcp.host_bridge_client",
        "--socket",
        str(socket_path),
        "--working-directory",
        working_directory,
        "--",
        *command,
    ]


def host_bridge_environment(
    environment: Mapping[str, str], crucible_home: str | Path | None = None
) -> dict[str, str]:
    """Pass only MCP lifecycle correlation fields through the host bridge."""

    result = {
        name: environment[name]
        for name in _MCP_SESSION_ENVIRONMENT
        if name in environment
    }
    if crucible_home is not None:
        result["PYTHONPATH"] = str(Path(crucible_home) / "mcp")
    return result
