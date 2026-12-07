import os
import stat
import subprocess
import tempfile
import unittest


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestUpdateServiceState(unittest.TestCase):
    def run_helper(self, body, environment=None):
        env = os.environ.copy()
        env.update(environment or {})
        return subprocess.run(
            ["bash", "-c", body],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            capture_output=True,
        )

    def save_body(self, write_failure=False):
        body = """
function podman_wrapper() {
    case "${1}" in
        ps)
            if [ -n "${PODMAN_PS_FAIL}" ]; then
                return 1
            fi
            printf '%s\\n' "${RUNNING_CONTAINERS}"
            ;;
        stop|rm) printf '%s\\n' "${1}" >> "${MUTATION_LOG}" ;;
        *) return 0 ;;
    esac
}
podman_ps="podman_wrapper ps"

function podman_running() {
    podman_wrapper stop "${1}"
    podman_wrapper rm "${1}"
    return 1
}

function get_image_sourcing_arches() {
    printf '%s\\n' x86_64 aarch64
}

source bin/_update-service-state
"""
        if write_failure:
            body += """
function mktemp() {
    local temporary_file="${1}.readonly"
    : > "${temporary_file}"
    chmod 444 "${temporary_file}"
    printf '%s\\n' "${temporary_file}"
}
"""
        body += 'update_services_save "${STATE}"\n'
        return body

    def restore_body(self):
        return """
function start_opensearch_without_cdm() {
    printf 'standalone opensearch\\n' >> "${SERVICE_LOG}"
}

function service_control() {
    printf '%s\\n' "${*}" >> "${SERVICE_LOG}"
    case "${2}" in
        httpd) return 1 ;;
        *) return 0 ;;
    esac
}

source bin/_update-service-state
update_services_restore "${STATE}"
"""

    def test_save_records_only_running_services_in_canonical_order(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            mutation_log = os.path.join(temporary_directory, "mutation-log")
            result = self.run_helper(
                self.save_body(),
                {
                    "STATE": state_file,
                    "RUNNING_CONTAINERS": "\n".join(
                        ["crucible-mcp-server", "crucible-httpd"]
                    ),
                    "MUTATION_LOG": mutation_log,
                },
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(state_file) as state:
                self.assertEqual(state.read(), "httpd\nmcp-server\n")
            self.assertEqual(stat.S_IMODE(os.stat(state_file).st_mode), 0o600)

    def test_save_detects_any_configured_image_sourcing_architecture(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            mutation_log = os.path.join(temporary_directory, "mutation-log")
            result = self.run_helper(
                self.save_body(),
                {
                    "STATE": state_file,
                    "RUNNING_CONTAINERS": "crucible-image-sourcing-aarch64",
                    "MUTATION_LOG": mutation_log,
                },
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(state_file) as state:
                self.assertEqual(state.read(), "image-sourcing\n")

    def test_save_detects_legacy_image_sourcing_container(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            mutation_log = os.path.join(temporary_directory, "mutation-log")
            result = self.run_helper(
                self.save_body(),
                {
                    "STATE": state_file,
                    "RUNNING_CONTAINERS": "crucible-image-sourcing",
                    "MUTATION_LOG": mutation_log,
                },
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(state_file) as state:
                self.assertEqual(state.read(), "image-sourcing\n")

    def test_save_preserves_pending_services_from_interrupted_update(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            mutation_log = os.path.join(temporary_directory, "mutation-log")
            with open(state_file, "w") as state:
                state.write("mcp-server\n")

            result = self.run_helper(
                self.save_body(),
                {
                    "STATE": state_file,
                    "RUNNING_CONTAINERS": "crucible-httpd",
                    "MUTATION_LOG": mutation_log,
                },
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(state_file) as state:
                self.assertEqual(state.read(), "httpd\nmcp-server\n")

    def test_save_rejects_invalid_pending_service(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            mutation_log = os.path.join(temporary_directory, "mutation-log")
            original_contents = "not-a-service\n"
            with open(state_file, "w") as state:
                state.write(original_contents)

            result = self.run_helper(
                self.save_body(),
                {
                    "STATE": state_file,
                    "RUNNING_CONTAINERS": "",
                    "MUTATION_LOG": mutation_log,
                },
            )

            self.assertNotEqual(result.returncode, 0)
            with open(state_file) as state:
                self.assertEqual(state.read(), original_contents)

    def test_save_uses_read_only_running_check(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            mutation_log = os.path.join(temporary_directory, "mutation-log")
            result = self.run_helper(
                self.save_body(),
                {
                    "STATE": state_file,
                    "RUNNING_CONTAINERS": "",
                    "MUTATION_LOG": mutation_log,
                },
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(os.path.exists(mutation_log))

    def test_save_aborts_when_snapshot_write_fails(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            mutation_log = os.path.join(temporary_directory, "mutation-log")
            result = self.run_helper(
                self.save_body(write_failure=True),
                {
                    "STATE": state_file,
                    "RUNNING_CONTAINERS": "crucible-mcp-server",
                    "MUTATION_LOG": mutation_log,
                },
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Could not write update service state", result.stdout)
            self.assertFalse(os.path.exists(state_file))
            self.assertEqual(os.listdir(temporary_directory), [])

    def test_save_aborts_when_podman_status_query_fails(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            mutation_log = os.path.join(temporary_directory, "mutation-log")
            result = self.run_helper(
                self.save_body(),
                {
                    "STATE": state_file,
                    "RUNNING_CONTAINERS": "crucible-mcp-server",
                    "MUTATION_LOG": mutation_log,
                    "PODMAN_PS_FAIL": "yes",
                },
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Could not determine whether", result.stdout)
            self.assertIn("Could not snapshot running Crucible services", result.stdout)
            self.assertFalse(os.path.exists(state_file))

    def test_image_sourcing_podman_query_failure_propagates(self):
        body = """
function podman_wrapper() {
    return 1
}
podman_ps="podman_wrapper ps"

function get_image_sourcing_arches() {
    printf '%s\\n' x86_64
}

source bin/_update-service-state
update_service_running image-sourcing
"""
        result = self.run_helper(body)

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Could not determine whether", result.stdout)

    def test_restore_continues_after_failure_and_retains_state(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            service_log = os.path.join(temporary_directory, "service-log")
            with open(state_file, "w") as state:
                state.write("mcp-server\nhttpd\n")

            result = self.run_helper(
                self.restore_body(),
                {"STATE": state_file, "SERVICE_LOG": service_log},
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Failed to restart httpd after update", result.stdout)
            self.assertIn("Run 'crucible start httpd'", result.stdout)
            self.assertIn("Update service state retained", result.stdout)
            with open(service_log) as log:
                self.assertEqual(log.read(), "start httpd\nstart mcp-server\n")
            with open(state_file) as state:
                self.assertEqual(state.read(), "mcp-server\nhttpd\n")

    def test_restore_removes_state_after_success(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            service_log = os.path.join(temporary_directory, "service-log")
            with open(state_file, "w") as state:
                state.write("mcp-server\n")

            result = self.run_helper(
                self.restore_body(),
                {"STATE": state_file, "SERVICE_LOG": service_log},
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(service_log) as log:
                self.assertEqual(log.read(), "start mcp-server\n")
            self.assertFalse(os.path.exists(state_file))

    def test_restore_rejects_unknown_service_without_starting_services(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            service_log = os.path.join(temporary_directory, "service-log")
            with open(state_file, "w") as state:
                state.write("not-a-service\n")

            result = self.run_helper(
                self.restore_body(),
                {"STATE": state_file, "SERVICE_LOG": service_log},
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(os.path.exists(service_log))
            self.assertTrue(os.path.exists(state_file))

    def test_restore_opensearch_without_cdm(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            service_log = os.path.join(temporary_directory, "service-log")
            with open(state_file, "w") as state:
                state.write("opensearch\n")

            result = self.run_helper(
                self.restore_body(),
                {"STATE": state_file, "SERVICE_LOG": service_log},
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(service_log) as log:
                self.assertEqual(log.read(), "standalone opensearch\n")
            self.assertFalse(os.path.exists(state_file))

    def test_restore_opensearch_and_cdm_server_in_canonical_order(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = os.path.join(temporary_directory, "services")
            service_log = os.path.join(temporary_directory, "service-log")
            with open(state_file, "w") as state:
                state.write("cdm-server\nopensearch\n")

            result = self.run_helper(
                self.restore_body(),
                {"STATE": state_file, "SERVICE_LOG": service_log},
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(service_log) as log:
                self.assertEqual(
                    log.read(),
                    "standalone opensearch\nstart cdm-server\n",
                )
            self.assertFalse(os.path.exists(state_file))


if __name__ == "__main__":
    unittest.main()
