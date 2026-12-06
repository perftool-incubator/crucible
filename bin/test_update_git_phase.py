import os
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestUpdateGitPhase(unittest.TestCase):
    def extract_function(self, function_name):
        update_source = (REPO_ROOT / "bin" / "update").read_text(encoding="utf-8")
        start = update_source.index(f"function {function_name}()")
        end = update_source.index("\n}\n", start) + 3
        return update_source[start:end]

    def extract_update_crucible_repository(self):
        return self.extract_function("update_crucible_repository")

    def extract_start_immutable_update_driver(self):
        return self.extract_function("start_immutable_update_driver")

    def extract_run_crucible_update_pass2(self):
        return self.extract_function("run_crucible_update_pass2")

    def run_git_phase(self, update_git_exit_status, temporary_directory):
        crucible_home = Path(temporary_directory) / "crucible-home"
        bin_directory = crucible_home / "bin"
        bin_directory.mkdir(parents=True)
        update_git = bin_directory / "_update-git"
        update_git.write_text(f"#!/bin/sh\nexit {update_git_exit_status}\n")
        update_git.chmod(0o755)

        temporary_script = Path(temporary_directory) / "update-git-copy"
        restore_marker = Path(temporary_directory) / "restore-marker"
        shell_body = f"""
CRUCIBLE_HOME="{crucible_home}"
TMP_SCRIPT="{temporary_script}"

function restore_update_services() {{
    printf 'restored\\n' > "{restore_marker}"
    return 0
}}

function mktemp() {{
    printf '%s\\n' "${{TMP_SCRIPT}}"
}}

{self.extract_update_crucible_repository()}

update_crucible_repository all
"""
        result = subprocess.run(
            ["bash", "-c", shell_body],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
        )

        return result, restore_marker, temporary_script

    def test_git_phase_failure_restores_services(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            result, restore_marker, temporary_script = self.run_git_phase(
                1, temporary_directory
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(restore_marker.exists())
            self.assertFalse(temporary_script.exists())

    def test_git_phase_success_does_not_restore_services(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            result, restore_marker, temporary_script = self.run_git_phase(
                0, temporary_directory
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(restore_marker.exists())
            self.assertFalse(temporary_script.exists())

    def test_immutable_driver_copies_and_executes_update(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            crucible_home = Path(temporary_directory) / "crucible-home"
            bin_directory = crucible_home / "bin"
            bin_directory.mkdir(parents=True)
            update_script = bin_directory / "update"
            update_script.write_text("#!/bin/sh\nprintf 'driver-ran\\n'\n")
            update_script.chmod(0o755)

            driver_script = Path(temporary_directory) / "update-driver"
            shell_body = f"""
CRUCIBLE_HOME="{crucible_home}"
TMP_DRIVER="{driver_script}"

function mktemp() {{
    printf '%s\\n' "${{TMP_DRIVER}}"
}}

{self.extract_start_immutable_update_driver()}

start_immutable_update_driver help
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "driver-ran\n")

    def test_immutable_driver_bootstrap_failure_aborts_update(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            failing_bin_directory = Path(temporary_directory) / "failing-bin"
            failing_mktemp = failing_bin_directory / "mktemp"
            failing_bin_directory.mkdir()
            failing_mktemp.write_text("#!/bin/sh\nexit 42\n")
            failing_mktemp.chmod(0o755)

            environment = os.environ.copy()
            environment["CRUCIBLE_HOME"] = str(REPO_ROOT)
            environment["PATH"] = f"{failing_bin_directory}{os.pathsep}{environment['PATH']}"
            result = subprocess.run(
                [REPO_ROOT / "bin" / "update", "help"],
                cwd=REPO_ROOT,
                env=environment,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Could not create immutable update driver", result.stdout)
            self.assertNotIn("Usage:", result.stdout)

    def test_pass2_executes_immutable_driver(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            driver_script = Path(temporary_directory) / "update-driver"
            driver_script.write_text("#!/bin/sh\nprintf 'pass2:%s\\n' \"$1\"\n")
            driver_script.chmod(0o755)

            shell_body = f"""
CRUCIBLE_UPDATE_DRIVER="{driver_script}"

{self.extract_run_crucible_update_pass2()}

run_crucible_update_pass2 all
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "pass2:__all\n")

    def test_git_phase_can_rewrite_update_and_pass2_still_runs(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            crucible_home = Path(temporary_directory) / "crucible-home"
            bin_directory = crucible_home / "bin"
            bin_directory.mkdir(parents=True)
            update_git = bin_directory / "_update-git"
            update_git.write_text(
                "#!/bin/sh\n"
                "printf '#!/bin/sh\\nexit 99\\n' > "
                "\"${CRUCIBLE_HOME}/bin/update\"\n"
                "exit 0\n"
            )
            update_git.chmod(0o755)

            driver_script = Path(temporary_directory) / "update-driver"
            driver_script.write_text("#!/bin/sh\nprintf 'pass2-ran\\n'\n")
            driver_script.chmod(0o755)

            temporary_script = Path(temporary_directory) / "update-git-copy"
            restore_marker = Path(temporary_directory) / "restore-marker"
            shell_body = f"""
CRUCIBLE_HOME="{crucible_home}"
export CRUCIBLE_HOME
CRUCIBLE_UPDATE_DRIVER="{driver_script}"
TMP_SCRIPT="{temporary_script}"

function restore_update_services() {{
    printf 'restored\\n' > "{restore_marker}"
    return 0
}}

function mktemp() {{
    printf '%s\\n' "${{TMP_SCRIPT}}"
}}

{self.extract_update_crucible_repository()}
{self.extract_run_crucible_update_pass2()}

update_crucible_repository all
run_crucible_update_pass2 all
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "pass2-ran\n")
            self.assertEqual(
                (bin_directory / "update").read_text(encoding="utf-8"),
                "#!/bin/sh\nexit 99\n",
            )


if __name__ == "__main__":
    unittest.main()
