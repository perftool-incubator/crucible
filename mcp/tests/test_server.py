import json
import hashlib
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import tempfile
import threading
import unittest
from unittest.mock import ANY, Mock, patch
from http.client import HTTPConnection
from pathlib import Path
from socketserver import TCPServer

from crucible_mcp.operations import (
    CrucibleOperations,
    OperationError,
    MAX_LOG_RESPONSE_BYTES,
    MAX_MCP_RESPONSE_BYTES,
)
from crucible_mcp.jobs import (
    JobStore,
    MAX_INDEXED_QUERY_RUN_ID_BYTES,
    JobConflictError,
    JobNotFoundError,
)
from crucible_mcp.audit import AuditLogger
from crucible_mcp.host import DEFAULT_HOST_BRIDGE_SOCKET, host_bridge_command
from crucible_mcp.models import IndexedQueryStatus, Job, JobState, ResultStatus
from crucible_mcp.policy import InputPolicy, rotate_token
from crucible_mcp.server import (
    GracefulThreadingHTTPServer,
    IPv6ThreadingHTTPServer,
    MAX_JSONRPC_ID_BYTES,
    MCPHandler,
    TLSHTTPServer,
    TLSIPv6ThreadingHTTPServer,
    _host_key_file_path,
    _ensure_indexing_services,
)
from ssh_identity_profiles import SSHIdentityError, SSHIdentityProfiles
from http.server import ThreadingHTTPServer


class TestServer(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.token_path = root / "token"
        self.token = rotate_token(self.token_path)
        server = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
        server.token_path = self.token_path
        from crucible_mcp.jobs import JobStore

        server.jobs = JobStore(root / "jobs.db")
        crucible_home = Path(os.environ.get("CRUCIBLE_HOME", Path.cwd()))
        server.operations = CrucibleOperations(
            crucible_home,
            InputPolicy([root / "inputs"]),
            run_root=root / "runs",
        )
        server.ssh_identity_profiles = SSHIdentityProfiles(root / "ssh-profiles.json")
        server.ssh_profile_import_root = root / "ssh-key-import"
        server.ssh_profile_import_root.mkdir()
        server.max_request_bytes = 1024 * 1024
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.jobs.close()
        self.server.server_close()
        self.directory.cleanup()

    def request(self, method, path, body=None, token=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port)
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def request_raw(self, method, path, body=None, token=None, extra_headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port)
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.read(), response.headers

    def create_completed_indexed_job(self, cdm_run_id):
        job, _ = self.server.jobs.create_or_get(
            f"indexed-status:{cdm_run_id}", {"cdm_run_id": cdm_run_id}
        )
        self.server.jobs.transition(job.mcp_job_id, JobState.STARTING)
        self.server.jobs.transition(job.mcp_job_id, JobState.RUNNING)
        self.server.jobs.transition(job.mcp_job_id, JobState.POSTPROCESSING)
        self.server.jobs.transition(
            job.mcp_job_id,
            JobState.INDEXING,
            cdm_run_id=cdm_run_id,
            result_status=ResultStatus.PENDING.value,
        )
        job = self.server.jobs.transition(
            job.mcp_job_id,
            JobState.COMPLETED,
            result_status=ResultStatus.AVAILABLE.value,
        )
        self.server.run_manager = Mock()
        self.server.run_manager.refresh_result_status.side_effect = self.server.jobs.get
        return job

    def test_health_requires_authentication(self):
        status, _ = self.request("GET", "/health")
        self.assertEqual(status, 401)
        status, payload = self.request("GET", "/health", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")

    def test_initialized_notification_returns_accepted_without_body(self):
        body = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        status, payload, headers = self.request_raw("POST", "/mcp", body, self.token)
        self.assertEqual(status, 202)
        self.assertEqual(payload, b"")
        self.assertEqual(headers["Content-Length"], "0")

    def test_mcp_get_returns_method_not_allowed_without_body(self):
        status, payload, headers = self.request_raw("GET", "/mcp", token=self.token)
        self.assertEqual(status, 405)
        self.assertEqual(payload, b"")
        self.assertEqual(headers["Allow"], "POST")

    def test_invalid_content_length_does_not_echo_header_value(self):
        secret = "ghp_" + "A" * 36

        status, payload, _ = self.request_raw(
            "POST",
            "/mcp",
            token=self.token,
            extra_headers={"Content-Length": secret},
        )

        self.assertEqual(status, 200)
        self.assertNotIn(secret, payload.decode("utf-8"))
        self.assertEqual(
            json.loads(payload)["error"]["message"], "invalid request body"
        )

    def test_mcp_origin_validation_allows_local_and_rejects_remote_origins(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        for origin in (
            f"http://127.0.0.1:{self.server.server_port}",
            f"http://localhost:{self.server.server_port}",
        ):
            status, payload, _ = self.request_raw(
                "POST", "/mcp", body, self.token, {"Origin": origin}
            )
            self.assertEqual(status, 200)
            self.assertEqual(payload, b'{"jsonrpc":"2.0","id":1,"result":{}}')

        status, payload, _ = self.request_raw(
            "POST",
            "/mcp",
            body,
            self.token,
            {"Origin": "http://evil.example:443"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(payload)["error"], "origin_not_allowed")

        status, payload, _ = self.request_raw(
            "POST", "/mcp", body, self.token, {"Origin": "null"}
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(payload)["error"], "origin_not_allowed")

    def test_ipv6_server_uses_ipv6_address_family(self):
        self.assertEqual(IPv6ThreadingHTTPServer.address_family, socket.AF_INET6)

    def test_initialize_and_tools_list(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["serverInfo"]["name"], "crucible-mcp")
        self.assertIn("resources", payload["result"]["capabilities"])

        body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        _, payload = self.request("POST", "/mcp", body, self.token)
        tools = {tool["name"]: tool for tool in payload["result"]["tools"]}
        self.assertIn("list_ssh_identity_profiles", tools)
        self.assertEqual(
            tools["list_ssh_identity_profiles"]["inputSchema"]["type"],
            "object",
        )
        self.assertIn("import_ssh_identity_profile", tools)
        self.assertIn(
            "/var/lib/crucible/ssh-identities/import",
            tools["import_ssh_identity_profile"]["description"],
        )
        self.assertEqual(
            tools["import_ssh_identity_profile"]["inputSchema"]["required"],
            ["name", "key_file"],
        )
        self.assertIn("start_run", tools)
        self.assertIn("inputSchema", tools["start_run"])
        self.assertEqual(tools["start_run"]["inputSchema"]["required"], ["idempotency_key"])
        self.assertEqual(
            tools["start_run"]["inputSchema"]["properties"]["idempotency_key"]["maxLength"],
            256,
        )
        self.assertIn("plan_digest", tools["start_run"]["inputSchema"]["properties"])
        self.assertIn("plan_handle", tools["start_run"]["inputSchema"]["properties"])
        self.assertIn("persist", tools["prepare_run"]["inputSchema"]["properties"])
        self.assertIn("render_run", tools)
        self.assertIn("cursor", tools["render_run"]["inputSchema"]["properties"])
        self.assertEqual(
            tools["render_run"]["inputSchema"]["required"], ["plan_handle"]
        )
        self.assertIn(
            "does not discover configured or reachable deployment targets",
            tools["list_endpoints"]["description"],
        )
        self.assertIn("inputSchema", tools["get_run_logs"])
        self.assertIn("indexed_query_status", tools["get_run_status"]["description"])
        self.assertIn("offset", tools["list_local_runs"]["inputSchema"]["properties"])
        for tool_name in (
            "list_tools", "list_endpoints", "list_active_runs", "list_local_runs", "get_local_run_summary", "get_local_run_metadata",
            "list_run_artifacts", "get_run_artifact", "list_local_archives",
            "archive_local_run", "unarchive_local_run", "list_indexed_results", "get_indexed_result", "list_indexed_periods", "get_indexed_metric",
            "list_log_sessions", "get_log_info", "search_documentation",
            "prepare_run", "estimate_run", "render_run",
            "get_log_session",
            "search_logs",
            "list_local_run_tags", "add_local_run_tags", "remove_local_run_tags",
            "delete_indexed_result",
        ):
            self.assertIn(tool_name, tools)
            self.assertIn("inputSchema", tools[tool_name])

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_endpoints", "arguments": {}},
        })
        _, payload = self.request("POST", "/mcp", body, self.token)
        self.assertIn("endpoints", payload["result"]["structuredContent"])

    def test_ssh_profile_discovery_returns_structured_error_for_invalid_catalog(self):
        self.server.ssh_identity_profiles.catalog_path.write_text(
            "not-json", encoding="utf-8"
        )
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "list_ssh_identity_profiles",
                    "arguments": {},
                },
            }
        )
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertIn("ssh_identity_unavailable", payload["error"]["message"])
        self.assertNotIn(str(self.server.ssh_identity_profiles.catalog_path), payload["error"]["message"])

    def test_run_planning_tools_dispatch_inline_documents(self):
        plan = {
            "contract_version": "1",
            "input_digest": "digest",
            "validation": {"valid": True, "errors": [], "warnings": []},
            "totals": {"global_iteration_count": 2},
            "runtime": {"confidence": "unavailable"},
            "limits": {"truncated": False},
        }
        document = {"benchmarks": [], "endpoints": []}

        for request_id, name in ((30, "prepare_run"), (31, "estimate_run")):
            operation = Mock(return_value=plan)
            setattr(self.server.operations, name, operation)
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {
                    "name": name,
                    "arguments": {
                        "document": document,
                        "max_parameter_sets": 7,
                    },
                },
            })

            status, payload = self.request("POST", "/mcp", body, self.token)

            with self.subTest(name=name):
                self.assertEqual(status, 200)
                self.assertEqual(payload["result"]["structuredContent"], plan)
                operation.assert_called_once_with(
                    document,
                    max_parameter_sets=7,
                    max_response_bytes=1048576,
                    request_id=request_id,
                )

    def test_tool_schema_errors_do_not_echo_rejected_values(self):
        secret = "tool-argument-secret"
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 34,
            "method": "tools/call",
            "params": {
                "name": "get_indexed_metric",
                "arguments": {
                    "run": "run-1",
                    "source": "fio",
                    "type": "IOPS",
                    "resolution": f"password={secret}",
                },
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)
        self.assertNotIn(secret, json.dumps(payload))
        self.assertIn("resolution", payload["error"]["message"])
        self.assertIn("type constraint", payload["error"]["message"])

    def test_operation_errors_redact_echoed_credential_values(self):
        secret = "operation-error-secret"
        self.server.operations.add_local_run_tags = Mock(
            side_effect=OperationError("user", f"invalid tag: password={secret}", "invalid_tag")
        )
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 35,
            "method": "tools/call",
            "params": {
                "name": "add_local_run_tags",
                "arguments": {"run_path": "/approved/run", "tags": ["ignored"]},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertNotIn(secret, payload["error"]["message"])

    def test_operation_error_redaction_limit_returns_safe_fallback(self):
        secret = "oversized-error-secret"
        message = "x" * 20000 + f" password={secret}"
        self.server.operations.add_local_run_tags = Mock(
            side_effect=OperationError("user", message, "invalid_tag")
        )
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 37,
            "method": "tools/call",
            "params": {
                "name": "add_local_run_tags",
                "arguments": {"run_path": "/approved/run", "tags": ["ignored"]},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertNotIn(secret, payload["error"]["message"])
        self.assertIn("omitted for safety", payload["error"]["message"])

    def test_job_status_redacts_credential_like_error_message(self):
        secret = "job-error-secret"
        job = Job(
            mcp_job_id="failed-job",
            idempotency_key="password=job-key-secret",
            request_hash="hash",
            state=JobState.FAILED,
            result_status=ResultStatus.UNAVAILABLE,
            error_category="infrastructure",
            error_message=f"could not stage input: password={secret}",
            run_directory="/var/lib/crucible/run/ghp_" + "A" * 36,
        )
        self.server.run_manager = Mock()
        self.server.run_manager.refresh_result_status.return_value = job
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 36,
            "method": "tools/call",
            "params": {
                "name": "get_run_status",
                "arguments": {"mcp_job_id": "failed-job"},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        job_status = payload["result"]["structuredContent"]
        self.assertNotIn(secret, json.dumps(job_status))
        self.assertNotIn("job-key-secret", json.dumps(job_status))
        self.assertNotIn("ghp_" + "A" * 36, json.dumps(job_status))
        self.assertEqual(
            job_status["idempotency_key"], "password=[redacted]"
        )
        self.assertEqual(
            job_status["error_message"], "could not stage input: password=[redacted]"
        )

    def test_start_run_passes_plan_digest_and_returns_plan_summary(self):
        ensure_services = Mock()
        self.server.operations.set_result_services_ensurer(ensure_services)
        plan = {
            "contract_version": "1",
            "input_digest": "digest",
            "validation": {"valid": True, "errors": [], "warnings": []},
            "totals": {"global_iteration_count": 2},
            "runtime": {"confidence": "unavailable"},
            "limits": {"truncated": False},
        }
        document = {"benchmarks": []}
        job = Job(
            mcp_job_id="planned-job",
            idempotency_key="planned-key",
            request_hash="hash",
            state=JobState.QUEUED,
            result_status=ResultStatus.NOT_AVAILABLE,
            plan_digest="digest",
            plan_summary={
                "contract_version": "1",
                "input_digest": "digest",
                "totals": {"global_iteration_count": 2},
                "runtime": {"confidence": "unavailable"},
                "limits": {"truncated": False},
            },
        )
        self.server.run_manager = Mock()
        self.server.run_manager.submit.return_value = (job, True)
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 32,
            "method": "tools/call",
            "params": {
                "name": "start_run",
                "arguments": {
                    "idempotency_key": "planned-key",
                    "document": document,
                    "plan_digest": "digest",
                },
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["structuredContent"]["job"]["plan"], {
            "contract_version": "1",
            "input_digest": "digest",
            "totals": {"global_iteration_count": 2},
            "runtime": {"confidence": "unavailable"},
            "limits": {"truncated": False},
        })
        self.server.run_manager.submit.assert_called_once_with(
            "planned-key",
            document=document,
            plan_digest="digest",
        )
        ensure_services.assert_not_called()

    def test_start_run_rejects_stale_plan_digest(self):
        self.server.run_manager = Mock()
        self.server.run_manager.submit.side_effect = OperationError(
            "user", "plan digest does not match the submitted run", "stale_plan"
        )
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 33,
            "method": "tools/call",
            "params": {
                "name": "start_run",
                "arguments": {
                    "idempotency_key": "stale-key",
                    "document": {"benchmarks": []},
                    "plan_digest": "old",
                },
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertIn("stale_plan", payload["error"]["message"])
        self.server.run_manager.submit.assert_called_once_with(
            "stale-key",
            document={"benchmarks": []},
            plan_digest="old",
        )

    def test_prepare_run_persist_returns_a_reused_handle_within_response_bound(self):
        plan = {
            "contract_version": "1",
            "input_digest": "a" * 64,
            "validation": {"valid": True, "errors": [], "warnings": []},
            "totals": {"global_iteration_count": 2},
            "runtime": {"confidence": "unavailable"},
            "limits": {"truncated": False},
        }
        versions = {"crucible": "revision", "run_components": "b" * 64}
        request_body = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {
                "name": "prepare_run",
                "arguments": {
                    "document": {"benchmarks": []},
                    "persist": True,
                    "max_response_bytes": 2048,
                },
            },
        }
        with (
            patch.object(self.server.operations, "prepare_run", side_effect=lambda *args, **kwargs: dict(plan)),
            patch.object(self.server.operations, "plan_component_versions", return_value=versions),
        ):
            responses = []
            for request_id in (60, 61):
                request = {**request_body, "id": request_id}
                status, payload = self.request(
                    "POST", "/mcp", json.dumps(request), self.token
                )
                self.assertEqual(status, 200)
                responses.append(payload["result"]["structuredContent"])

        first, second = responses
        self.assertEqual(first["plan_handle"], second["plan_handle"])
        self.assertEqual(first["expires_at"], second["expires_at"])
        self.assertLessEqual(
            self.server.operations._mcp_response_size(first, 60), 2048
        )
        self.assertEqual(
            self.server.jobs._connection.execute(
                "SELECT COUNT(*) FROM plan_handles"
            ).fetchone()[0],
            1,
        )

    def test_prepare_run_persist_reports_component_version_failure(self):
        plan = {
            "contract_version": "1",
            "input_digest": "a" * 64,
            "validation": {"valid": True, "errors": [], "warnings": []},
            "totals": {"global_iteration_count": 2},
            "runtime": {"confidence": "unavailable"},
            "limits": {"truncated": False},
        }
        request_body = {
            "jsonrpc": "2.0",
            "id": 62,
            "method": "tools/call",
            "params": {
                "name": "prepare_run",
                "arguments": {
                    "document": {"benchmarks": [{"name": "sleep"}]},
                    "persist": True,
                    "max_response_bytes": 2048,
                },
            },
        }
        failure = OperationError(
            "framework",
            "could not identify the installed version for benchmark:sleep "
            "during git diff",
            "component_version_unavailable",
            details={"component": "benchmark:sleep", "stage": "git diff"},
        )
        with (
            patch.object(
                self.server.operations,
                "prepare_run",
                side_effect=lambda *args, **kwargs: dict(plan),
            ),
            patch.object(
                self.server.operations,
                "plan_component_versions",
                side_effect=failure,
            ),
        ):
            status, payload = self.request(
                "POST", "/mcp", json.dumps(request_body), self.token
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        error = json.loads(payload["error"]["message"])
        self.assertEqual(error["code"], "component_version_unavailable")
        self.assertEqual(
            error["details"],
            {"component": "benchmark:sleep", "stage": "git diff"},
        )
        self.assertEqual(
            self.server.jobs._connection.execute(
                "SELECT COUNT(*) FROM plan_handles"
            ).fetchone()[0],
            0,
        )

    def test_render_run_dispatches_handle_and_caller_bound_input(self):
        rendered = {
            "input_digest": "digest",
            "plan_fingerprint": "a" * 64,
            "sections": [],
            "limits": {"truncated": False},
            "details": [],
            "returned": 0,
            "complete": True,
            "next_cursor": None,
        }
        self.server.run_manager = Mock()
        self.server.run_manager.render_run.return_value = rendered
        document = {"benchmarks": []}
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 64,
            "method": "tools/call",
            "params": {
                "name": "render_run",
                "arguments": {
                    "plan_handle": "opaque-handle",
                    "document": document,
                    "cursor": "opaque-cursor",
                    "limit": 7,
                    "max_response_bytes": 4096,
                },
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["structuredContent"], rendered)
        self.server.run_manager.render_run.assert_called_once_with(
            plan_handle="opaque-handle",
            caller_fingerprint=hashlib.sha256(self.token.encode("utf-8")).hexdigest(),
            document=document,
            cursor="opaque-cursor",
            limit=7,
            max_response_bytes=4096,
            request_id=64,
        )

    def test_start_run_passes_plan_handle_and_authenticated_caller_fingerprint(self):
        job = Job(
            mcp_job_id="handled-job",
            idempotency_key="handled-key",
            request_hash="hash",
            state=JobState.QUEUED,
            result_status=ResultStatus.NOT_AVAILABLE,
        )
        self.server.run_manager = Mock()
        self.server.run_manager.submit.return_value = (job, True)
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 62,
            "method": "tools/call",
            "params": {
                "name": "start_run",
                "arguments": {
                    "idempotency_key": "handled-key",
                    "document": {"benchmarks": []},
                    "plan_handle": "opaque-handle",
                },
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["structuredContent"]["job"]["mcp_job_id"], "handled-job")
        self.server.run_manager.submit.assert_called_once_with(
            "handled-key",
            document={"benchmarks": []},
            plan_handle="opaque-handle",
            caller_fingerprint=hashlib.sha256(self.token.encode("utf-8")).hexdigest(),
        )

    def test_start_run_rejects_both_plan_identifiers(self):
        self.server.run_manager = Mock()
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 63,
            "method": "tools/call",
            "params": {
                "name": "start_run",
                "arguments": {
                    "idempotency_key": "both-plans",
                    "document": {"benchmarks": []},
                    "plan_digest": "digest",
                    "plan_handle": "handle",
                },
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)
        self.assertIn("at most one", payload["error"]["message"])
        self.server.run_manager.submit.assert_not_called()

    def test_metadata_response_bound_includes_wire_request_id(self):
        run_directory = self.server.operations.local_run_root / "wire-metadata"
        metadata_path = run_directory / "run" / "rickshaw-run.json"
        metadata_path.parent.mkdir(parents=True)
        metadata_path.write_text(
            json.dumps({"entries": [{"password": "x"} for _ in range(20000)]}),
            encoding="utf-8",
        )
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "request-" + ("x" * 100000),
                "method": "tools/call",
                "params": {
                    "name": "get_local_run_metadata",
                    "arguments": {"run_path": str(run_directory)},
                },
            }
        )

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertIn("result_too_large", payload["error"]["message"])

    def test_estimate_path_dispatches_projected_operation(self):
        estimate = {
            "contract_version": "1",
            "input_digest": "digest",
            "validation": {"valid": True, "errors": [], "warnings": []},
            "totals": {"global_iteration_count": 2},
            "runtime": {"confidence": "unavailable"},
            "limits": {"truncated": False},
        }
        operation = Mock(return_value=estimate)
        self.server.operations.estimate_run_file = operation
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 32,
            "method": "tools/call",
            "params": {
                "name": "estimate_run",
                "arguments": {
                    "path": "/approved/run.json",
                    "max_response_bytes": 1500,
                },
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["structuredContent"], estimate)
        operation.assert_called_once_with(
            Path("/approved/run.json"),
            max_response_bytes=1500,
            request_id=32,
        )

    def test_list_active_runs_is_bounded_and_paginated(self):
        jobs = [
            self.server.jobs.create_or_get(f"active-{index}", {"run": index})[0]
            for index in range(3)
        ]

        def call(cursor=None):
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "list_active_runs",
                    "arguments": {
                        "cursor": cursor,
                        "limit": 2,
                    } if cursor else {"limit": 2},
                },
            })
            status, payload = self.request("POST", "/mcp", body, self.token)
            self.assertEqual(status, 200)
            return payload["result"]["structuredContent"]

        first_page = call()
        ordered_jobs = sorted(jobs, key=lambda job: (job.created_at, job.mcp_job_id))
        self.server.jobs.transition(ordered_jobs[0].mcp_job_id, JobState.STARTING)
        self.server.jobs.transition(ordered_jobs[0].mcp_job_id, JobState.RUNNING)
        self.server.jobs.transition(ordered_jobs[0].mcp_job_id, JobState.COMPLETED)
        second_page = call(first_page["next_cursor"])

        self.assertEqual(
            [job["mcp_job_id"] for job in first_page["jobs"]],
            [job.mcp_job_id for job in ordered_jobs[:2]],
        )
        self.assertEqual(first_page["count"], 2)
        self.assertFalse(first_page["complete"])
        self.assertIsInstance(first_page["next_cursor"], str)
        self.assertEqual([job["mcp_job_id"] for job in second_page["jobs"]], [ordered_jobs[2].mcp_job_id])
        self.assertEqual(second_page["count"], 1)
        self.assertTrue(second_page["complete"])

    def test_list_active_runs_rejects_malformed_cursor_as_invalid_params(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "list_active_runs",
                "arguments": {"cursor": "not-a-valid-cursor"},
            },
        })
        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["id"], 21)
        self.assertEqual(payload["error"]["code"], -32602)

    def test_documentation_resources_are_curated_and_readable(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 11, "method": "resources/list"})
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        resources = payload["result"]["resources"]
        resource = next(item for item in resources if item["name"] == "run-files")
        self.assertEqual(resource["uri"], "crucible://docs/run-files")
        self.assertEqual(resource["mimeType"], "text/markdown")
        workflow = next(
            item for item in resources if item["name"] == "agentic-perf-workflow"
        )
        self.assertEqual(
            workflow["uri"], "crucible://docs/agentic-perf-workflow"
        )

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 12,
            "method": "resources/read",
            "params": {"uri": resource["uri"]},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        contents = payload["result"]["contents"]
        self.assertEqual(contents[0]["uri"], resource["uri"])
        self.assertIn("run file", contents[0]["text"].lower())

    def test_artifact_tools_resolve_completed_mcp_jobs(self):
        job, _ = self.server.jobs.create_or_get(
            "artifact-source", {"operation": "run"}
        )
        self.server.jobs.transition(
            job.mcp_job_id,
            JobState.STARTING,
            run_directory="/approved/run",
        )
        self.server.jobs.transition(job.mcp_job_id, JobState.RUNNING)
        self.server.jobs.transition(job.mcp_job_id, JobState.COMPLETED)
        self.server.operations.list_run_artifacts = Mock(
            return_value={"run_path": "/approved/run", "artifacts": []}
        )

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 16,
            "method": "tools/call",
            "params": {
                "name": "list_run_artifacts",
                "arguments": {"mcp_job_id": job.mcp_job_id},
            },
        })
        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertNotIn("error", payload)
        self.server.operations.list_run_artifacts.assert_called_once_with(
            Path("/approved/run"), 0, 100
        )

    def test_artifact_tools_resolve_failed_mcp_jobs_with_run_directories(self):
        job, _ = self.server.jobs.create_or_get(
            "failed-artifact-source", {"operation": "run"}
        )
        self.server.jobs.transition(
            job.mcp_job_id,
            JobState.STARTING,
            run_directory="/approved/failed-run",
        )
        self.server.jobs.transition(job.mcp_job_id, JobState.RUNNING)
        self.server.jobs.transition(
            job.mcp_job_id,
            JobState.FAILED,
            error_category="runtime",
            error_message="benchmark failed",
            exit_code=1,
        )
        self.server.operations.list_run_artifacts = Mock(
            return_value={"run_path": "/approved/failed-run", "artifacts": []}
        )
        self.server.operations.get_run_artifact = Mock(
            return_value={
                "run_path": "/approved/failed-run",
                "artifact_path": "run/tool-data/failure.txt",
                "text": "failure details",
            }
        )

        for request_id, name, arguments in (
            (
                17,
                "list_run_artifacts",
                {"mcp_job_id": job.mcp_job_id},
            ),
            (
                18,
                "get_run_artifact",
                {
                    "mcp_job_id": job.mcp_job_id,
                    "artifact_path": "run/tool-data/failure.txt",
                },
            ),
        ):
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            status, payload = self.request("POST", "/mcp", body, self.token)
            with self.subTest(name=name):
                self.assertEqual(status, 200)
                self.assertNotIn("error", payload)

        self.server.operations.list_run_artifacts.assert_called_once_with(
            Path("/approved/failed-run"), 0, 100
        )
        self.server.operations.get_run_artifact.assert_called_once_with(
            Path("/approved/failed-run"),
            "run/tool-data/failure.txt",
            0,
            131072,
            18,
        )

    def test_documentation_resource_rejects_arbitrary_paths(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 13,
            "method": "resources/read",
            "params": {"uri": "file:///etc/passwd"},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)

    def test_documentation_search_returns_resource_metadata(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {
                "name": "search_documentation",
                "arguments": {"query": "run-file format", "limit": 3},
            },
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        value = payload["result"]["structuredContent"]
        self.assertLessEqual(value["count"], 3)
        self.assertTrue(any(item["name"] == "run-files" for item in value["resources"]))

    def test_crucible_info_is_structured(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "crucible_info", "arguments": {}},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        info = payload["result"]["structuredContent"]
        self.assertTrue(info["execution_supported"])
        self.assertEqual(info["mcp_contract_version"], "3")
        self.assertIn("start_run", info["capabilities"])
        self.assertIn("get_run_logs", info["capabilities"])
        self.assertIn("get_run_summary", info["capabilities"])
        self.assertIn("list_endpoints", info["capabilities"])
        self.assertIn("archive_local_run", info["capabilities"])
        self.assertIn("unarchive_local_run", info["capabilities"])
        self.assertIn("list_run_artifacts", info["capabilities"])
        self.assertIn("get_run_artifact", info["capabilities"])
        self.assertIn("list_ssh_identity_profiles", info["capabilities"])
        self.assertIn("import_ssh_identity_profile", info["capabilities"])

    def test_ssh_identity_profile_discovery_exposes_only_safe_metadata(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 32,
            "method": "tools/call",
            "params": {
                "name": "list_ssh_identity_profiles",
                "arguments": {},
            },
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["structuredContent"], {"profiles": []})
        self.assertNotIn("fingerprint", json.dumps(payload))
        self.assertNotIn("socket", json.dumps(payload))

    def test_import_ssh_identity_profile_uses_scoped_host_file_reference(self):
        key_path = Path(self.directory.name) / "id_ed25519"
        key_path.write_text("test key", encoding="utf-8")
        imported = {"name": "lab-admin", "version": 1}
        with (
            patch(
                "crucible_mcp.server._host_key_file_path",
                return_value=key_path,
            ) as resolve_key_path,
            patch.object(
                self.server.ssh_identity_profiles,
                "import_key",
                return_value=imported,
            ) as import_key,
        ):
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": 33,
                "method": "tools/call",
                "params": {
                    "name": "import_ssh_identity_profile",
                    "arguments": {
                        "name": "lab-admin",
                        "key_file": str(
                            self.server.ssh_profile_import_root / "id_ed25519"
                        ),
                    },
                },
            })
            status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["structuredContent"], imported)
        self.assertEqual(
            resolve_key_path.call_args.args,
            (
                str(self.server.ssh_profile_import_root / "id_ed25519"),
                self.server.ssh_profile_import_root,
            ),
        )
        import_key.assert_called_once_with("lab-admin", key_path, interactive=False)

    def test_noninteractive_key_import_returns_cli_fallback_for_encrypted_keys(self):
        with (
            patch(
                "crucible_mcp.server._host_key_file_path",
                return_value=self.server.ssh_profile_import_root / "id_ed25519",
            ),
            patch.object(
                self.server.ssh_identity_profiles,
                "import_key",
                side_effect=SSHIdentityError(
                    "the key could not be imported non-interactively; if it is "
                    "passphrase-protected, use `crucible ssh profiles import` "
                    "from a terminal to enter its passphrase"
                ),
            ),
        ):
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": 34,
                "method": "tools/call",
                "params": {
                    "name": "import_ssh_identity_profile",
                    "arguments": {
                        "name": "lab-admin",
                        "key_file": str(
                            self.server.ssh_profile_import_root / "id_ed25519"
                        ),
                    },
                },
            })
            status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertIn("ssh_identity_import_failed", payload["error"]["message"])
        self.assertIn("passphrase-protected", payload["error"]["message"])
        self.assertNotIn("/home/alice", payload["error"]["message"])

    def test_mcp_key_file_reference_must_resolve_inside_import_root(self):
        root = Path(self.directory.name) / "ssh-key-import"
        root.mkdir(exist_ok=True)
        key_file = root / "id_ed25519"
        key_file.write_text("key", encoding="utf-8")
        self.assertEqual(
            _host_key_file_path(str(key_file), root),
            key_file,
        )
        with self.assertRaises(SSHIdentityError):
            _host_key_file_path("relative/key", root)

        outside = Path(self.directory.name) / "outside-key"
        outside.write_text("key", encoding="utf-8")
        link = root / "outside"
        link.symlink_to(outside)
        with self.assertRaises(SSHIdentityError):
            _host_key_file_path(str(link), root)
        with self.assertRaises(SSHIdentityError):
            _host_key_file_path(str(outside), root)
        with self.assertRaises(SSHIdentityError):
            _host_key_file_path(str(root), root)

    def test_invalid_parameter_shapes_return_json_rpc_errors(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": []})
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": [], "arguments": {}},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "list_indexed_results", "arguments": {"limit": "1"}},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "get_indexed_metric",
                "arguments": {
                    "run": "run-1", "source": "fio", "type": "IOPS",
                    "period": "measurement", "breakout": "hostname",
                },
            },
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "crucible_info", "arguments": []},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)

    def test_indexed_query_tools_ensure_result_services(self):
        ensure_services = Mock()
        self.server.operations.set_result_services_ensurer(ensure_services)
        cases = (
            ("list_indexed_results", {}, "list_indexed_results", {"run_ids": [], "count": 0}),
            ("get_indexed_result", {"run": "run-1"}, "get_indexed_result", {"run_id": "run-1"}),
            ("list_indexed_periods", {"run": "run-1"}, "list_indexed_periods", {"periods": []}),
            (
                "get_indexed_metric",
                {"run": "run-1", "source": "fio", "type": "IOPS", "period": "measurement"},
                "get_indexed_metric",
                {"data": []},
            ),
        )
        for request_id, (tool, arguments, method, result) in enumerate(cases, start=60):
            ensure_services.reset_mock()
            operation = Mock(return_value=result)
            setattr(self.server.operations, method, operation)
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            })

            status, payload = self.request("POST", "/mcp", body, self.token)

            with self.subTest(tool=tool):
                self.assertEqual(status, 200)
                self.assertEqual(payload["result"]["structuredContent"], result)
                ensure_services.assert_called_once_with()
                operation.assert_called_once()

    def test_indexed_query_rejects_oversized_utf8_ids_before_service_start(self):
        job, _ = self.server.jobs.create_or_get(
            "active-indexed-query", {"run": "pending"}
        )
        self.server.jobs.transition(job.mcp_job_id, JobState.STARTING)
        ensure_services = Mock()
        self.server.operations.set_result_services_ensurer(ensure_services)
        list_operation = Mock()
        get_operation = Mock()
        self.server.operations.list_indexed_results = list_operation
        self.server.operations.get_indexed_result = get_operation
        oversized_id = "é" * (MAX_INDEXED_QUERY_RUN_ID_BYTES // 2 + 1)
        cases = (
            ("list_indexed_results", {"run": f"valid-id,{oversized_id}"}),
            ("get_indexed_result", {"run": oversized_id}),
        )

        for request_id, (tool, arguments) in enumerate(cases, start=72):
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            })
            status, payload = self.request("POST", "/mcp", body, self.token)

            with self.subTest(tool=tool):
                self.assertEqual(status, 200)
                self.assertEqual(payload["error"]["code"], -32602)
                self.assertIn("4096 UTF-8 bytes", payload["error"]["message"])

        ensure_services.assert_not_called()
        list_operation.assert_not_called()
        get_operation.assert_not_called()
        pending_count = self.server.jobs._connection.execute(
            "SELECT COUNT(*) FROM pending_indexed_query_observations"
        ).fetchone()[0]
        self.assertEqual(pending_count, 0)

    def test_indexed_query_service_start_failure_is_structured(self):
        job = self.create_completed_indexed_job("cdm-run-unavailable")
        ensure_services = Mock(
            side_effect=OperationError(
                "framework", "start OpenSearch/CDM", "result_services_unavailable"
            )
        )
        self.server.operations.set_result_services_ensurer(ensure_services)
        operation = Mock()
        self.server.operations.get_indexed_result = operation
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 64,
            "method": "tools/call",
            "params": {
                "name": "get_indexed_result",
                "arguments": {"run": "cdm-run-unavailable"},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertIn("result_services_unavailable", payload["error"]["message"])
        operation.assert_not_called()

        status_body = json.dumps({
            "jsonrpc": "2.0",
            "id": 65,
            "method": "tools/call",
            "params": {
                "name": "get_run_status",
                "arguments": {"mcp_job_id": job.mcp_job_id},
            },
        })
        status, status_payload = self.request("POST", "/mcp", status_body, self.token)

        self.assertEqual(status, 200)
        status_value = status_payload["result"]["structuredContent"]
        self.assertEqual(status_value["result_status"], "available")
        self.assertEqual(
            status_value["indexed_query_status"],
            IndexedQueryStatus.UNAVAILABLE.value,
        )
        self.assertIsNotNone(status_value["indexed_query_checked_at"])
        self.assertNotIn("results_ready", status_value)
        ensure_services.assert_called_once_with()

    def test_indexed_query_success_records_readiness_without_status_probe(self):
        job = self.create_completed_indexed_job("cdm-run-ready")
        ensure_services = Mock()
        self.server.operations.set_result_services_ensurer(ensure_services)
        self.server.operations.get_indexed_result = Mock(
            return_value={"run_id": "cdm-run-ready"}
        )
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 66,
            "method": "tools/call",
            "params": {
                "name": "get_indexed_result",
                "arguments": {"run": "cdm-run-ready"},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertNotIn("error", payload)
        ensure_services.assert_called_once_with()
        self.server.operations.get_indexed_result.assert_called_once_with(
            "cdm-run-ready", request_id=66
        )
        updated = self.server.jobs.get(job.mcp_job_id)
        self.assertEqual(updated.result_status, ResultStatus.AVAILABLE)
        self.assertEqual(updated.indexed_query_status, IndexedQueryStatus.READY)
        self.assertIsNotNone(updated.indexed_query_checked_at)

        status_body = json.dumps({
            "jsonrpc": "2.0",
            "id": 67,
            "method": "tools/call",
            "params": {
                "name": "get_run_status",
                "arguments": {"mcp_job_id": job.mcp_job_id},
            },
        })
        status, status_payload = self.request("POST", "/mcp", status_body, self.token)

        self.assertEqual(status, 200)
        status_value = status_payload["result"]["structuredContent"]
        self.assertEqual(status_value["result_status"], "available")
        self.assertEqual(status_value["indexed_query_status"], "ready")
        self.assertIsNotNone(status_value["indexed_query_checked_at"])
        ensure_services.assert_called_once_with()

    def test_list_indexed_results_records_each_comma_separated_run(self):
        first_job = self.create_completed_indexed_job("cdm-run-first")
        second_job = self.create_completed_indexed_job("cdm-run-second")
        ensure_services = Mock()
        self.server.operations.set_result_services_ensurer(ensure_services)
        self.server.operations.list_indexed_results = Mock(
            return_value={"run_ids": ["cdm-run-first", "cdm-run-second"]}
        )
        run_filter = "cdm-run-first,cdm-run-second"
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 69,
            "method": "tools/call",
            "params": {
                "name": "list_indexed_results",
                "arguments": {"run": run_filter},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertNotIn("error", payload)
        self.server.operations.list_indexed_results.assert_called_once_with(run=run_filter)
        self.assertEqual(
            self.server.jobs.get(first_job.mcp_job_id).indexed_query_status,
            IndexedQueryStatus.READY,
        )
        self.assertEqual(
            self.server.jobs.get(second_job.mcp_job_id).indexed_query_status,
            IndexedQueryStatus.READY,
        )
        ensure_services.assert_called_once_with()

    def test_cdm_query_failure_marks_run_readiness_unavailable(self):
        job = self.create_completed_indexed_job("cdm-run-query-failed")
        ensure_services = Mock()
        self.server.operations.set_result_services_ensurer(ensure_services)
        self.server.operations.get_indexed_result = Mock(
            side_effect=OperationError(
                "framework", "CDM query is unavailable", "result_query_failed"
            )
        )
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 68,
            "method": "tools/call",
            "params": {
                "name": "get_indexed_result",
                "arguments": {"run": "cdm-run-query-failed"},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        ensure_services.assert_called_once_with()
        self.assertEqual(
            self.server.jobs.get(job.mcp_job_id).indexed_query_status,
            IndexedQueryStatus.UNAVAILABLE,
        )

    def test_invalid_metric_window_does_not_start_services(self):
        ensure_services = Mock()
        self.server.operations.set_result_services_ensurer(ensure_services)
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 66,
            "method": "tools/call",
            "params": {
                "name": "get_indexed_metric",
                "arguments": {"run": "run-1", "source": "fio", "type": "IOPS"},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertIn("invalid_metric_range", payload["error"]["message"])
        ensure_services.assert_not_called()

    def test_cli_backed_indexing_does_not_prestart_result_services(self):
        ensure_services = Mock()
        self.server.operations.set_result_services_ensurer(ensure_services)
        self.server.run_manager = Mock()
        job = Job(
            mcp_job_id="index-job",
            idempotency_key="index-key",
            request_hash="hash",
            state=JobState.QUEUED,
            result_status=ResultStatus.NOT_AVAILABLE,
            operation="index",
        )
        self.server.run_manager.submit_processing.return_value = (job, True)
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 65,
            "method": "tools/call",
            "params": {
                "name": "index_local_run",
                "arguments": {"idempotency_key": "index-key", "run_path": "/var/lib/crucible/run/run-1"},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertNotIn("error", payload)
        ensure_services.assert_not_called()
        self.server.run_manager.submit_processing.assert_called_once()

    def test_processing_root_is_rejected_as_a_structured_error_before_queueing(self):
        from crucible_mcp.runner import RunManager

        root = Path(self.directory.name)
        run_root = root / "runs"
        job_root = root / "processing-jobs"
        run_root.mkdir()
        job_root.mkdir()
        self.server.operations.run_policy = InputPolicy([run_root, job_root])
        manager = RunManager(
            self.server.jobs,
            self.server.operations,
            job_root,
            [sys.executable, "-c", "pass"],
            host_execution=False,
        )
        self.server.run_manager = manager

        with patch.object(manager, "_launch_command") as launch:
            for index, path in enumerate((run_root, job_root)):
                idempotency_key = f"processing-root-{index}"
                body = json.dumps({
                    "jsonrpc": "2.0",
                    "id": 100 + index,
                    "method": "tools/call",
                    "params": {
                        "name": "index_local_run",
                        "arguments": {
                            "idempotency_key": idempotency_key,
                            "run_path": str(path),
                        },
                    },
                })

                status, payload = self.request("POST", "/mcp", body, self.token)

                self.assertEqual(status, 200)
                self.assertEqual(payload["error"]["code"], -32000)
                error = json.loads(payload["error"]["message"])
                self.assertEqual(error["code"], "run_path_rejected")
                self.assertIsNone(self.server.jobs.get_by_idempotency_key(idempotency_key))

        launch.assert_not_called()

    def test_indexing_service_bridge_starts_cli_and_refreshes_configured_port(self):
        home = Path(self.directory.name)
        config_dir = home / "config"
        config_dir.mkdir()
        (config_dir / "services.json").write_text(
            json.dumps({"cdm-server": {"port": 3001}}), encoding="utf-8"
        )
        operations = CrucibleOperations(home, cdm_base_url="http://127.0.0.1:3000")

        with (
            patch.dict(
                os.environ,
                {
                    "CRUCIBLE_MCP_SESSION_ID": "parent-mcp-session",
                    "CRUCIBLE_MCP_EVENT_FILE": "/tmp/parent-events.jsonl",
                    "SESSION_ID": "parent-mcp-session",
                    "CONTAINER_HOST": "unix:///nested/podman.sock",
                    "CONTAINERS_STORAGE_CONF": "/container/storage.conf",
                    "CRUCIBLE_MCP_HOST_SERVICE_STARTS": "true",
                },
            ),
            patch("crucible_mcp.server.subprocess.run", return_value=Mock(returncode=0)) as run,
        ):
            _ensure_indexing_services(home, operations)

        run.assert_called_once_with(
            host_bridge_command(
                [str(home / "bin" / "crucible"), "start", "opensearch"],
                DEFAULT_HOST_BRIDGE_SOCKET,
                str(home),
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=ANY,
            timeout=240,
            check=False,
        )
        delegated_environment = run.call_args.kwargs["env"]
        self.assertNotIn("CRUCIBLE_MCP_SESSION_ID", delegated_environment)
        self.assertNotIn("CRUCIBLE_MCP_EVENT_FILE", delegated_environment)
        self.assertNotIn("SESSION_ID", delegated_environment)
        self.assertNotIn("CONTAINER_HOST", delegated_environment)
        self.assertNotIn("CONTAINERS_STORAGE_CONF", delegated_environment)
        self.assertNotIn("CRUCIBLE_MCP_HOST_SERVICE_STARTS", delegated_environment)
        self.assertEqual(operations.cdm_base_url, "http://127.0.0.1:3001")

    def test_indexing_service_bridge_reports_cli_start_failure(self):
        home = Path(self.directory.name)
        operations = CrucibleOperations(home)
        with patch("crucible_mcp.server.subprocess.run", return_value=Mock(returncode=1)):
            with self.assertRaises(OperationError) as raised:
                _ensure_indexing_services(home, operations)
        self.assertEqual(raised.exception.code, "result_services_unavailable")

    def test_job_store_errors_return_json_rpc_errors(self):
        self.server.run_manager = Mock()
        self.server.run_manager.get_logs.side_effect = JobNotFoundError("unknown MCP job: missing")
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "get_run_logs", "arguments": {"mcp_job_id": "missing"}},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32004)

        self.server.run_manager.refresh_result_status.side_effect = JobNotFoundError(
            "unknown MCP job: missing"
        )
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "get_run_status", "arguments": {"mcp_job_id": "missing"}},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32004)

        self.server.run_manager.submit.side_effect = JobConflictError("idempotency conflict")
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "start_run",
                "arguments": {"idempotency_key": "duplicate", "document": {}},
            },
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32009)

    def test_get_run_logs_redacts_credentials_and_preserves_raw_offsets(self):
        raw_text = (
            "worker initialized before the run\n"
            "crucible run --roadblock-password=roadblock-secret "
            "--token token-secret --bearer=bearer-secret "
            "--credential credential-secret\n"
            "Authorization: Bearer authorization-secret\n"
            'crucible run --token="\n'
            "quoted-shell-secret\n"
            'closing quote"\n'
            "TOKEN=$(cat <<EOF\n"
            "server-heredoc-secret\n"
            "EOF\n"
            "{\n  \"password\":\n  \"json-secret\"\n}\n"
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "private-key-material\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
            "worker completed teardown successfully\n"
        )
        raw_offset = len(raw_text.encode("utf-8"))
        self.server.run_manager = Mock()
        self.server.run_manager.get_logs.return_value = {
            "job_id": "log-job",
            "offset": 0,
            "next_offset": raw_offset,
            "complete": True,
            "text": raw_text,
        }
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 42,
            "method": "tools/call",
            "params": {
                "name": "get_run_logs",
                "arguments": {"mcp_job_id": "log-job"},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        structured = payload["result"]["structuredContent"]
        serialized = json.dumps(payload)
        for secret in (
            "roadblock-secret",
            "token-secret",
            "bearer-secret",
            "credential-secret",
            "authorization-secret",
            "quoted-shell-secret",
            "server-heredoc-secret",
            "json-secret",
            "private-key-material",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, structured["text"])
                self.assertNotIn(secret, payload["result"]["content"][0]["text"])
                self.assertNotIn(secret, serialized)
        self.assertEqual(structured["next_offset"], raw_offset)
        self.assertTrue(structured["redacted"])
        self.assertGreaterEqual(structured["redacted_lines"], 5)
        self.assertIn("worker initialized before the run", structured["text"])
        self.assertIn("worker completed teardown successfully", structured["text"])

    def test_logger_tools_redact_credentials_in_mcp_content_and_structure(self):
        database = self.token_path.parent / "logger.db"
        with sqlite3.connect(database) as connection:
            connection.executescript(
                """
                CREATE TABLE sources (id INTEGER PRIMARY KEY, source TEXT);
                CREATE TABLE commands (id INTEGER PRIMARY KEY, command TEXT);
                CREATE TABLE sessions (
                    id INTEGER PRIMARY KEY, session_id TEXT, timestamp TEXT,
                    source INTEGER, command INTEGER
                );
                CREATE TABLE streams (id INTEGER PRIMARY KEY, stream TEXT);
                CREATE TABLE lines (id INTEGER PRIMARY KEY, session INTEGER, stream INTEGER, timestamp, line TEXT);
                INSERT INTO streams VALUES (1, 'STDOUT');
                INSERT INTO sources VALUES (1, 'runner');
                INSERT INTO commands VALUES (1, 'crucible run --roadblock-passwd=command-secret');
                INSERT INTO sessions VALUES (1, 'sensitive-session', 't0', 1, 1);
                INSERT INTO lines VALUES (1, 1, 1, 1, 'remotehosts --roadblock-passwd=line-secret');
                INSERT INTO lines VALUES (2, 1, 1, 2, '-----BEGIN OPENSSH PRIVATE KEY-----');
                INSERT INTO streams VALUES (2, 'STDERR');
                INSERT INTO lines VALUES (3, 1, 2, 3, 'cHJpdmF0ZS1rZXktcGF5bG9hZC1zZWNyZXQ=');
                INSERT INTO lines VALUES (4, 1, 1, 4, '-----END OPENSSH PRIVATE KEY-----');
                INSERT INTO lines VALUES (5, 1, 2, 5, 'stderr startup completed');
                INSERT INTO lines VALUES (6, 1, 1, 6, 'private-key-material');
                """
            )
        self.server.operations.log_db = database

        def call_tool(name, arguments, request_id):
            return self.request(
                "POST",
                "/mcp",
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }),
                self.token,
            )

        for name, arguments in (
            ("list_log_sessions", {}),
            ("get_log_session", {"session_id": "sensitive-session", "offset": 2, "limit": 1}),
            ("search_logs", {"query": ".*", "session_id": "sensitive-session"}),
        ):
            with self.subTest(tool=name):
                status, payload = call_tool(name, arguments, 70)
                self.assertEqual(status, 200)
                serialized = json.dumps(payload)
                for secret in ("command-secret", "line-secret", "private-key-material"):
                    self.assertNotIn(secret, serialized)

        markerless_payload = "cHJpdmF0ZS1rZXktcGF5bG9hZC1zZWNyZXQ="
        for name, arguments in (
            (
                "get_log_session",
                {"session_id": "sensitive-session", "stream": "stderr"},
            ),
            (
                "search_logs",
                {
                    "query": "redacted private key",
                    "session_id": "sensitive-session",
                    "stream": "stderr",
                },
            ),
        ):
            with self.subTest(tool=name, stream="stderr"):
                status, payload = call_tool(name, arguments, 71)
                self.assertEqual(status, 200)
                serialized = json.dumps(payload)
                self.assertNotIn(markerless_payload, serialized)
                self.assertIn("[redacted private key]", serialized)
                if name == "get_log_session":
                    self.assertIn("stderr startup completed", serialized)

        status, raw_secret_search = call_tool(
            "search_logs",
            {
                "query": "cHJpdmF0",
                "session_id": "sensitive-session",
                "stream": "stderr",
            },
            72,
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw_secret_search["result"]["structuredContent"]["matches"], [])

    def test_get_run_logs_bounds_the_serialized_response_resumably(self):
        raw_text = "\0" * 300_000
        self.server.run_manager = Mock()

        def read_logs(job_id, offset, limit):
            chunk = raw_text[offset : offset + limit]
            next_offset = offset + len(chunk.encode("utf-8"))
            return {
                "job_id": job_id,
                "offset": offset,
                "next_offset": next_offset,
                "complete": next_offset == len(raw_text),
                "text": chunk,
            }

        self.server.run_manager.get_logs.side_effect = read_logs
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 43,
            "method": "tools/call",
            "params": {
                "name": "get_run_logs",
                "arguments": {
                    "mcp_job_id": "large-log-job",
                    "offset": 0,
                    "limit": 1_048_576,
                },
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertLessEqual(
            len(json.dumps(payload, separators=(",", ":")).encode("utf-8")),
            MAX_LOG_RESPONSE_BYTES,
        )
        structured = payload["result"]["structuredContent"]
        self.assertEqual(structured["next_offset"], len(structured["text"].encode("utf-8")))
        self.assertGreater(structured["next_offset"], 0)
        self.assertLess(structured["next_offset"], len(raw_text))
        self.assertFalse(structured["complete"])
        self.assertGreater(self.server.run_manager.get_logs.call_count, 1)

    def test_non_string_paths_return_json_rpc_errors(self):
        for tool_name in ("validate_run", "start_run"):
            arguments = {"path": None}
            if tool_name == "start_run":
                arguments["idempotency_key"] = "path-type"
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            })
            status, payload = self.request("POST", "/mcp", body, self.token)
            self.assertEqual(status, 200)
            self.assertEqual(payload["error"]["code"], -32602)

    def test_missing_summary_job_id_returns_json_rpc_error(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "get_run_summary", "arguments": {}},
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)

    def test_oversized_idempotency_key_is_rejected_by_tool_schema(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 91,
            "method": "tools/call",
            "params": {
                "name": "start_run",
                "arguments": {
                    "idempotency_key": "k" * 257,
                    "document": {"benchmarks": []},
                },
            },
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32602)
        self.assertIn("idempotency_key", payload["error"]["message"])

    def test_oversized_jsonrpc_id_is_rejected_without_echoing_it(self):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": "i" * (MAX_JSONRPC_ID_BYTES + 1),
            "method": "ping",
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertIsNone(payload["id"])
        self.assertEqual(payload["error"]["code"], -32600)

    def test_tool_response_envelope_is_bounded(self):
        self.server.operations.crucible_info = Mock(
            return_value={"payload": "x" * MAX_MCP_RESPONSE_BYTES}
        )
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": "bounded-response",
            "method": "tools/call",
            "params": {"name": "crucible_info", "arguments": {}},
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertLess(len(json.dumps(payload).encode("utf-8")), MAX_MCP_RESPONSE_BYTES)

    def test_get_run_summary_passes_request_id_to_response_bound(self):
        self.server.run_manager = Mock()
        expected = {
            "job_id": "job-1",
            "result_status": "available",
            "summary": {"run": "complete"},
        }
        self.server.run_manager.get_summary.return_value = expected
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": "summary-request",
            "method": "tools/call",
            "params": {
                "name": "get_run_summary",
                "arguments": {"mcp_job_id": "job-1"},
            },
        })

        status, payload = self.request("POST", "/mcp", body, self.token)

        self.assertEqual(status, 200)
        self.assertEqual(
            payload["result"]["structuredContent"],
            expected,
        )
        self.server.run_manager.get_summary.assert_called_once_with(
            "job-1", request_id="summary-request"
        )

    def test_tool_audit_records_tool_name_and_generated_job_id(self):
        audit_path = Path(self.directory.name) / "audit.jsonl"
        self.server.audit = AuditLogger(audit_path)
        self.server.run_manager = Mock()
        job = Job(
            mcp_job_id="generated-job",
            idempotency_key="delete-key",
            request_hash="hash",
            state=JobState.QUEUED,
            result_status=ResultStatus.NOT_AVAILABLE,
            operation="delete_indexed_result",
        )
        self.server.run_manager.submit_indexed_deletion.return_value = (job, True)
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 15,
            "method": "tools/call",
            "params": {
                "name": "delete_indexed_result",
                "arguments": {"idempotency_key": "delete-key", "run": "run-1"},
            },
        })
        status, payload = self.request("POST", "/mcp", body, self.token)
        self.assertEqual(status, 200)
        self.assertNotIn("error", payload)
        record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["operation"], "delete_indexed_result")
        self.assertEqual(record["job_id"], "generated-job")


class TestOriginValidation(unittest.TestCase):
    @staticmethod
    def handler(origin="https://ui.example:443"):
        handler = object.__new__(MCPHandler)
        handler.headers = {
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Authorization, Content-Type",
        }
        handler.path = "/mcp"
        handler.server = Mock(
            tls_enabled=True,
            bind_host="0.0.0.0",
            server_port=8889,
            allowed_origins=("https://ui.example:443",),
        )
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        return handler

    def test_audit_write_redacts_client_controlled_operation_and_job_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audit_path = root / "audit.jsonl"
            handler = self.handler()
            handler.client_address = ("127.0.0.1", 12345)
            handler.server.audit = AuditLogger(audit_path)
            handler.server.operations = CrucibleOperations(
                root, InputPolicy([root / "inputs"])
            )
            operation_secret = "notification-operation-secret"
            job_secret = "ghp_" + "A" * 36

            MCPHandler._audit(
                handler,
                f"password={operation_secret}",
                "denied",
                job_id=job_secret,
            )

            record = json.loads(audit_path.read_text(encoding="utf-8"))
            self.assertNotIn(operation_secret, json.dumps(record))
            self.assertNotIn(job_secret, json.dumps(record))
            self.assertEqual(record["operation"], "password=[redacted]")
            self.assertEqual(record["job_id"], "[redacted]")

    def test_wildcard_bind_accepts_allowlisted_origin_on_another_port(self):
        handler = self.handler()

        self.assertTrue(MCPHandler._origin_allowed(handler))

    def test_https_origin_omitted_port_matches_listener_port_443(self):
        handler = self.handler("https://mcp.example")
        handler.server.bind_host = "mcp.example"
        handler.server.server_port = 443

        self.assertTrue(MCPHandler._origin_allowed(handler))

    def test_wildcard_origin_normalizes_explicit_default_port(self):
        handler = self.handler("https://ui.example")

        self.assertTrue(MCPHandler._origin_allowed(handler))

    def test_allowlisted_origin_receives_cors_preflight_headers(self):
        handler = self.handler()

        MCPHandler.do_OPTIONS(handler)

        handler.send_response.assert_called_once_with(204)
        headers = dict(call.args for call in handler.send_header.call_args_list)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "https://ui.example:443")
        self.assertEqual(headers["Access-Control-Allow-Methods"], "POST")
        self.assertIn("Authorization", headers["Access-Control-Allow-Headers"])


class TestGracefulShutdown(unittest.TestCase):
    def make_listener(self, root: Path) -> GracefulThreadingHTTPServer:
        server = GracefulThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
        server.token_path = root / "token"
        server.jobs = JobStore(root / "jobs.db")
        crucible_home = Path(os.environ.get("CRUCIBLE_HOME", Path.cwd()))
        server.operations = CrucibleOperations(
            crucible_home,
            InputPolicy([root / "inputs"]),
            run_root=root / "runs",
        )
        server.ssh_identity_profiles = SSHIdentityProfiles(root / "ssh-profiles.json")
        server.ssh_profile_import_root = root / "ssh-key-import"
        server.ssh_profile_import_root.mkdir()
        server.max_request_bytes = 1024 * 1024
        return server

    def test_listener_classes_never_join_request_workers(self):
        listener_classes = (
            GracefulThreadingHTTPServer,
            IPv6ThreadingHTTPServer,
            TLSHTTPServer,
            TLSIPv6ThreadingHTTPServer,
        )
        for listener_class in listener_classes:
            with self.subTest(listener_class=listener_class.__name__):
                self.assertTrue(listener_class.daemon_threads)
                self.assertFalse(listener_class.block_on_close)

    def test_in_flight_worker_does_not_delay_listener_close(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server = self.make_listener(root)
            serve_thread = threading.Thread(target=server.serve_forever, daemon=True)
            serve_thread.start()
            baseline_thread_names = {
                thread.name for thread in threading.enumerate() if thread.is_alive()
            }
            client = None
            completed = threading.Event()

            def close_listener():
                server.shutdown()
                server.server_close()
                completed.set()

            try:
                client = socket.create_connection(
                    ("127.0.0.1", server.server_port), timeout=5
                )
                client.sendall(b"GET /health HTTP/1.")
                self._wait_for_new_thread(baseline_thread_names)

                closer = threading.Thread(target=close_listener, daemon=True)
                closer.start()
                self.assertTrue(
                    completed.wait(timeout=2),
                    "server_close blocked on an in-flight request worker",
                )
            finally:
                if client is not None:
                    client.close()
                server.jobs.close()
                serve_thread.join(timeout=5)

    def test_sigterm_stops_namespace_pid1_listener_quickly(self):
        if os.name != "posix":
            self.skipTest("PID namespaces require Linux")
        if shutil.which("unshare") is None:
            self.skipTest("unshare is unavailable")
        probe = subprocess.run(
            [
                "unshare", "--user", "--map-root-user", "--pid", "--fork",
                "--mount-proc", "true",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if probe.returncode != 0:
            self.skipTest("unprivileged user namespaces are unavailable")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = root / "inputs"
            runs = root / "runs"
            import_root = root / "ssh-import"
            for directory_path in (inputs, runs, import_root):
                directory_path.mkdir()
            token_path = root / "token"
            token = rotate_token(token_path)
            stderr_path = root / "listener.stderr"
            mcp_root = Path(__file__).resolve().parents[1]
            free_port_socket = socket.socket()
            free_port_socket.bind(("127.0.0.1", 0))
            port = free_port_socket.getsockname()[1]
            free_port_socket.close()

            environment = os.environ.copy()
            environment["PYTHONPATH"] = str(mcp_root) + os.pathsep + environment.get(
                "PYTHONPATH", ""
            )
            command = [
                "unshare", "--user", "--map-root-user", "--pid", "--fork",
                "--mount-proc",
                sys.executable, "-m", "crucible_mcp.server",
                "--bind", "127.0.0.1",
                "--port", str(port),
                "--token-file", str(token_path),
                "--database", str(root / "jobs.db"),
                "--crucible-home", str(root),
                "--controller-image", "crucible-mcp-sigterm-test",
                "--input-root", str(inputs),
                "--run-root", str(runs),
                "--audit-log", str(root / "audit.jsonl"),
                "--ssh-profile-catalog", str(root / "profiles.json"),
                "--ssh-profile-import-root", str(import_root),
                "--ssh-agent-socket", str(root / "agent.sock"),
                "--host-bridge-socket", str(root / "host-bridge.sock"),
            ]

            stderr_file = open(stderr_path, "wb")
            process = subprocess.Popen(
                command,
                env=environment,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
            )
            listener_pid = None
            try:
                listener_pid = self._namespace_child_pid(process, stderr_path)
                status = Path(f"/proc/{listener_pid}/status").read_text()
                nspid_line = next(
                    (
                        line
                        for line in status.splitlines()
                        if line.startswith("NSpid:")
                    ),
                    "",
                )
                self.assertTrue(
                    nspid_line, "kernel did not report the listener namespace PID"
                )
                self.assertEqual(
                    nspid_line.split()[-1],
                    "1",
                    "listener is not PID 1 in its PID namespace",
                )
                self._wait_for_listener_health(process, port, token, stderr_path)

                os.kill(listener_pid, signal.SIGTERM)
                started = time.monotonic()
                try:
                    returncode = process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.fail(
                        "SIGTERM did not stop the PID-1 listener within 5 seconds"
                    )
                elapsed = time.monotonic() - started
                self.assertEqual(
                    0, returncode, "graceful shutdown did not complete normally"
                )
                self.assertLess(
                    elapsed,
                    5.0,
                    "SIGTERM stop exceeded the safe portion of Podman's 10-second timeout",
                )
            finally:
                try:
                    if process.poll() is None:
                        process.kill()
                except OSError:
                    pass
                if listener_pid is not None:
                    try:
                        os.kill(listener_pid, signal.SIGKILL)
                    except OSError:
                        pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                stderr_file.close()

    def test_sigterm_during_reconciliation_stops_namespace_pid1_listener_quickly(self):
        if os.name != "posix":
            self.skipTest("PID namespaces require Linux")
        if shutil.which("unshare") is None:
            self.skipTest("unshare is unavailable")
        probe = subprocess.run(
            [
                "unshare", "--user", "--map-root-user", "--pid", "--fork",
                "--mount-proc", "true",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if probe.returncode != 0:
            self.skipTest("unprivileged user namespaces are unavailable")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = root / "inputs"
            runs = root / "runs"
            import_root = root / "ssh-import"
            for directory_path in (inputs, runs, import_root):
                directory_path.mkdir()
            token_path = root / "token"
            token = rotate_token(token_path)
            marker_path = root / "reconcile-started"
            stderr_path = root / "listener.stderr"
            mcp_root = Path(__file__).resolve().parents[1]
            free_port_socket = socket.socket()
            free_port_socket.bind(("127.0.0.1", 0))
            port = free_port_socket.getsockname()[1]
            free_port_socket.close()

            environment = os.environ.copy()
            environment["PYTHONPATH"] = str(mcp_root) + os.pathsep + environment.get(
                "PYTHONPATH", ""
            )
            environment["CRUCIBLE_MCP_TEST_RECONCILE_READY"] = str(marker_path)
            child_code = (
                "import os, time\n"
                "from pathlib import Path\n"
                "from crucible_mcp import server\n"
                "def reconciling(self, *, should_stop=lambda: False):\n"
                "    Path(os.environ['CRUCIBLE_MCP_TEST_RECONCILE_READY']).write_text('')\n"
                "    deadline = time.monotonic() + 10\n"
                "    while not should_stop():\n"
                "        if time.monotonic() > deadline:\n"
                "            raise RuntimeError('reconciliation stop callback never observed')\n"
                "        time.sleep(0.05)\n"
                "    return []\n"
                "server.RunManager.reconcile = reconciling\n"
                "server.main()\n"
            )
            command = [
                "unshare", "--user", "--map-root-user", "--pid", "--fork",
                "--mount-proc", sys.executable, "-c", child_code,
                "--bind", "127.0.0.1",
                "--port", str(port),
                "--token-file", str(token_path),
                "--database", str(root / "jobs.db"),
                "--crucible-home", str(root),
                "--controller-image", "crucible-mcp-sigterm-test",
                "--input-root", str(inputs),
                "--run-root", str(runs),
                "--audit-log", str(root / "audit.jsonl"),
                "--ssh-profile-catalog", str(root / "profiles.json"),
                "--ssh-profile-import-root", str(import_root),
                "--ssh-agent-socket", str(root / "agent.sock"),
                "--host-bridge-socket", str(root / "host-bridge.sock"),
            ]

            stderr_file = open(stderr_path, "wb")
            process = subprocess.Popen(
                command,
                env=environment,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
            )
            listener_pid = None
            try:
                listener_pid = self._namespace_child_pid(process, stderr_path)
                deadline = time.monotonic() + 5
                while not marker_path.exists():
                    if process.poll() is not None:
                        self.fail(
                            "listener exited before reconciliation: "
                            + stderr_path.read_text(encoding="utf-8", errors="replace")
                        )
                    if time.monotonic() > deadline:
                        self.fail("listener did not enter reconciliation")
                    time.sleep(0.05)

                os.kill(listener_pid, signal.SIGTERM)
                started = time.monotonic()
                try:
                    returncode = process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.fail(
                        "SIGTERM during reconciliation did not stop the PID-1 listener within 5 seconds"
                    )
                elapsed = time.monotonic() - started
                self.assertEqual(
                    0, returncode, "startup shutdown did not complete normally"
                )
                self.assertLess(
                    elapsed,
                    5.0,
                    "startup SIGTERM exceeded the safe portion of Podman's stop timeout",
                )
            finally:
                try:
                    if process.poll() is None:
                        process.kill()
                except OSError:
                    pass
                if listener_pid is not None:
                    try:
                        os.kill(listener_pid, signal.SIGKILL)
                    except OSError:
                        pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                stderr_file.close()

    def _namespace_child_pid(
        self, process: subprocess.Popen, stderr_path: Path
    ) -> int:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail(
                    "listener wrapper exited early: "
                    + stderr_path.read_text(encoding="utf-8", errors="replace")
                )
            for status_path in Path("/proc").glob("[0-9]*/status"):
                try:
                    status_text = status_path.read_text()
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
                ppid = next(
                    (
                        line.split()[1]
                        for line in status_text.splitlines()
                        if line.startswith("PPid:")
                    ),
                    None,
                )
                if ppid == str(process.pid):
                    return int(status_path.parts[-2])
            time.sleep(0.02)
        self.fail("listener wrapper did not expose its namespaced child")

    def _wait_for_listener_health(
        self,
        process: subprocess.Popen,
        port: int,
        token: str,
        stderr_path: Path,
    ) -> None:
        last_error = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail(
                    "listener exited before becoming healthy: "
                    + stderr_path.read_text(encoding="utf-8", errors="replace")
                )
            connection = None
            try:
                connection = HTTPConnection("127.0.0.1", port, timeout=1)
                connection.request(
                    "GET", "/health", headers={"Authorization": f"Bearer {token}"}
                )
                response = connection.getresponse()
                body = json.loads(response.read())
                if response.status == 200 and body.get("status") == "ok":
                    return
                last_error = f"health returned HTTP {response.status}: {body}"
            except (OSError, ValueError) as exc:
                last_error = str(exc)
            finally:
                if connection is not None:
                    connection.close()
            time.sleep(0.05)
        self.fail(f"listener did not become healthy: {last_error}")

    def _wait_for_new_thread(self, baseline_thread_names: set[str]) -> None:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            alive_thread_names = {
                thread.name
                for thread in threading.enumerate()
                if thread.is_alive() and thread.name not in baseline_thread_names
            }
            if alive_thread_names:
                return
            time.sleep(0.01)
        self.fail("listener worker did not attach to the stalled request")


if __name__ == "__main__":
    unittest.main()
