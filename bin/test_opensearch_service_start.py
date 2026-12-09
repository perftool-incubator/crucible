import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestOpenSearchServiceStart(unittest.TestCase):
    def extract_function(self, function_name):
        base_source = (REPO_ROOT / "bin" / "base").read_text(encoding="utf-8")
        start = base_source.index(f"function {function_name}()")
        end = base_source.index("\n}\n", start) + 3
        return base_source[start:end]

    def run_start_opensearch(self, standalone_result):
        with tempfile.TemporaryDirectory() as temporary_directory:
            startup_log = Path(temporary_directory) / "startup.log"
            shell_body = f"""
function start_opensearch_without_cdm() {{
    printf 'standalone\\n' >> "{startup_log}"
    return {standalone_result}
}}

function start_cdm_server() {{
    printf 'cdm\\n' >> "{startup_log}"
    return 0
}}

{self.extract_function("start_opensearch")}

start_opensearch
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )
            return result, startup_log.read_text(encoding="utf-8")

    def run_standalone_start(self, *, initial_status=None, start_status="yellow", invocation, start_delay="0"):
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            health_file = temporary_path / "health"
            container_file = temporary_path / "container"
            events_file = temporary_path / "events"
            startup_log = temporary_path / "startup.log"

            if initial_status is not None:
                health_file.write_text(f"{initial_status}\n", encoding="utf-8")
                container_file.write_text("running\n", encoding="utf-8")

            shell_body = f"""
function podman_running() {{
    if [ -e "{container_file}" ]; then
        echo "...appears to be running"
        return 0
    fi
    echo "...not present"
    return 1
}}

function open_firewall_port() {{
    return 0
}}

function uuidgen() {{
    echo test-uuid
}}

function mock_podman_run() {{
    case "${{*}}" in
        *start-opensearch.sh*)
            printf 'start\\n' >> "{events_file}"
            sleep {start_delay}
            printf '%s\\n' "{start_status}" > "{health_file}"
            printf 'running\\n' > "{container_file}"
            return 0
            ;;
        *_cluster/health*)
            printf 'health\\n' >> "{events_file}"
            if [ -r "{health_file}" ]; then
                cat "{health_file}"
            else
                printf 'Connection refused\\n'
                return 1
            fi
            ;;
        *)
            echo "unexpected podman command: $*" >&2
            return 1
            ;;
    esac
}}

var_crucible="{temporary_path}"
opensearch_dir="${{var_crucible}}/opensearch"
CRUCIBLE_HOME="{temporary_path}"
CRUCIBLE_CONTROLLER_IMAGE=test-controller-image
SESSION_ID=test-session
podman_run=mock_podman_run
container_common_args=()
container_non_service_args=()
container_opensearch_args=()
container_service_args=()
: > "{events_file}"

{self.extract_function("opensearch_health_check")}

{self.extract_function("wait_for_opensearch")}

{self.extract_function("start_opensearch_without_cdm")}

cd "{temporary_path}"
{invocation}
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )
            return result, result.stdout, events_file.read_text(encoding="utf-8"), startup_log

    def test_start_opensearch_starts_cdm_companion(self):
        result, startup_log = self.run_start_opensearch(0)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(startup_log, "standalone\ncdm\n")

    def test_start_opensearch_does_not_start_cdm_on_failure(self):
        result, startup_log = self.run_start_opensearch(1)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(startup_log, "standalone\n")

    def test_standalone_start_does_not_start_cdm(self):
        result, stdout, events, startup_log = self.run_standalone_start(
            initial_status="green",
            invocation="start_opensearch_without_cdm 1",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OpenSearch is ready", stdout)
        self.assertEqual(events, "health\n")
        self.assertFalse(startup_log.exists())

    def test_cold_start_waits_for_opensearch_health(self):
        result, stdout, events, _ = self.run_standalone_start(
            invocation="start_opensearch_without_cdm 1",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully started OpenSearch", stdout)
        self.assertIn("OpenSearch is online", stdout)
        self.assertEqual(events, "start\nhealth\n")

    def test_unhealthy_running_opensearch_fails(self):
        result, stdout, events, _ = self.run_standalone_start(
            initial_status="red",
            invocation="start_opensearch_without_cdm 1",
        )

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Running OpenSearch failed to become healthy", stdout)
        self.assertIn("crucible stop opensearch && crucible start opensearch", stdout)
        self.assertEqual(events, "health\n")

    def test_concurrent_starts_share_readiness_barrier(self):
        result, _, events, _ = self.run_standalone_start(
            start_delay="0.2",
            invocation="""
start_opensearch_without_cdm 1 > first-output 2>&1 &
first_pid=$!
start_opensearch_without_cdm 1 > second-output 2>&1 &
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
