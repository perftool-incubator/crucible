import unittest

from crucible_mcp.host import (
    DEFAULT_HOST_BRIDGE_SOCKET,
    host_bridge_command,
    host_bridge_environment,
    host_context_command,
    host_context_environment,
)


class TestHostContext(unittest.TestCase):
    def test_command_enters_host_container_namespaces_and_requested_directory(self):
        command = host_context_command(
            ["/opt/crucible/bin/crucible", "run", "/var/lib/crucible/run-file.json"],
            "/opt/crucible",
        )

        self.assertEqual(
            command,
            [
                "nsenter",
                "--mount=/proc/1/ns/mnt",
                "--cgroup=/proc/1/ns/cgroup",
                "--net=/proc/1/ns/net",
                "--root=/proc/1/root",
                "--wdns=/opt/crucible",
                "--",
                "/opt/crucible/bin/crucible",
                "run",
                "/var/lib/crucible/run-file.json",
            ],
        )

    def test_command_can_use_a_bind_mounted_host_proc_tree(self):
        command = host_context_command(
            ["/opt/crucible/bin/crucible", "run", "/var/lib/crucible/run-file.json"],
            "/opt/crucible",
            host_proc_root="/hostproc",
        )

        self.assertEqual(
            command,
            [
                "nsenter",
                "--mount=/hostproc/1/ns/mnt",
                "--cgroup=/hostproc/1/ns/cgroup",
                "--net=/hostproc/1/ns/net",
                "--root=/hostproc/1/root",
                "--wdns=/opt/crucible",
                "--",
                "/opt/crucible/bin/crucible",
                "run",
                "/var/lib/crucible/run-file.json",
            ],
        )

    def test_environment_uses_host_podman_but_can_preserve_job_correlation(self):
        source = {
            "CONTAINER_HOST": "unix:///container/podman.sock",
            "CONTAINERS_STORAGE_CONF": "/container/storage.conf",
            "PYTHONPATH": "/opt/crucible/mcp",
            "SESSION_ID": "stale-session",
            "CRUCIBLE_MCP_SESSION_ID": "job-session",
            "CRUCIBLE_MCP_EVENT_FILE": "/var/lib/crucible/events.jsonl",
            "CRUCIBLE_MCP_HOST_SERVICE_STARTS": "true",
            "PATH": "/usr/bin:/bin:/opt/custom/bin",
        }

        result = host_context_environment(source, preserve_mcp_session=True)

        self.assertNotIn("CONTAINER_HOST", result)
        self.assertNotIn("CONTAINERS_STORAGE_CONF", result)
        self.assertNotIn("PYTHONPATH", result)
        self.assertNotIn("SESSION_ID", result)
        self.assertEqual(result["CRUCIBLE_MCP_SESSION_ID"], "job-session")
        self.assertEqual(
            result["CRUCIBLE_MCP_EVENT_FILE"], "/var/lib/crucible/events.jsonl"
        )
        self.assertNotIn("CRUCIBLE_MCP_HOST_SERVICE_STARTS", result)
        self.assertEqual(
            result["PATH"],
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/opt/custom/bin",
        )

    def test_host_bridge_command_uses_the_private_socket_client(self):
        command = host_bridge_command(
            ["podman", "wait", "crucible-mcp-job-123"],
            "/var/lib/crucible/mcp/bridge.sock",
            "/",
        )
        self.assertEqual(
            command,
            [
                __import__("sys").executable,
                "-m",
                "crucible_mcp.host_bridge_client",
                "--socket",
                "/var/lib/crucible/mcp/bridge.sock",
                "--working-directory",
                "/",
                "--",
                "podman",
                "wait",
                "crucible-mcp-job-123",
            ],
        )

    def test_bridge_client_environment_contains_only_required_context(self):
        environment = host_bridge_environment(
            {
                "PATH": "/usr/bin",
                "CONTAINER_HOST": "unix:///container.sock",
                "CRUCIBLE_MCP_SESSION_ID": "session-id",
                "CRUCIBLE_MCP_EVENT_FILE": "/var/lib/crucible/events.jsonl",
            },
            "/opt/crucible",
        )
        self.assertEqual(
            environment,
            {
                "CRUCIBLE_MCP_SESSION_ID": "session-id",
                "CRUCIBLE_MCP_EVENT_FILE": "/var/lib/crucible/events.jsonl",
                "PYTHONPATH": "/opt/crucible/mcp",
            },
        )


if __name__ == "__main__":
    unittest.main()
