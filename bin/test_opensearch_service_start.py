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

    def test_start_opensearch_starts_cdm_companion(self):
        result, startup_log = self.run_start_opensearch(0)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(startup_log, "standalone\ncdm\n")

    def test_start_opensearch_does_not_start_cdm_on_failure(self):
        result, startup_log = self.run_start_opensearch(1)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(startup_log, "standalone\n")

    def test_standalone_start_does_not_start_cdm(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            startup_log = Path(temporary_directory) / "startup.log"
            shell_body = f"""
function podman_running() {{
    return 0
}}

function start_cdm_server() {{
    printf 'cdm\\n' >> "{startup_log}"
    return 0
}}

{self.extract_function("start_opensearch_without_cdm")}

start_opensearch_without_cdm
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(startup_log.exists())
