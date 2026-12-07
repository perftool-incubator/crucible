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

    def extract_detect_legacy_update_transition(self):
        return self.extract_function("detect_legacy_update_transition")

    def extract_restore_update_services(self):
        return self.extract_function("restore_update_services")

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
            crucible_home = Path(temporary_directory) / "crucible-home"
            bin_directory = crucible_home / "bin"
            bin_directory.mkdir(parents=True)
            update_script = bin_directory / "update"
            update_script.write_text("#!/bin/sh\nprintf 'driver-ran\\n'\n")
            update_script.chmod(0o755)

            shell_body = f"""
CRUCIBLE_HOME="{crucible_home}"

function mktemp() {{
    return 42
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

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Could not create immutable update driver", result.stdout)
            self.assertNotIn("driver-ran", result.stdout)

    def test_legacy_fallback_preserves_systemd_restore_failure(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = Path(temporary_directory) / "services"
            restart_flag = Path(temporary_directory) / "restart-image-sourcing"
            restart_flag.write_text("", encoding="utf-8")
            service_log = Path(temporary_directory) / "service-log"
            shell_body = f"""
UPDATE_RESTART_SERVICES_FILE="{state_file}"
UPDATE_RESTART_IMAGE_SOURCING_FILE="{restart_flag}"
CRUCIBLE_UPDATE_LEGACY_TRANSITION=1

function systemctl() {{
    return 1
}}

function service_control() {{
    printf '%s\\n' "${{*}}" >> "{service_log}"
    return 0
}}

function update_services_restore() {{
    return 0
}}

{self.extract_restore_update_services()}

restore_update_services
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Could not restart crucible-image-sourcing", result.stdout)
            self.assertEqual(service_log.read_text(encoding="utf-8"), "start all\n")
            self.assertTrue(restart_flag.exists())

    def test_systemd_restore_removes_flag_after_success(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = Path(temporary_directory) / "services"
            restart_flag = Path(temporary_directory) / "restart-image-sourcing"
            restart_flag.write_text("", encoding="utf-8")
            service_log = Path(temporary_directory) / "service-log"
            shell_body = f"""
UPDATE_RESTART_SERVICES_FILE="{state_file}"
UPDATE_RESTART_IMAGE_SOURCING_FILE="{restart_flag}"

function systemctl() {{
    return 0
}}

function update_services_restore() {{
    printf 'snapshot-restore\\n' >> "{service_log}"
    return 0
}}

{self.extract_restore_update_services()}

restore_update_services
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(restart_flag.exists())
            self.assertEqual(service_log.read_text(encoding="utf-8"), "snapshot-restore\n")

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

    def test_legacy_pass2_without_snapshot_marks_transition(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = Path(temporary_directory) / "services"
            driver_script = Path(temporary_directory) / "update-driver"
            shell_body = f"""
UPDATE_RESTART_SERVICES_FILE="{state_file}"
CRUCIBLE_UPDATE_DRIVER="{driver_script}"

{self.extract_detect_legacy_update_transition()}

detect_legacy_update_transition __all
printf '%s\\n' "${{CRUCIBLE_UPDATE_LEGACY_TRANSITION:-unset}}"
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout,
                "WARNING: Legacy update transition detected; running services were not snapshotted\n1\n",
            )

    def test_normal_pass2_with_snapshot_does_not_mark_transition(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = Path(temporary_directory) / "services"
            state_file.write_text("", encoding="utf-8")
            driver_script = Path(temporary_directory) / "update-driver"
            shell_body = f"""
UPDATE_RESTART_SERVICES_FILE="{state_file}"
CRUCIBLE_UPDATE_DRIVER="{driver_script}"

{self.extract_detect_legacy_update_transition()}

detect_legacy_update_transition __all
printf '%s\\n' "${{CRUCIBLE_UPDATE_LEGACY_TRANSITION:-unset}}"
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "unset\n")

    def test_legacy_fallback_restores_enabled_services(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = Path(temporary_directory) / "services"
            service_log = Path(temporary_directory) / "service-log"
            shell_body = f"""
UPDATE_RESTART_SERVICES_FILE="{state_file}"
CRUCIBLE_UPDATE_LEGACY_TRANSITION=1

function service_control() {{
    printf '%s\\n' "${{*}}" >> "{service_log}"
    return 0
}}

function update_services_restore() {{
    printf 'snapshot-restore\\n' >> "{service_log}"
    return 0
}}

{self.extract_restore_update_services()}

restore_update_services
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Restoring the enabled Crucible service set", result.stdout)
            self.assertEqual(service_log.read_text(encoding="utf-8"), "start all\n")

    def test_legacy_fallback_failure_reports_recovery(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = Path(temporary_directory) / "services"
            service_log = Path(temporary_directory) / "service-log"
            shell_body = f"""
UPDATE_RESTART_SERVICES_FILE="{state_file}"
CRUCIBLE_UPDATE_LEGACY_TRANSITION=1

function service_control() {{
    printf '%s\\n' "${{*}}" >> "{service_log}"
    return 1
}}

function update_services_restore() {{
    printf 'snapshot-restore\\n' >> "{service_log}"
    return 0
}}

{self.extract_restore_update_services()}

restore_update_services
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Could not restore enabled Crucible services", result.stdout)
            self.assertIn("run 'crucible start all'", result.stdout)
            self.assertEqual(service_log.read_text(encoding="utf-8"), "start all\n")

    def test_simulated_legacy_updater_transition_restores_services(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_file = Path(temporary_directory) / "services"
            driver_script = Path(temporary_directory) / "update-driver"
            service_log = Path(temporary_directory) / "service-log"
            shell_body = f"""
UPDATE_RESTART_SERVICES_FILE="{state_file}"
CRUCIBLE_UPDATE_DRIVER="{driver_script}"

function service_control() {{
    printf '%s\\n' "${{*}}" >> "{service_log}"
    return 0
}}

function update_services_restore() {{
    printf 'snapshot-restore\\n' >> "{service_log}"
    return 0
}}

{self.extract_detect_legacy_update_transition()}
{self.extract_restore_update_services()}

# Simulate the old updater stopping services before the repository rewrite.
service_control stop all
detect_legacy_update_transition __all
restore_update_services
"""
            result = subprocess.run(
                ["bash", "-c", shell_body],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                service_log.read_text(encoding="utf-8"),
                "stop all\nstart all\n",
            )


if __name__ == "__main__":
    unittest.main()
