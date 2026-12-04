import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCdmServerHealthCheck(unittest.TestCase):
    def extract_function(self, function_name):
        base_source = (REPO_ROOT / "bin" / "base").read_text(encoding="utf-8")
        start = base_source.index(f"function {function_name}()")
        end = base_source.index("\n}\n", start) + 3
        return base_source[start:end]

    def extract_cdm_server_health_check(self):
        return self.extract_function("cdm_server_health_check")

    def extract_wait_for_cdm_server(self):
        return self.extract_function("wait_for_cdm_server")

    def test_health_check_uses_valid_curl_arguments(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            podman_log = Path(temporary_directory) / "podman.log"
            shell_body = f"""
SESSION_ID=test
CRUCIBLE_CONTROLLER_IMAGE=controller-image
container_common_args=()
container_non_service_args=()
podman_run=podman_run_mock

function podman_run_mock() {{
    printf '%s\\n' "${{*}}" > "{podman_log}"
    printf '%s\\n' '{{"status":"OK"}}'
}}

function uuidgen() {{
    printf '%s\\n' test
}}

{self.extract_cdm_server_health_check()}

cdm_server_health_check 1234
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            podman_arguments = podman_log.read_text(encoding="utf-8")
            self.assertIn("--stderr - --max-time 5", podman_arguments)
            self.assertNotIn("--stderr --max-time", podman_arguments)

    def test_health_check_accepts_caller_provided_timeout(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            podman_log = Path(temporary_directory) / "podman.log"
            shell_body = f"""
SESSION_ID=test
CRUCIBLE_CONTROLLER_IMAGE=controller-image
container_common_args=()
container_non_service_args=()
podman_run=podman_run_mock

function podman_run_mock() {{
    printf '%s\\n' "${{*}}" > "{podman_log}"
    printf '%s\\n' '{{"status":"OK"}}'
}}

function uuidgen() {{
    printf '%s\\n' test
}}

{self.extract_cdm_server_health_check()}

cdm_server_health_check 1234 3
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--stderr - --max-time 3", podman_log.read_text(encoding="utf-8"))

    def test_wait_loop_enforces_wall_clock_deadline(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            timeout_log = Path(temporary_directory) / "timeouts.log"
            shell_body = f"""
function cdm_server_health_check() {{
    printf '%s\\n' "${{2}}" >> "{timeout_log}"
    return 1
}}

function sleep() {{
    SECONDS=$((SECONDS + 6))
}}

{self.extract_wait_for_cdm_server()}

SECONDS=0
wait_for_cdm_server 1234 10
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(
                timeout_log.read_text(encoding="utf-8").splitlines(),
                ["5", "4"],
            )


if __name__ == "__main__":
    unittest.main()
