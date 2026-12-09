import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCdmServerServiceStart(unittest.TestCase):
    def extract_function(self, function_name):
        base_source = (REPO_ROOT / "bin" / "base").read_text(encoding="utf-8")
        start = base_source.index(f"function {function_name}()")
        end = base_source.index("\n}\n", start) + 3
        return base_source[start:end]

    def run_start_cdm_server(self, *, initial_status=None, invocation, start_delay="0"):
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            health_file = temporary_path / "health"
            container_file = temporary_path / "container"
            events_file = temporary_path / "events"

            if initial_status is not None:
                health_file.write_text(f"{initial_status}\n", encoding="utf-8")
                container_file.write_text("running\n", encoding="utf-8")

            shell_body = f"""
function jq_query() {{
    echo 1234
}}

function jq_update_validated() {{
    return 0
}}

function find_available_port() {{
    echo 1234
}}

function run_manage_opensearch() {{
    echo --host localhost
}}

function open_firewall_port() {{
    return 0
}}

function close_firewall_port() {{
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
        *start-server.sh*)
            printf 'start\\n' >> "{events_file}"
            sleep {start_delay}
            printf 'ready\\n' > "{health_file}"
            printf 'running\\n' > "{container_file}"
            return 0
            ;;
        */health*)
            printf 'health\\n' >> "{events_file}"
            if [ -r "{health_file}" ] && [ "$(cat "{health_file}")" = "ready" ]; then
                printf '%s\\n' '{{"status":"OK"}}'
            else
                printf '%s\\n' '{{"status":"unhealthy"}}'
            fi
            ;;
        *)
            echo "unexpected podman command: $*" >&2
            return 1
            ;;
    esac
}}

function mock_podman_stop() {{
    printf 'stop\\n' >> "{events_file}"
    rm -f "{container_file}" "{health_file}"
    return 0
}}

var_crucible="{temporary_path}"
CRUCIBLE_HOME="{temporary_path}"
CRUCIBLE_CONTROLLER_IMAGE=test-controller-image
SESSION_ID=test-session
podman_run=mock_podman_run
podman_stop=mock_podman_stop
container_common_args=()
container_non_service_args=()
container_cdm_server_args=()
container_service_args=()
: > "{events_file}"

{self.extract_function("cdm_server_health_check")}

{self.extract_function("wait_for_cdm_server")}

{self.extract_function("start_cdm_server")}

{self.extract_function("start_cdm_server_unlocked")}

{self.extract_function("stop_cdm_server")}

{self.extract_function("stop_cdm_server_unlocked")}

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

    def test_cold_start_waits_for_cdm_health(self):
        result, stdout, events = self.run_start_cdm_server(
            invocation="start_cdm_server",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully started CDM server", stdout)
        self.assertEqual(events, "start\nhealth\n")

    def test_already_running_healthy_cdm_server_succeeds(self):
        result, stdout, events = self.run_start_cdm_server(
            initial_status="ready",
            invocation="start_cdm_server",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("appears to be running", stdout)
        self.assertEqual(events, "health\n")

    def test_already_running_unhealthy_cdm_server_restarts(self):
        result, stdout, events = self.run_start_cdm_server(
            initial_status="unhealthy",
            invocation="start_cdm_server",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("appears to be running but unhealthy; restarting", stdout)
        self.assertEqual(events, "health\nstop\nstart\nhealth\n")

    def test_concurrent_starts_share_lifecycle_lock(self):
        result, _, events = self.run_start_cdm_server(
            start_delay="0.2",
            invocation="""
start_cdm_server > first-output 2>&1 &
first_pid=$!
start_cdm_server > second-output 2>&1 &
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
