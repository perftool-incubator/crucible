import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestHttpdServiceStart(unittest.TestCase):
    def extract_function(self, function_name):
        base_source = (REPO_ROOT / "bin" / "base").read_text(encoding="utf-8")
        start = base_source.index(f"function {function_name}()")
        end = base_source.index("\n}\n", start) + 3
        return base_source[start:end]

    def run_start_httpd(self, *, initial_status=None, start_status="200", invocation, start_delay="0"):
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            status_file = temporary_path / "status"
            container_file = temporary_path / "container"
            events_file = temporary_path / "events"

            if initial_status is not None:
                status_file.write_text(f"{initial_status}\n", encoding="utf-8")
                container_file.write_text("running\n", encoding="utf-8")

            shell_body = f"""
function jq_query() {{
    echo 8080
}}

function jq_update_validated() {{
    return 0
}}

function find_available_port() {{
    echo 8080
}}

function open_firewall_port() {{
    return 0
}}

function podman_running() {{
    if [ -e "{container_file}" ]; then
        echo "...appears to be running"
        return 0
    fi
    echo "...not present"
    return 1
}}

function uuidgen() {{
    echo test-uuid
}}

function mock_podman_run() {{
    case "${{*}}" in
        *httpd\\ -DFOREGROUND*)
            printf 'start\\n' >> "{events_file}"
            sleep {start_delay}
            printf '%s\\n' "{start_status}" > "{status_file}"
            printf 'running\\n' > "{container_file}"
            return 0
            ;;
        *curl*)
            printf 'health\\n' >> "{events_file}"
            if [ -r "{status_file}" ]; then
                cat "{status_file}"
            else
                printf '000\\n'
            fi
            ;;
        *)
            echo "unexpected podman command: $*" >&2
            return 1
            ;;
    esac
}}

var_crucible="{temporary_path}"
CRUCIBLE_HOME="{temporary_path}"
CRUCIBLE_CONTROLLER_IMAGE=test-controller-image
SESSION_ID=test-session
podman_run=mock_podman_run
container_common_args=()
container_non_service_args=()
container_httpd_args=()
container_service_args=()
: > "{events_file}"

{self.extract_function("httpd_health_check")}

{self.extract_function("wait_for_httpd")}

{self.extract_function("start_httpd")}

{self.extract_function("start_httpd_unlocked")}

cd "{temporary_path}"
{invocation}
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )
            return result, result.stdout, events_file.read_text(encoding="utf-8")

    def test_cold_start_waits_for_httpd_health(self):
        result, stdout, events = self.run_start_httpd(
            invocation="start_httpd 1",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully started httpd", stdout)
        self.assertIn("httpd is online", stdout)
        self.assertEqual(events, "start\nhealth\n")

    def test_already_running_healthy_httpd_succeeds(self):
        result, stdout, events = self.run_start_httpd(
            initial_status="403",
            invocation="start_httpd 1",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already-running httpd", stdout)
        self.assertIn("httpd is online", stdout)
        self.assertEqual(events, "health\n")

    def test_already_running_unhealthy_httpd_fails(self):
        result, stdout, events = self.run_start_httpd(
            initial_status="503",
            invocation="start_httpd 1",
        )

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Running httpd failed to become healthy", stdout)
        self.assertEqual(events, "health\n")

    def test_concurrent_starts_share_readiness_barrier(self):
        result, _, events = self.run_start_httpd(
            start_delay="0.2",
            invocation="""
start_httpd 1 > first-output 2>&1 &
first_pid=$!
start_httpd 1 > second-output 2>&1 &
second_pid=$!
wait "${first_pid}"
first_rc=$?
wait "${second_pid}"
second_rc=$?
if [ "${first_rc}" -ne 0 ] || [ "${second_rc}" -ne 0 ]; then
    exit 1
fi
""",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(events.count("start\n"), 1)
        self.assertGreaterEqual(events.count("health\n"), 2)
