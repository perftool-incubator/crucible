import json
import sqlite3
import tempfile
import time
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from crucible_mcp.jobs import (
    MAX_LIVE_PLAN_HANDLES,
    MAX_PENDING_INDEXED_QUERY_OBSERVATIONS,
    JobConflictError,
    JobError,
    JobStore,
    PlanHandleCapacityError,
    PlanHandleExpiredError,
)
from crucible_mcp.models import IndexedQueryStatus, JobState, ResultStatus


class TestJobStore(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.directory.name) / "mcp" / "jobs.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_close_waits_for_an_active_worker_and_is_idempotent(self):
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()
        original_transaction = self.store._transaction

        @contextmanager
        def blocking_transaction():
            with original_transaction() as connection:
                entered.set()
                self.assertTrue(release.wait(timeout=5))
                yield connection

        worker = threading.Thread(
            target=self.store.cleanup_pending_indexed_query_observations,
            daemon=True,
        )

        def close_store():
            self.store.close()
            closed.set()

        with patch.object(self.store, "_transaction", blocking_transaction):
            worker.start()
            self.assertTrue(entered.wait(timeout=2))

            closer = threading.Thread(target=close_store, daemon=True)
            closer.start()
            self.assertFalse(
                closed.wait(timeout=0.2),
                "job-store close raced an in-flight SQLite worker",
            )
            release.set()
            self.assertTrue(closed.wait(timeout=2))
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertFalse(closer.is_alive())

        with self.assertRaises(JobError) as raised:
            self.store.create_or_get("closed-store", {"run": True})
        self.assertEqual(str(raised.exception), "MCP job store is closed")
        self.store.close()

    def test_idempotent_submission_returns_existing_job(self):
        request = {"inline_json": {"benchmarks": [{"name": "sleep"}]}}
        first, created = self.store.create_or_get("request-1", request)
        second, duplicate = self.store.create_or_get("request-1", request)

        self.assertTrue(created)
        self.assertFalse(duplicate)
        self.assertEqual(first.mcp_job_id, second.mcp_job_id)
        self.assertEqual(first.state, JobState.QUEUED)

    def test_reusing_key_for_different_request_is_rejected(self):
        self.store.create_or_get("request-1", {"run": 1})
        with self.assertRaises(JobConflictError):
            self.store.create_or_get("request-1", {"run": 2})

    def test_transition_persists_identifiers_and_result_status(self):
        job, _ = self.store.create_or_get("request-1", {"run": 1})
        updated = self.store.transition(
            job.mcp_job_id,
            JobState.STARTING,
            logger_session_id="logger-1",
            run_directory="/var/lib/crucible/run/job-1",
        )
        updated = self.store.transition(
            job.mcp_job_id,
            JobState.RUNNING,
            runner_pid=123,
        )
        updated = self.store.transition(
            job.mcp_job_id,
            JobState.POSTPROCESSING,
        )
        updated = self.store.transition(
            job.mcp_job_id,
            JobState.INDEXING,
            rickshaw_run_id="rickshaw-1",
            result_status=ResultStatus.PENDING.value,
        )
        updated = self.store.transition(
            job.mcp_job_id,
            JobState.COMPLETED,
            cdm_run_id="cdm-1",
            result_status=ResultStatus.AVAILABLE.value,
            exit_code=0,
        )

        self.assertEqual(updated.logger_session_id, "logger-1")
        self.assertEqual(updated.rickshaw_run_id, "rickshaw-1")
        self.assertEqual(updated.cdm_run_id, "cdm-1")
        self.assertEqual(updated.result_status, ResultStatus.AVAILABLE)

    def test_indexed_query_status_is_persisted_separately(self):
        job, _ = self.store.create_or_get("request-indexed", {"run": 1})
        self.assertEqual(job.indexed_query_status, IndexedQueryStatus.NOT_CHECKED)
        self.assertIsNone(job.indexed_query_checked_at)
        self.store.transition(
            job.mcp_job_id,
            JobState.STARTING,
            cdm_run_id="cdm-1",
            result_status=ResultStatus.AVAILABLE.value,
        )

        updated_count = self.store.update_indexed_query_status(
            "cdm-1", IndexedQueryStatus.READY
        )
        database_path = self.store.database_path
        self.store.close()
        self.store = JobStore(database_path)
        updated = self.store.get(job.mcp_job_id)

        self.assertEqual(updated_count, 1)
        self.assertEqual(updated.result_status, ResultStatus.AVAILABLE)
        self.assertEqual(updated.indexed_query_status, IndexedQueryStatus.READY)
        self.assertIsNotNone(updated.indexed_query_checked_at)

    def test_indexed_query_observation_is_applied_after_cdm_id_backfill(self):
        job, _ = self.store.create_or_get("request-indexed-before-id", {"run": 1})
        self.store.transition(job.mcp_job_id, JobState.STARTING)

        updated_count = self.store.update_indexed_query_status(
            "cdm-late", IndexedQueryStatus.READY
        )
        self.assertEqual(updated_count, 0)
        self.assertEqual(
            self.store.get(job.mcp_job_id).indexed_query_status,
            IndexedQueryStatus.NOT_CHECKED,
        )

        updated = self.store.transition(
            job.mcp_job_id,
            JobState.STARTING,
            cdm_run_id="cdm-late",
        )

        self.assertEqual(updated.indexed_query_status, IndexedQueryStatus.READY)
        self.assertIsNotNone(updated.indexed_query_checked_at)
        pending = self.store._connection.execute(
            "SELECT cdm_run_id FROM pending_indexed_query_observations"
        ).fetchall()
        self.assertEqual(pending, [])

    def test_pending_indexed_query_observations_are_bounded_by_oldest_first(self):
        job, _ = self.store.create_or_get("request-indexed-cap", {"run": 1})
        self.store.transition(job.mcp_job_id, JobState.STARTING)

        with patch("crucible_mcp.jobs.MAX_PENDING_INDEXED_QUERY_OBSERVATIONS", 3):
            for run_id in ("cdm-001", "cdm-002", "cdm-003"):
                self.store.update_indexed_query_status(
                    run_id, IndexedQueryStatus.READY
                )

            base = datetime.now(timezone.utc) - timedelta(minutes=3)
            for offset, run_id in enumerate(("cdm-001", "cdm-002", "cdm-003")):
                checked_at = (base + timedelta(minutes=offset)).isoformat(
                    timespec="seconds"
                )
                self.store._connection.execute(
                    "UPDATE pending_indexed_query_observations SET checked_at = ? "
                    "WHERE cdm_run_id = ?",
                    (checked_at, run_id),
                )
            self.store._connection.commit()

            # Refreshing an existing ID keeps it and makes it the newest entry.
            self.store.update_indexed_query_status(
                "cdm-001", IndexedQueryStatus.UNAVAILABLE
            )
            # A new ID at capacity evicts the least recently checked entry.
            self.store.update_indexed_query_status(
                "cdm-004", IndexedQueryStatus.READY
            )

        rows = self.store._connection.execute(
            "SELECT cdm_run_id, status FROM pending_indexed_query_observations "
            "ORDER BY cdm_run_id"
        ).fetchall()
        self.assertEqual(
            [(row["cdm_run_id"], row["status"]) for row in rows],
            [
                ("cdm-001", IndexedQueryStatus.UNAVAILABLE.value),
                ("cdm-003", IndexedQueryStatus.READY.value),
                ("cdm-004", IndexedQueryStatus.READY.value),
            ],
        )
        self.assertLessEqual(len(rows), MAX_PENDING_INDEXED_QUERY_OBSERVATIONS)

    def test_pending_indexed_query_observations_respect_utf8_byte_cap(self):
        job, _ = self.store.create_or_get("request-indexed-bytes", {"run": 1})
        self.store.transition(job.mcp_job_id, JobState.STARTING)

        oldest_id = "é" * 3
        middle_id = "b" * 3
        newest_id = "c" * 2
        with patch(
            "crucible_mcp.jobs.MAX_PENDING_INDEXED_QUERY_OBSERVATION_BYTES", 10
        ):
            for run_id in (oldest_id, middle_id):
                self.store.update_indexed_query_status(
                    run_id, IndexedQueryStatus.READY
                )
            base = datetime.now(timezone.utc) - timedelta(minutes=10)
            for offset, run_id in enumerate((oldest_id, middle_id)):
                checked_at = (base + timedelta(minutes=offset)).isoformat(
                    timespec="seconds"
                )
                self.store._connection.execute(
                    "UPDATE pending_indexed_query_observations SET checked_at = ? "
                    "WHERE cdm_run_id = ?",
                    (checked_at, run_id),
                )
            self.store._connection.commit()
            self.store.update_indexed_query_status(
                newest_id, IndexedQueryStatus.READY
            )

        rows = self.store._connection.execute(
            "SELECT cdm_run_id FROM pending_indexed_query_observations "
            "ORDER BY cdm_run_id"
        ).fetchall()
        self.assertEqual(
            [row["cdm_run_id"] for row in rows], [middle_id, newest_id]
        )
        self.assertEqual(
            sum(len(row["cdm_run_id"].encode("utf-8")) for row in rows), 5
        )

        with patch("crucible_mcp.jobs.MAX_INDEXED_QUERY_RUN_ID_BYTES", 4):
            self.store.update_indexed_query_status(
                "é" * 3, IndexedQueryStatus.READY
            )
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM pending_indexed_query_observations "
                "WHERE cdm_run_id = ?",
                ("é" * 3,),
            ).fetchone()[0],
            0,
        )

    def test_pending_observation_ties_keep_new_arrivals_and_refreshes(self):
        job, _ = self.store.create_or_get("request-indexed-ties", {"run": 1})
        self.store.transition(job.mcp_job_id, JobState.STARTING)
        checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        with (
            patch("crucible_mcp.jobs._now", return_value=checked_at),
            patch("crucible_mcp.jobs.MAX_PENDING_INDEXED_QUERY_OBSERVATIONS", 2),
        ):
            for run_id in ("z-old", "y-middle", "a-new"):
                self.store.update_indexed_query_status(
                    run_id, IndexedQueryStatus.READY
                )

            rows = self.store._connection.execute(
                "SELECT cdm_run_id, observation_order "
                "FROM pending_indexed_query_observations "
                "ORDER BY observation_order"
            ).fetchall()
            self.assertEqual(
                [(row["cdm_run_id"], row["observation_order"]) for row in rows],
                [("y-middle", 2), ("a-new", 3)],
            )

            # A repeated observation is a new arrival even when its timestamp ties.
            self.store.update_indexed_query_status(
                "y-middle", IndexedQueryStatus.UNAVAILABLE
            )
            self.store.update_indexed_query_status(
                "b-new", IndexedQueryStatus.READY
            )

        rows = self.store._connection.execute(
            "SELECT cdm_run_id, status, observation_order "
            "FROM pending_indexed_query_observations "
            "ORDER BY observation_order"
        ).fetchall()
        self.assertEqual(
            [
                (row["cdm_run_id"], row["status"], row["observation_order"])
                for row in rows
            ],
            [
                ("y-middle", IndexedQueryStatus.UNAVAILABLE.value, 4),
                ("b-new", IndexedQueryStatus.READY.value, 5),
            ],
        )

    def test_startup_cleanup_enforces_pending_observation_byte_and_row_caps(self):
        database_path = self.store.database_path
        checked_at = datetime.now(timezone.utc)
        entries = (
            ("é" * 2, checked_at - timedelta(minutes=3)),
            ("ab", checked_at - timedelta(minutes=2)),
            ("cd", checked_at - timedelta(minutes=1)),
            ("toolong", checked_at),
        )
        for run_id, timestamp in entries:
            self.store._connection.execute(
                "INSERT INTO pending_indexed_query_observations "
                "(cdm_run_id, status, checked_at) VALUES (?, ?, ?)",
                (
                    run_id,
                    IndexedQueryStatus.READY.value,
                    timestamp.isoformat(timespec="seconds"),
                ),
            )
        self.store._connection.commit()
        self.store.close()

        with (
            patch("crucible_mcp.jobs.MAX_INDEXED_QUERY_RUN_ID_BYTES", 4),
            patch("crucible_mcp.jobs.MAX_PENDING_INDEXED_QUERY_OBSERVATIONS", 2),
            patch(
                "crucible_mcp.jobs.MAX_PENDING_INDEXED_QUERY_OBSERVATION_BYTES",
                5,
            ),
        ):
            self.store = JobStore(database_path)

        rows = self.store._connection.execute(
            "SELECT cdm_run_id FROM pending_indexed_query_observations "
            "ORDER BY cdm_run_id"
        ).fetchall()
        self.assertEqual([row["cdm_run_id"] for row in rows], ["ab", "cd"])
        self.assertLessEqual(len(rows), 2)
        self.assertLessEqual(
            sum(len(row["cdm_run_id"].encode("utf-8")) for row in rows), 5
        )

    def test_periodic_maintenance_prunes_expired_observations_without_queries(self):
        database_path = Path(self.directory.name) / "maintenance" / "jobs.db"
        with patch(
            "crucible_mcp.jobs.PENDING_INDEXED_QUERY_OBSERVATION_CLEANUP_INTERVAL",
            timedelta(milliseconds=10),
        ):
            store = JobStore(database_path)
        try:
            store._connection.execute(
                "INSERT INTO pending_indexed_query_observations "
                "(cdm_run_id, status, checked_at) VALUES (?, ?, ?)",
                (
                    "expired-cdm-id",
                    IndexedQueryStatus.READY.value,
                    "2000-01-01T00:00:00+00:00",
                ),
            )
            store._connection.commit()

            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                remaining = store._connection.execute(
                    "SELECT 1 FROM pending_indexed_query_observations "
                    "WHERE cdm_run_id = ?",
                    ("expired-cdm-id",),
                ).fetchone()
                if remaining is None:
                    break
                time.sleep(0.01)

            self.assertIsNone(remaining)
        finally:
            store.close()

    def test_v4_database_migrates_to_supervisor_job_fields(self):
        database_path = Path(self.directory.name) / "legacy-v4.db"
        connection = sqlite3.connect(database_path)
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        connection.execute("INSERT INTO schema_version(version) VALUES (4)")
        connection.execute("CREATE TABLE jobs (cdm_run_id TEXT)")
        connection.commit()
        connection.close()

        migrated = JobStore(database_path)
        try:
            version = migrated._connection.execute(
                "SELECT version FROM schema_version"
            ).fetchone()[0]
            columns = {
                row[1]
                for row in migrated._connection.execute("PRAGMA table_info(jobs)")
            }
        finally:
            migrated.close()

        self.assertEqual(version, 10)
        self.assertIn("indexed_query_status", columns)
        self.assertIn("indexed_query_checked_at", columns)
        self.assertIn("supervisor_container_name", columns)
        self.assertIn("supervisor_container_id", columns)

    def test_v5_database_migrates_to_supervisor_job_fields(self):
        database_path = Path(self.directory.name) / "legacy-v5.db"
        connection = sqlite3.connect(database_path)
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        connection.execute("INSERT INTO schema_version(version) VALUES (5)")
        connection.execute("CREATE TABLE jobs (cdm_run_id TEXT)")
        connection.commit()
        connection.close()

        migrated = JobStore(database_path)
        try:
            version = migrated._connection.execute(
                "SELECT version FROM schema_version"
            ).fetchone()[0]
            columns = {
                row[1]
                for row in migrated._connection.execute("PRAGMA table_info(jobs)")
            }
        finally:
            migrated.close()

        self.assertEqual(version, 10)
        self.assertIn("supervisor_container_name", columns)
        self.assertIn("supervisor_container_id", columns)

    def test_v8_database_migrates_to_pending_indexed_query_observations(self):
        database_path = Path(self.directory.name) / "legacy-v8.db"
        connection = sqlite3.connect(database_path)
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        connection.execute("INSERT INTO schema_version(version) VALUES (8)")
        connection.execute("CREATE TABLE jobs (cdm_run_id TEXT)")
        connection.commit()
        connection.close()

        migrated = JobStore(database_path)
        try:
            version = migrated._connection.execute(
                "SELECT version FROM schema_version"
            ).fetchone()[0]
            tables = {
                row[0]
                for row in migrated._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            columns = {
                row[1]
                for row in migrated._connection.execute(
                    "PRAGMA table_info(pending_indexed_query_observations)"
                )
            }
        finally:
            migrated.close()

        self.assertEqual(version, 10)
        self.assertIn("pending_indexed_query_observations", tables)
        self.assertIn("observation_order", columns)

    def test_v9_database_migrates_pending_observation_order(self):
        database_path = Path(self.directory.name) / "legacy-v9.db"
        connection = sqlite3.connect(database_path)
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        connection.execute("INSERT INTO schema_version(version) VALUES (9)")
        connection.execute("CREATE TABLE jobs (cdm_run_id TEXT)")
        connection.execute(
            "CREATE TABLE pending_indexed_query_observations ("
            "cdm_run_id TEXT PRIMARY KEY, status TEXT NOT NULL, checked_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO pending_indexed_query_observations VALUES (?, ?, ?)",
            (
                "existing-run",
                IndexedQueryStatus.READY.value,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        connection.commit()
        connection.close()

        migrated = JobStore(database_path)
        try:
            version = migrated._connection.execute(
                "SELECT version FROM schema_version"
            ).fetchone()[0]
            observation = migrated._connection.execute(
                "SELECT observation_order FROM pending_indexed_query_observations "
                "WHERE cdm_run_id = ?",
                ("existing-run",),
            ).fetchone()
        finally:
            migrated.close()

        self.assertEqual(version, 10)
        self.assertEqual(observation["observation_order"], 0)

    def test_supervisor_identifiers_are_internal_job_metadata(self):
        job, _ = self.store.create_or_get("supervisor-internal", {"run": True})
        self.store.transition(
            job.mcp_job_id,
            JobState.STARTING,
            supervisor_container_name="crucible-mcp-job-test",
            supervisor_container_id="container-id",
        )

        restored = self.store.get(job.mcp_job_id)
        public = restored.as_dict()
        self.assertEqual(restored.supervisor_container_name, "crucible-mcp-job-test")
        self.assertEqual(restored.supervisor_container_id, "container-id")
        self.assertNotIn("supervisor_container_name", public)
        self.assertNotIn("supervisor_container_id", public)

    def test_plan_summary_persists_across_store_reopen(self):
        summary = {
            "contract_version": "1",
            "input_digest": "digest",
            "totals": {"global_iteration_count": 2},
            "runtime": {"confidence": "unavailable"},
            "limits": {"truncated": False},
        }
        job, _ = self.store.create_or_get(
            "request-plan",
            {"run": 1},
            plan_digest="digest",
            plan_summary=summary,
        )
        database_path = self.store.database_path
        self.store.close()
        self.store = JobStore(database_path)

        restored = self.store.get(job.mcp_job_id)

        self.assertEqual(restored.plan_digest, "digest")
        self.assertEqual(restored.plan_summary, summary)
        self.assertEqual(restored.as_dict()["plan"], summary)

    def _create_plan_handle(self, **updates):
        values = {
            "caller_fingerprint": "a" * 64,
            "input_digest": "input-digest",
            "planner_contract": "planner-v1",
            "component_versions": {"rickshaw": "revision-1"},
            "plan_fingerprint": "b" * 64,
            "effective_limits": {
                "max_parameter_sets": 100,
                "max_engine_ids": 100,
                "max_tool_entries": 100,
                "max_response_bytes": 4096,
            },
        }
        values.update(updates)
        return self.store.create_or_get_plan_handle(**values)

    def test_plan_handles_reuse_only_identical_live_preparations(self):
        original, created = self._create_plan_handle()
        repeated, reused = self._create_plan_handle()

        self.assertTrue(created)
        self.assertFalse(reused)
        self.assertEqual(original.handle, repeated.handle)
        self.assertEqual(original.expires_at, repeated.expires_at)

        for field, value in (
            ("input_digest", "different-input"),
            ("caller_fingerprint", "c" * 64),
            ("planner_contract", "planner-v2"),
            ("component_versions", {"rickshaw": "revision-2"}),
            ("plan_fingerprint", "d" * 64),
            (
                "effective_limits",
                {
                    "max_parameter_sets": 101,
                    "max_engine_ids": 100,
                    "max_tool_entries": 100,
                    "max_response_bytes": 4096,
                },
            ),
        ):
            other, other_created = self._create_plan_handle(**{field: value})
            self.assertTrue(other_created, field)
            self.assertNotEqual(other.handle, original.handle, field)

    def test_plan_handle_survives_store_reopen_without_payload_data(self):
        handle, _ = self._create_plan_handle()
        database_path = self.store.database_path
        self.store.close()
        self.store = JobStore(database_path)

        restored = self.store.get_plan_handle(handle.handle, "a" * 64)

        self.assertEqual(restored, handle)
        columns = {
            row[1]
            for row in self.store._connection.execute("PRAGMA table_info(plan_handles)")
        }
        self.assertNotIn("document", columns)
        self.assertNotIn("plan", columns)
        stored_values = json.dumps(dict(self.store._connection.execute(
            "SELECT * FROM plan_handles WHERE handle = ?", (handle.handle,)
        ).fetchone()))
        self.assertNotIn("run_document", stored_values)
        self.assertNotIn('"benchmarks"', stored_values)
        self.assertNotIn('"totals"', stored_values)

    def test_plan_handle_owner_mismatch_is_hidden_and_expiry_is_distinct(self):
        handle, _ = self._create_plan_handle()
        self.assertIsNone(self.store.get_plan_handle(handle.handle, "z" * 64))

        self.store._connection.execute(
            "UPDATE plan_handles SET expires_at = ? WHERE handle = ?",
            ("2000-01-01T00:00:00+00:00", handle.handle),
        )
        self.store._connection.commit()
        with self.assertRaises(PlanHandleExpiredError):
            self.store.get_plan_handle(handle.handle, "a" * 64)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM plan_handles WHERE handle = ?", (handle.handle,)
            ).fetchone()[0],
            0,
        )

    def test_expired_handle_cleanup_frees_capacity_and_live_capacity_is_not_evicted(self):
        first, _ = self._create_plan_handle()
        self.store._connection.execute(
            "UPDATE plan_handles SET expires_at = ? WHERE handle = ?",
            ("2000-01-01T00:00:00+00:00", first.handle),
        )
        self.store._connection.commit()

        for index in range(MAX_LIVE_PLAN_HANDLES):
            self._create_plan_handle(input_digest=f"digest-{index}")
        with self.assertRaises(PlanHandleCapacityError):
            self._create_plan_handle(input_digest="over-capacity")

        live = self.store._connection.execute(
            "SELECT COUNT(*) FROM plan_handles"
        ).fetchone()[0]
        self.assertEqual(live, MAX_LIVE_PLAN_HANDLES)

    def test_invalid_transition_is_rejected(self):
        job, _ = self.store.create_or_get("request-1", {"run": 1})
        with self.assertRaises(Exception):
            self.store.transition(job.mcp_job_id, JobState.COMPLETED)

    def test_list_active_supports_bounded_pagination(self):
        jobs = [
            self.store.create_or_get(f"request-{index}", {"run": index})[0]
            for index in range(3)
        ]

        ordered_jobs = sorted(jobs, key=lambda job: (job.created_at, job.mcp_job_id))
        first_page = self.store.list_active(limit=2)
        second_page = self.store.list_active(
            limit=2,
            after=(ordered_jobs[1].created_at, ordered_jobs[1].mcp_job_id),
        )

        self.assertEqual([job.mcp_job_id for job in first_page], [job.mcp_job_id for job in ordered_jobs[:2]])
        self.assertEqual([job.mcp_job_id for job in second_page], [ordered_jobs[2].mcp_job_id])


if __name__ == "__main__":
    unittest.main()
