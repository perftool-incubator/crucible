"""Allowlisted host execution service for the unprivileged MCP listener.

The bridge runs in a separate, local-only controller container with host
namespace access. The network-facing MCP listener can request only the
specific Crucible and supervisor operations that MCP exposes; it cannot ask
the bridge to execute an arbitrary host command.
"""

import argparse
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import socketserver
import subprocess
import sys
import time
import uuid
from typing import Any

from .host import (
    HOST_PROC_MOUNT,
    MCP_SERVICE_CGROUP_PARENT,
    host_context_command,
    host_context_environment,
)
from .host_bridge_client import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES

_SUPERVISOR_INSPECT_FORMAT = "{{.Id}}|{{.State.Status}}|{{.State.ExitCode}}|{{.State.Pid}}"
_SUPERVISOR_SESSION_SLOT = "<mcp-session-id>"
_SUPERVISOR_EVENT_SLOT = "<mcp-event-file>"
_SUPERVISOR_OPERATION_SLOT = "<mcp-operation>"
_SUPERVISOR_JOB_MOUNT_SLOT = "<job-mount>"
_JOB_NAME = re.compile(r"^crucible-mcp-job-([0-9a-f-]{36})$")
_RUN_NAME = re.compile(r"^crucible-rickshaw-run-([0-9a-f-]{36})$")
_ALLOWED_OPERATIONS = {
    "run",
    "postprocess",
    "index",
    "delete_indexed_result",
    "archive_local_run",
    "unarchive_local_run",
}


class BridgeRequestError(ValueError):
    """The request is outside the MCP host-operation contract."""


class HostCommandPolicy:
    def __init__(
        self,
        crucible_home: Path,
        controller_image: str,
        job_root: Path,
        run_root: Path,
        archive_root: Path,
    ):
        self.home = crucible_home.resolve(strict=True)
        self.controller_image = controller_image
        self.job_root = job_root.resolve(strict=True)
        self.run_root = run_root.resolve(strict=True)
        self.archive_root = archive_root.resolve(strict=True)
        self.crucible_command = str(
            (self.home / "bin" / "crucible").resolve(strict=True)
        )

    def _canonical_cli_command(self, command: list[str]) -> list[str] | None:
        if not command or not Path(command[0]).is_absolute():
            return None
        try:
            executable = Path(command[0]).resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if str(executable) != self.crucible_command:
            return None
        return [self.crucible_command, *command[1:]]

    @staticmethod
    def _canonical_child(candidate: str, root: Path, *, directory: bool) -> Path:
        path = Path(candidate)
        if not path.is_absolute():
            raise BridgeRequestError("host operation paths must be absolute")
        try:
            canonical = path.resolve(strict=True)
            canonical.relative_to(root)
        except (OSError, ValueError) as exc:
            raise BridgeRequestError("host path is outside the configured MCP operation roots") from exc
        if canonical == root:
            raise BridgeRequestError("host operation cannot target an approved root itself")
        if directory and not canonical.is_dir():
            raise BridgeRequestError("host operation target must be a directory")
        if not directory and not canonical.is_file():
            raise BridgeRequestError("host operation target must be a regular file")
        return canonical

    @staticmethod
    def _uuid(value: str) -> str:
        try:
            parsed = uuid.UUID(value)
        except (ValueError, AttributeError) as exc:
            raise BridgeRequestError("invalid MCP job identity") from exc
        if str(parsed) != value.lower():
            raise BridgeRequestError("invalid MCP job identity")
        return str(parsed)

    def _validate_cli_operation(
        self, operation: str, command: list[str], job_directory: Path | None = None
    ) -> None:
        command = self._canonical_cli_command(command) or []
        if not command:
            raise BridgeRequestError("only Crucible CLI operations may run through the bridge")
        args = command[1:]
        expected_cli = {
            "run": "run",
            "postprocess": "postprocess",
            "index": "index",
            "delete_indexed_result": "rm",
            "archive_local_run": "archive",
            "unarchive_local_run": "unarchive",
        }.get(operation)
        if not expected_cli or not args or args[0] != expected_cli:
            raise BridgeRequestError("CLI command does not match the MCP job operation")

        if operation == "run":
            if len(args) != 2:
                raise BridgeRequestError("run operation has invalid arguments")
            input_file = self._canonical_child(args[1], self.job_root, directory=False)
            if input_file.name != "run-file.json" or input_file.parent.name != "input":
                raise BridgeRequestError("run operation must use its staged run file")
            try:
                self._uuid(input_file.parent.parent.name)
            except BridgeRequestError:
                raise BridgeRequestError("run file is not in an MCP job directory") from None
            if job_directory is not None:
                try:
                    input_file.relative_to(job_directory)
                except ValueError as exc:
                    raise BridgeRequestError("run file is outside its MCP job directory") from exc
            return

        if operation == "delete_indexed_result":
            if len(args) != 3 or args[1] != "--run" or not args[2] or len(args[2]) > 256:
                raise BridgeRequestError("indexed-result deletion has invalid arguments")
            if "\x00" in args[2]:
                raise BridgeRequestError("indexed-result identifier is invalid")
            return

        if len(args) != 2:
            raise BridgeRequestError("local run operation has invalid arguments")
        if operation in {"postprocess", "index"}:
            for root in (self.run_root, self.job_root):
                try:
                    self._canonical_child(args[1], root, directory=True)
                    return
                except BridgeRequestError:
                    continue
            raise BridgeRequestError("local processing target is outside the configured run roots")

        is_unarchive = operation == "unarchive_local_run"
        root = self.archive_root if is_unarchive else self.run_root
        target = self._canonical_child(args[1], root, directory=not is_unarchive)
        if target.parent != root:
            raise BridgeRequestError("archive operations must target a direct root child")
        if is_unarchive and target.suffixes[-2:] != [".tar", ".xz"]:
            raise BridgeRequestError("unarchive operation must target a .tar.xz file")

    def _validate_supervisor_run(self, command: list[str]) -> None:
        if len(command) < 7 or command[:5] != [
            "podman", "run", "--detach", "--rm", "--pull=never"
        ]:
            raise BridgeRequestError("unsupported host Podman command")
        if command[5] != "--name":
            raise BridgeRequestError("supervisor container name is required")
        match = _JOB_NAME.fullmatch(command[6])
        if not match:
            raise BridgeRequestError("unsupported supervisor container name")
        job_id = self._uuid(match.group(1))

        # The launch shape is fixed.  Identity, operation, and job mount slots
        # are filled in below; every position is derived from this template so
        # adding an argument cannot silently shift an index.
        expected = [
            "podman", "run", "--detach", "--rm", "--pull=never", "--name", command[6],
            "--user=0:0",
            "--cgroups=disabled",
            "--label", f"io.crucible.mcp.job-id={job_id}", "--label",
            "io.crucible.mcp.supervisor=true", "--privileged", "--ipc=host",
            "--net=host", "--security-opt=label=disable", HOST_PROC_MOUNT,
            _SUPERVISOR_JOB_MOUNT_SLOT,
            f"--mount=type=bind,source={self.home},destination={self.home}",
            "--env", f"PYTHONPATH={self.home / 'mcp'}", "--env",
            _SUPERVISOR_SESSION_SLOT, "--env", _SUPERVISOR_EVENT_SLOT, "--env",
            f"CRUCIBLE_MCP_CGROUP_PARENT={MCP_SERVICE_CGROUP_PARENT}",
            self.controller_image,
            "python3", "-m", "crucible_mcp.supervisor", "--operation",
            _SUPERVISOR_OPERATION_SLOT,
            "--job-directory", "/job", "--working-directory", str(self.home), "--",
        ]
        job_mount_index = expected.index(_SUPERVISOR_JOB_MOUNT_SLOT)
        label_index = expected.index("--label")
        session_index = expected.index(_SUPERVISOR_SESSION_SLOT)
        event_index = expected.index(_SUPERVISOR_EVENT_SLOT)
        operation_index = expected.index(_SUPERVISOR_OPERATION_SLOT)
        child_index = len(expected)
        if len(command) <= child_index:
            raise BridgeRequestError("unsupported host Podman command")

        job_directory = (self.job_root / job_id).resolve(strict=True)
        if job_directory.parent != self.job_root or not job_directory.is_dir():
            raise BridgeRequestError("supervision directory is outside the configured job root")
        if command[label_index:label_index + 4] != [
            "--label",
            f"io.crucible.mcp.job-id={job_id}",
            "--label",
            "io.crucible.mcp.supervisor=true",
        ]:
            raise BridgeRequestError("supervisor labels do not match the job")

        try:
            session_id = self._uuid(
                command[session_index].removeprefix("CRUCIBLE_MCP_SESSION_ID=")
            )
        except BridgeRequestError:
            raise BridgeRequestError("invalid supervisor session identity") from None
        event_path = str(job_directory / "events.jsonl")
        expected[job_mount_index] = (
            f"--mount=type=bind,source={job_directory},destination=/job"
        )
        expected[session_index] = f"CRUCIBLE_MCP_SESSION_ID={session_id}"
        expected[event_index] = f"CRUCIBLE_MCP_EVENT_FILE={event_path}"
        operation = command[operation_index]
        expected[operation_index] = operation
        if command[:child_index] != expected:
            raise BridgeRequestError("supervisor launch arguments do not match the host policy")
        if operation not in _ALLOWED_OPERATIONS:
            raise BridgeRequestError("unsupported MCP supervisor operation")
        self._validate_cli_operation(operation, command[child_index:], job_directory)

    def validate(self, request: dict[str, Any]) -> tuple[list[str], str, float | None]:
        command = request.get("command")
        cwd = request.get("working_directory")
        environment = request.get("environment", {})
        if (
            not isinstance(command, list)
            or not command
            or len(command) > 256
            or any(not isinstance(item, str) or "\x00" in item for item in command)
        ):
            raise BridgeRequestError("invalid host command")
        command = self._canonical_cli_command(command) or command
        if not isinstance(cwd, str) or cwd not in {"/", str(self.home)}:
            raise BridgeRequestError("working directory is outside the host bridge policy")
        if not isinstance(environment, dict) or set(environment) - {
            "CRUCIBLE_MCP_SESSION_ID",
            "CRUCIBLE_MCP_EVENT_FILE",
        }:
            raise BridgeRequestError("unsupported host environment override")
        if environment:
            session_id = environment.get("CRUCIBLE_MCP_SESSION_ID")
            event_path = environment.get("CRUCIBLE_MCP_EVENT_FILE")
            if not isinstance(session_id, str) or not isinstance(event_path, str):
                raise BridgeRequestError("MCP correlation fields must be supplied together")
            self._uuid(session_id)
            canonical_event = self._canonical_child(
                event_path, self.job_root, directory=False
            )
            if canonical_event.name != "events.jsonl":
                raise BridgeRequestError("MCP event file is outside its approved job path")
            try:
                self._uuid(canonical_event.parent.name)
            except BridgeRequestError:
                raise BridgeRequestError("MCP event file is outside its approved job path") from None

        if command == [self.crucible_command, "start", "opensearch"] and cwd == str(self.home):
            timeout = 300.0
        elif command[0] == "podman" and len(command) == 5 and command[1:4] in (
            ["inspect", "--format", _SUPERVISOR_INSPECT_FORMAT],
            ["inspect", "--format", "{{.Id}}"],
        ):
            if not (_JOB_NAME.fullmatch(command[4]) or _RUN_NAME.fullmatch(command[4])):
                raise BridgeRequestError("unsupported container inspection target")
            if command[3] == "{{.Id}}" and not _RUN_NAME.fullmatch(command[4]):
                raise BridgeRequestError("unsupported container inspection target")
            timeout = 15.0
        elif command[0] == "podman" and len(command) == 3 and command[1] in {"wait", "stop"}:
            if not _JOB_NAME.fullmatch(command[2]):
                raise BridgeRequestError("unsupported supervisor container target")
            timeout = None if command[1] == "wait" else 30.0
        elif command[:2] == ["podman", "run"]:
            if cwd != "/":
                raise BridgeRequestError("supervisor launch must use the host root")
            self._validate_supervisor_run(command)
            timeout = 30.0
        elif command[0] == self.crucible_command:
            operation = next(
                (
                    name
                    for name, cli in {
                        "run": "run",
                        "postprocess": "postprocess",
                        "index": "index",
                        "delete_indexed_result": "rm",
                        "archive_local_run": "archive",
                        "unarchive_local_run": "unarchive",
                    }.items()
                    if len(command) > 1 and command[1] == cli
                ),
                "",
            )
            self._validate_cli_operation(operation, command)
            if cwd != str(self.home):
                raise BridgeRequestError("Crucible CLI operation must use the configured checkout")
            timeout = 24 * 60 * 60.0
        else:
            raise BridgeRequestError("host command is not in the MCP host-operation allowlist")

        child_environment = host_context_environment(os.environ)
        for name, value in environment.items():
            if not isinstance(value, str) or "\x00" in value or len(value) > 4096:
                raise BridgeRequestError("invalid MCP environment value")
            child_environment[name] = value
        child_environment["CRUCIBLE_MCP_CGROUP_PARENT"] = MCP_SERVICE_CGROUP_PARENT
        return host_context_command(command, cwd), child_environment, timeout


class _ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class _RequestHandler(socketserver.StreamRequestHandler):
    def _client_disconnected(self) -> bool:
        """Return when the one-shot bridge client closes its request socket."""

        try:
            poller = select.poll()
            poller.register(self.connection, select.POLLIN)
            events = poller.poll(0)
        except (OSError, ValueError):
            # A readiness check failure must stop the child too. In particular,
            # select.select raises ValueError for descriptors at FD_SETSIZE.
            return True
        # The client sends exactly one request. Any later socket activity is
        # either its close or a protocol violation, so the host command should
        # no longer be allowed to outlive this request.
        return bool(events)

    @staticmethod
    def _terminate_command(process: subprocess.Popen) -> tuple[str, str]:
        """Stop and reap the host command and any children it started."""

        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = process.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate()
        return _as_text(stdout), _as_text(stderr)

    def _run_host_command(
        self,
        command: list[str],
        working_directory: str,
        environment: dict[str, str],
        timeout: float | None,
    ) -> dict[str, Any] | None:
        process = subprocess.Popen(
            command,
            cwd=working_directory,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            wait_timeout = 0.1
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stdout, stderr = self._terminate_command(process)
                    return {
                        "returncode": 124,
                        "stdout": stdout,
                        "stderr": stderr,
                        "error": "host operation timed out",
                    }
                wait_timeout = min(wait_timeout, remaining)
            try:
                stdout, stderr = process.communicate(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                if self._client_disconnected():
                    self._terminate_command(process)
                    return None
                continue
            return {
                "returncode": process.returncode,
                "stdout": _as_text(stdout),
                "stderr": _as_text(stderr),
            }

    def handle(self) -> None:
        raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        response: dict[str, Any] | None
        if len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
            response = {"returncode": 125, "stdout": "", "stderr": "", "error": "request too large or incomplete"}
        else:
            try:
                request = json.loads(raw.decode("utf-8"))
                if not isinstance(request, dict):
                    raise BridgeRequestError("request must be a JSON object")
                command, environment, timeout = self.server.policy.validate(request)
                response = self._run_host_command(
                    command,
                    request["working_directory"],
                    environment,
                    timeout,
                )
            except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                response = {"returncode": 125, "stdout": "", "stderr": "", "error": str(exc)}
        if response is None:
            return
        encoded = json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(encoded) > MAX_RESPONSE_BYTES:
            encoded = json.dumps(
                {"returncode": 125, "stdout": "", "stderr": "", "error": "host command output exceeded response limit"},
                separators=(",", ":"),
            ).encode("utf-8") + b"\n"
        try:
            self.wfile.write(encoded)
        except OSError:
            return


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--crucible-home", type=Path, required=True)
    parser.add_argument("--controller-image", required=True)
    parser.add_argument("--job-root", type=Path, required=True)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--archive-root", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.socket.is_symlink():
        parser.error("refusing to bind a symlink socket path")
    if args.socket.exists():
        if not args.socket.is_socket():
            parser.error("existing host bridge path is not a socket")
        args.socket.unlink()
    policy = HostCommandPolicy(
        args.crucible_home,
        args.controller_image,
        args.job_root,
        args.run_root,
        args.archive_root,
    )
    server = _ThreadingUnixStreamServer(str(args.socket), _RequestHandler)
    server.policy = policy
    os.chmod(args.socket, 0o600)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if args.socket.is_socket() and not args.socket.is_symlink():
            args.socket.unlink()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
