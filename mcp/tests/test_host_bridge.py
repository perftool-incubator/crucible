import json
import os
import select
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from crucible_mcp.host import MCP_SERVICE_CGROUP_PARENT
from crucible_mcp.host_bridge import (
    BridgeRequestError,
    HostCommandPolicy,
    _RequestHandler,
)
from crucible_mcp.runner import supervisor_podman_arguments


class TestHostCommandPolicy(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.home = self.root / "crucible"
        (self.home / "bin").mkdir(parents=True)
        (self.home / "bin" / "crucible").touch()
        self.job_root = self.root / "jobs"
        self.run_root = self.root / "runs"
        self.archive_root = self.root / "archives"
        for path in (self.job_root, self.run_root, self.archive_root):
            path.mkdir()
        self.run = self.run_root / "run-one"
        self.run.mkdir()
        self.policy = HostCommandPolicy(
            self.home,
            "controller:test",
            self.job_root,
            self.run_root,
            self.archive_root,
        )
        self.job_id = str(uuid.uuid4())
        self.session_id = str(uuid.uuid4())
        self.job_directory = self.job_root / self.job_id
        input_directory = self.job_directory / "input"
        input_directory.mkdir(parents=True)
        self.run_file = input_directory / "run-file.json"
        self.run_file.write_text("{}", encoding="utf-8")

    def tearDown(self):
        self.directory.cleanup()

    def _supervisor_command(self, operation="run", child=None):
        name = f"crucible-mcp-job-{self.job_id}"
        event_file = self.job_directory / "events.jsonl"
        if child is None:
            child = [str(self.home / "bin" / "crucible"), "run", str(self.run_file)]
        return [
            "podman", "run", "--detach", "--rm", "--pull=never", "--name", name,
            "--cgroup-parent=crucible-mcp.slice",
            "--label", f"io.crucible.mcp.job-id={self.job_id}", "--label",
            "io.crucible.mcp.supervisor=true", "--privileged", "--pid=host",
            "--ipc=host", "--net=host", "--security-opt=label=disable",
            f"--mount=type=bind,source={self.job_directory.resolve()},destination=/job",
            f"--mount=type=bind,source={self.home.resolve()},destination={self.home.resolve()}",
            "--env", f"PYTHONPATH={self.home.resolve() / 'mcp'}", "--env",
            f"CRUCIBLE_MCP_SESSION_ID={self.session_id}", "--env",
            f"CRUCIBLE_MCP_EVENT_FILE={event_file.resolve()}", "--env",
            "CRUCIBLE_MCP_CGROUP_PARENT=crucible-mcp.slice", "controller:test",
            "python3", "-m", "crucible_mcp.supervisor", "--operation", operation,
            "--job-directory", "/job", "--working-directory", str(self.home.resolve()),
            "--", *child,
        ]

    def test_allows_only_expected_supervisor_container_shape(self):
        command = self._supervisor_command()
        validated, environment, timeout = self.policy.validate(
            {"command": command, "working_directory": "/", "environment": {}}
        )
        self.assertEqual(validated[-len(command):], command)
        self.assertNotIn("CONTAINER_HOST", environment)
        self.assertNotIn("CRUCIBLE_MCP_SESSION_ID", environment)
        self.assertEqual(
            environment["CRUCIBLE_MCP_CGROUP_PARENT"], "crucible-mcp.slice"
        )
        self.assertEqual(timeout, 30.0)

    def test_generated_supervisor_arguments_are_accepted_by_podman_create(self):
        podman = shutil.which("podman")
        if podman is None:
            self.skipTest("Podman is unavailable")
        available = subprocess.run(
            [podman, "info", "--format", "{{.Host.Arch}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if available.returncode != 0:
            self.skipTest("Podman runtime is unavailable")

        image_suffix = uuid.uuid4().hex
        image = f"localhost/crucible-mcp-launch-test:{image_suffix}"
        job_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())
        job_directory = self.job_root / job_id
        (job_directory / "input").mkdir(parents=True)
        run_file = job_directory / "input" / "run-file.json"
        run_file.write_text("{}", encoding="utf-8")
        container_name = f"crucible-mcp-job-{job_id}"

        with tempfile.TemporaryDirectory() as build_directory:
            containerfile = Path(build_directory) / "Containerfile"
            containerfile.write_text(
                'FROM scratch\nCMD ["python3"]\n',
                encoding="utf-8",
            )
            build = subprocess.run(
                [podman, "build", "-t", image, build_directory],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(build.returncode, 0, build.stderr)

            try:
                arguments = supervisor_podman_arguments(
                    container_name=container_name,
                    job_id=job_id,
                    session_id=session_id,
                    job_directory=job_directory.resolve(),
                    event_path=(job_directory / "events.jsonl").resolve(),
                    crucible_home=self.home.resolve(),
                    controller_image=image,
                    operation="run",
                    command=[
                        str(self.home.resolve() / "bin" / "crucible"),
                        "run",
                        str(run_file.resolve()),
                    ],
                )
                policy = HostCommandPolicy(
                    self.home,
                    image,
                    self.job_root,
                    self.run_root,
                    self.archive_root,
                )
                policy.validate(
                    {
                        "command": ["podman", *arguments],
                        "working_directory": "/",
                        "environment": {},
                    }
                )
                create_command = [podman, "create", *arguments[2:]]
                created = subprocess.run(
                    create_command,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(created.returncode, 0, created.stderr)
            finally:
                subprocess.run(
                    [podman, "rm", "-f", container_name],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                subprocess.run(
                    [podman, "rmi", "-f", image],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )

    def test_runner_supervisor_launch_shape_satisfies_host_policy(self):
        """The runner's launch arguments must pass the bridge policy unchanged."""

        arguments = supervisor_podman_arguments(
            container_name=f"crucible-mcp-job-{self.job_id}",
            job_id=self.job_id,
            session_id=self.session_id,
            job_directory=self.job_directory.resolve(),
            event_path=(self.job_directory / "events.jsonl").resolve(),
            crucible_home=self.home.resolve(),
            controller_image="controller:test",
            operation="run",
            command=[
                str(self.home.resolve() / "bin" / "crucible"),
                "run",
                str(self.run_file.resolve()),
            ],
        )
        command = ["podman", *arguments]
        validated, environment, timeout = self.policy.validate(
            {"command": command, "working_directory": "/", "environment": {}}
        )
        self.assertEqual(validated[-len(command):], command)
        self.assertEqual(
            environment["CRUCIBLE_MCP_CGROUP_PARENT"], MCP_SERVICE_CGROUP_PARENT
        )
        self.assertEqual(timeout, 30.0)

    def test_rejects_arbitrary_host_commands_and_mount_changes(self):
        with self.assertRaises(BridgeRequestError):
            self.policy.validate(
                {
                    "command": ["/bin/cat", "/root/.ssh/id_rsa"],
                    "working_directory": "/",
                    "environment": {},
                }
            )

        command = self._supervisor_command()
        command[16] = "--mount=type=bind,source=/,destination=/hostfs"
        with self.assertRaises(BridgeRequestError):
            self.policy.validate(
                {"command": command, "working_directory": "/", "environment": {}}
            )

    def test_allows_only_fixed_result_service_start(self):
        home_alias = self.root / "crucible-alias"
        home_alias.symlink_to(self.home, target_is_directory=True)
        command = [str(home_alias / "bin" / "crucible"), "start", "opensearch"]
        validated, environment, timeout = self.policy.validate(
            {"command": command, "working_directory": str(self.home), "environment": {}}
        )
        self.assertEqual(
            validated[-3:],
            [str(self.policy.home / "bin" / "crucible"), "start", "opensearch"],
        )
        self.assertEqual(timeout, 300.0)
        self.assertEqual(
            environment["CRUCIBLE_MCP_CGROUP_PARENT"], "crucible-mcp.slice"
        )

        with self.assertRaises(BridgeRequestError):
            self.policy.validate(
                {
                    "command": command,
                    "working_directory": str(self.home),
                    "environment": {
                        "CRUCIBLE_MCP_CGROUP_PARENT": "attacker.slice"
                    },
                }
            )

        with self.assertRaises(BridgeRequestError):
            self.policy.validate(
                {
                    "command": [str(self.home / "bin" / "crucible"), "start", "mcp-server"],
                    "working_directory": str(self.home),
                    "environment": {},
                }
            )

    def test_accepts_symlinked_crucible_executable_for_supervisor(self):
        home_alias = self.root / "crucible-alias"
        home_alias.symlink_to(self.home, target_is_directory=True)
        child = [str(home_alias / "bin" / "crucible"), "run", str(self.run_file)]
        command = self._supervisor_command(child=child)

        validated, _environment, _timeout = self.policy.validate(
            {"command": command, "working_directory": "/", "environment": {}}
        )

        self.assertEqual(validated[-3:], child)

    def test_rejects_archive_root_and_nested_targets(self):
        nested = self.run / "nested"
        nested.mkdir()
        command = self._supervisor_command(
            "archive_local_run",
            [str(self.home / "bin" / "crucible"), "archive", str(nested)],
        )
        with self.assertRaises(BridgeRequestError):
            self.policy.validate(
                {"command": command, "working_directory": "/", "environment": {}}
            )

    def test_rejects_processing_roots(self):
        for operation in ("postprocess", "index"):
            for root in (self.run_root, self.job_root):
                command = [
                    str(self.home / "bin" / "crucible"),
                    operation,
                    str(root),
                ]
                with self.subTest(operation=operation, root=root), self.assertRaises(
                    BridgeRequestError
                ):
                    self.policy._validate_cli_operation(operation, command)

    def test_rejects_relative_operation_paths(self):
        with self.assertRaises(BridgeRequestError):
            self.policy._canonical_child("run-one", self.run_root, directory=True)


@unittest.skipUnless(os.geteuid() == 0, "rootful Podman is required")
@unittest.skipIf(shutil.which("podman") is None, "Podman is unavailable")
@unittest.skipUnless(
    Path("/run/systemd/system").is_dir(), "systemd is required for cgroups"
)
class TestSupervisorRuntime(unittest.TestCase):
    def _wait_for_supervisor_removal(self, podman: str, supervisor_name: str):
        waited = subprocess.run(
            [podman, "wait", supervisor_name],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if waited.returncode == 0:
            self.assertEqual(waited.stdout.strip(), "0", waited.stderr)
        else:
            existed = subprocess.run(
                [
                    podman,
                    "inspect",
                    "--format",
                    "{{.Id}}",
                    supervisor_name,
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertNotEqual(
                existed.returncode,
                0,
                waited.stderr,
            )

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            exists = subprocess.run(
                [
                    podman,
                    "inspect",
                    "--format",
                    "{{.Id}}",
                    supervisor_name,
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if exists.returncode != 0:
                return
            time.sleep(0.1)
        self.fail("supervisor container was not removed after exit")

    def test_generated_supervisor_launch_keeps_service_running_after_supervisor_exit(
        self,
    ):
        podman = shutil.which("podman")
        image = os.environ.get(
            "CRUCIBLE_MCP_RUNTIME_IMAGE", "quay.io/crucible/controller:latest"
        )
        job_id = str(uuid.uuid4())
        supervisor_name = f"crucible-mcp-job-{job_id}"
        service_name = f"crucible-mcp-service-{uuid.uuid4()}"

        with tempfile.TemporaryDirectory() as directory:
            job_directory = Path(directory) / job_id
            job_directory.mkdir()
            outcome_path = job_directory / "supervisor-outcome.json"
            arguments = supervisor_podman_arguments(
                container_name=supervisor_name,
                job_id=job_id,
                session_id=str(uuid.uuid4()),
                job_directory=job_directory.resolve(),
                event_path=(job_directory / "events.jsonl").resolve(),
                crucible_home=Path(__file__).resolve().parents[2],
                controller_image=image,
                operation="run",
                command=[
                    "podman",
                    "run",
                    "--detach",
                    "--pull=never",
                    "--name",
                    service_name,
                    f"--cgroup-parent={MCP_SERVICE_CGROUP_PARENT}",
                    "--cgroups=no-conmon",
                    image,
                    "python3",
                    "-c",
                    "import time; time.sleep(999999)",
                ],
            )

            try:
                launched = subprocess.run(
                    [podman, *arguments],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(launched.returncode, 0, launched.stderr)

                deadline = time.monotonic() + 30
                while not outcome_path.exists() and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertTrue(
                    outcome_path.exists(), "supervisor did not write its outcome"
                )
                outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
                self.assertEqual(outcome["operation"], "run")
                self.assertEqual(outcome["exit_code"], 0)
                self._wait_for_supervisor_removal(podman, supervisor_name)

                running = subprocess.run(
                    [
                        podman,
                        "inspect",
                        "--format",
                        "{{.State.Status}}",
                        service_name,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(running.returncode, 0, running.stderr)
                self.assertEqual(running.stdout.strip(), "running")

                cgroup_path = subprocess.run(
                    [
                        podman,
                        "inspect",
                        "--format",
                        "{{.State.CgroupPath}}",
                        service_name,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(cgroup_path.returncode, 0, cgroup_path.stderr)
                self.assertIn(MCP_SERVICE_CGROUP_PARENT, cgroup_path.stdout)
            finally:
                for container_name in (service_name, supervisor_name):
                    subprocess.run(
                        [podman, "rm", "-f", container_name],
                        capture_output=True,
                        timeout=30,
                        check=False,
                    )


class TestRequestHandlerDisconnect(unittest.TestCase):
    def setUp(self):
        self.handler = object.__new__(_RequestHandler)
        self.handler.connection = Mock()
        self.handler.connection.fileno.return_value = 2048

    def test_disconnect_poll_handles_high_descriptor_hangup(self):
        poller = Mock()
        poller.poll.return_value = [(2048, select.POLLHUP)]

        with patch("crucible_mcp.host_bridge.select.poll", return_value=poller):
            self.assertTrue(self.handler._client_disconnected())

        poller.register.assert_called_once_with(self.handler.connection, select.POLLIN)
        poller.poll.assert_called_once_with(0)

    def test_poll_error_terminates_and_reaps_host_command(self):
        poller = Mock()
        poller.poll.side_effect = ValueError("descriptor exceeds select limit")
        process = Mock()
        process.communicate.side_effect = subprocess.TimeoutExpired(
            cmd=["long-running-command"], timeout=0.1
        )

        with (
            patch("crucible_mcp.host_bridge.select.poll", return_value=poller),
            patch("crucible_mcp.host_bridge.subprocess.Popen", return_value=process),
            patch.object(
                _RequestHandler,
                "_terminate_command",
                return_value=("", ""),
            ) as terminate_command,
        ):
            result = self.handler._run_host_command(
                ["long-running-command"], "/", {}, timeout=None
            )

        self.assertIsNone(result)
        poller.register.assert_called_once_with(self.handler.connection, select.POLLIN)
        terminate_command.assert_called_once_with(process)


if __name__ == "__main__":
    unittest.main()
