# How Services Work

This document explains how crucible manages its supporting
services — the infrastructure containers that provide
synchronization, result storage, result browsing, and container
image building.

For how the image-sourcing service builds images, see
[how-image-sourcing-works.md](how-image-sourcing-works.md).
For how roadblock uses the valkey service, see
[how-roadblock-works.md](how-roadblock-works.md).
For how the controller image contains these services, see
[how-the-controller-image-works.md](how-the-controller-image-works.md).
For how crucible captures command output, see
[how-the-logger-works.md](how-the-logger-works.md).

## Overview

Crucible runs several supporting services as podman containers.
These services provide the infrastructure that benchmark
execution depends on:

- **valkey** — Redis-compatible backend for roadblock
  synchronization
- **opensearch** — Result indexing and search engine
- **cdm-server** — CDM query API server for result analysis
- **httpd** — Web UI for browsing results and logs
- **image-sourcing** — Container image builder for engine images
- **ssh-agent** — Crucible-managed SSH identity agent for endpoint profiles
- **mcp-server** — Authenticated MCP interface for Crucible operations

Services are managed via `crucible start <service>` and
`crucible stop <service>`; configurable service settings are in
`config/services.json`. They run as long-lived detached
containers that persist across multiple benchmark runs.

## The services

### Valkey

Valkey is a Redis-compatible in-memory data store that serves
as the backend for roadblock synchronization. Every roadblock
barrier and message exchange flows through Valkey's Redis
streams. It runs on port 6379 with per-instance password
authentication.

An optional valkey monitor container can be enabled for
debugging. It runs the roadblock `redis-monitor.py` utility
to observe valkey traffic in real time.

`crucible start valkey` serializes concurrent callers with a
start lock, protects password generation and monitor startup under that
lock, and waits for an authenticated `PING` to succeed before returning
success. If an already-running container cannot authenticate or respond,
the command returns nonzero.

### OpenSearch

OpenSearch stores and indexes benchmark results, enabling
search and analysis. It supports multiple instances for
different CDM versions — for example, a local instance for
the latest CDM format and a remote instance for an older
format.

OpenSearch runs with dynamically calculated JVM heap size
(half of system memory, capped at 32GB) and waits for
cluster health to reach at least "yellow" status before
accepting connections.

`crucible start opensearch` serializes concurrent callers with a
start lock and holds that lock until the local cluster reports
"yellow" or "green". If an already-running container does not become
healthy within the startup timeout, the command returns nonzero instead
of treating Podman's running state as readiness.

### CDM server

The CDM (Common Data Model) server provides a query API and
web-based dashboard for analyzing benchmark results stored in
OpenSearch. The dashboard is a React application that provides
search, comparison, and deep-dive views for exploring result
data across runs, iterations, and metrics. The CDM server
automatically starts when OpenSearch starts and stops when
OpenSearch stops. It connects to all configured query-from
OpenSearch instances.

CDM server start and stop operations share a lifecycle lock, so
concurrent callers cannot race container creation, port selection, or
the unhealthy-container restart path.

### httpd

The Apache HTTP server provides a web UI for browsing
benchmark results, logs, and run artifacts. It serves files
from the crucible result directory (`/var/lib/crucible`) and
includes transparent decompression of `.xz` files for
in-browser viewing.

`crucible start httpd` serializes concurrent callers with a start lock
and waits for an HTTP response before returning success. Any 2xx, 3xx,
or 4xx response confirms that the server is accepting requests; a
transport failure or 5xx response does not.

### Image-sourcing

The source-images-service builds container images for
benchmark and tool engines. It runs per-architecture instances
— one for each CPU architecture that endpoints require. The
native architecture runs locally; non-native architectures
require remote builder hosts.

`crucible start image-sourcing` serializes concurrent callers with a
start lock and holds that lock until each local service reports
`"healthy"`. If an already-running container does not become healthy
within the startup timeout, the command returns nonzero instead of
treating Podman's running state as readiness.

### SSH agent

Crucible runs its managed OpenSSH agent as the host-Podman-managed
`crucible-ssh-agent` controller container. Its socket is stored under
`/run/crucible/ssh-agent/agent.sock`, separate from the persistent profile
catalog and known-hosts files. Crucible mounts the socket read-only into the
MCP service and into trusted profile setup/run-wrapper contexts; workload
commands do not receive the unfiltered socket. No host-side SSH package or
custom socket environment setting is required.
The host-root `/hostfs` bind is not part of the shared container arguments. It
is added to the controller container that executes `crucible run`, where
Rickshaw needs access to files referenced by a host-side run file. One-shot
host-side MCP administration helpers mount only the configured token/database
parent; they use a host-root view only for the unusual case where such a file
is placed directly under `/`. The network-facing MCP listener receives only
its configured data mounts, a read-only managed SSH-agent socket, and a
read-only mount of the local archive root and
`/var/lib/crucible/ssh-identities/import` for its key-import tool. Archive and
unarchive mutations go through the host bridge. The profile catalog storage
holds the agent lifecycle lock, so the agent socket directory stays read-only
to the listener. It does not receive `/root` or `/home`, the host PID
namespace, or privileged container mode.

Host namespace operations are performed by a separate local-only
`crucible-mcp-host-bridge` controller container. It has a private Unix socket
and an allowlist limited to MCP supervisor lifecycle commands and the existing
`crucible start opensearch` path. The bridge is not exposed on the network; the
listener's socket mount is read-only, so it can request approved operations
without replacing the bridge endpoint. Only this helper receives the
privileges needed to enter host namespaces. Stop and restart `mcp-server`
after upgrading so an already-running listener is recreated with the isolated
profile; Crucible rejects an older listener profile rather than silently
claiming it has the new boundary.

Start and stop the service with `crucible start ssh-agent` and
`crucible stop ssh-agent`. MCP startup ensures the agent is running first, and
profile-selected CLI runs start it on demand. Stopping MCP alone leaves the
shared agent running; `crucible stop all` stops MCP before the agent. Loaded
identities live only in agent memory and are lost when the agent stops. Clear
them without stopping the service with `crucible ssh agent clear`.
For direct CLI runs that select an SSH identity profile, Crucible reserves the
agent during run setup and while the workload container uses it. Stopping the
agent or clearing identities is refused while that run is starting or active.
The run wrapper uses the upstream socket only to create run-scoped filtered
proxies. Before Rickshaw starts, a private mount namespace hides both mounted
paths to the upstream socket from the workload; the workload receives only the
selected profile proxies.

### MCP server

The MCP server provides an authenticated interface for discovery,
validation, run submission, post-processing, indexing, status polling,
bounded logs, and result summaries. It is disabled for `crucible start all`
by default and can be
enabled in `config/services.json`:

```json
{
    "mcp-server": {
        "enabled": true,
        "bind": "127.0.0.1",
        "port": 8889,
        "transport": "streamable-http",
        "token-file": "/etc/crucible/mcp-server.token",
        "database": "/var/lib/crucible/mcp/jobs.db",
        "input-root": "/var/lib/crucible/mcp/inputs",
        "max-inline-bytes": 1048576,
        "max-run-file-bytes": 1048576,
        "cdm-readiness-timeout": 60,
        "audit-log": "/var/lib/crucible/logs/mcp-audit.jsonl",
        "audit-max-bytes": 10485760,
        "audit-retained-files": 5
    }
}
```

`tls-cert` and `tls-key` are optional. Localhost HTTP is the default. A
non-local bind must configure both PEM files; they must be regular,
root-owned files with mode `0600`, and the service will require HTTPS.
Wildcard binds such as `0.0.0.0` and `::` must also configure
`allowed-origins`, containing the complete HTTPS origins that browser clients
may use.

The service requires a bearer token for every request, including localhost
requests. The default implementation accepts localhost binding over HTTP.
Remote binding requires the configured TLS certificate and key. The token file
is root-owned with mode `0600`, and MCP job state is stored in SQLite at the
configured database path.

The MCP service depends on Crucible's managed `ssh-agent` service. Starting
MCP ensures the agent is running first and passes its stable
`/run/crucible/ssh-agent/agent.sock` socket to the server. There is no
host-agent socket setting to configure, and starting the agent does not require
installing SSH or Python packages on the host. A selected profile with an
unavailable key fails rather than silently falling back; without an endpoint
profile selector, existing ambient authentication behavior remains in effect.
Keys imported into the agent remain in memory until explicitly cleared or the
agent stops. Stopping `mcp-server` alone leaves the shared agent running;
`crucible stop all` stops MCP before its agent dependency. Profile and
known-host administration use the `crucible ssh` CLI and execute in the
controller container as described in
[how endpoints work](how-endpoints-work.md#ssh-identity-profiles-and-host-key-trust).

#### MCP TLS certificates

For development or isolated testing, create a self-signed certificate with
Subject Alternative Names matching the address clients will use. For example,
for a server named `crucible-mcp.example.test`:

```bash
sudo install -d -m 0700 /etc/crucible/mcp
sudo openssl req -x509 -newkey rsa:4096 -sha256 -nodes \
    -days 30 \
    -keyout /etc/crucible/mcp/server.key \
    -out /etc/crucible/mcp/server.crt \
    -subj '/CN=crucible-mcp.example.test' \
    -addext 'subjectAltName=DNS:crucible-mcp.example.test'
sudo chown root:root /etc/crucible/mcp/server.crt /etc/crucible/mcp/server.key
sudo chmod 0600 /etc/crucible/mcp/server.crt /etc/crucible/mcp/server.key
```

For an IP-based client connection, use an IP Subject Alternative Name instead,
for example `-addext 'subjectAltName=IP:192.0.2.10'`. Clients must explicitly
trust the self-signed certificate; do not disable certificate verification in
normal client configuration. The `--insecure` option used by Crucible's local
startup readiness probe only verifies that the configured service is reachable;
it does not change client-side TLS requirements.

For production or shared environments, use a certificate issued by the
organization's trusted CA and include every DNS name or IP address used by MCP
clients in the certificate's Subject Alternative Name extension. Install the
certificate and private key at the configured paths, set both `tls-cert` and
`tls-key`, and ensure the client trusts the issuing CA. The private key must
remain root-owned with mode `0600`; do not place it in a URL, command-line
argument, or client configuration distributed to users.

Certificate rotation is performed by replacing the certificate and key as a
matched pair, preserving ownership and permissions, then restarting
`mcp-server` during a maintenance window. Existing connections may complete,
but new connections will use the replacement certificate. Keep the old
certificate trusted until all clients have reconnected with the new one.

Rotate the MCP bearer token with the root-only Crucible command:

```bash
sudo crucible mcp rotate-token
```

The command refuses to rotate while MCP jobs are active, atomically replaces
the root-owned `token-file`, and restarts MCP when it was already running so
the container receives the replacement token. It does not print the token.

See the [OpenSSL `req` documentation](https://docs.openssl.org/3.2/man1/openssl-req/)
for certificate-request options and your organization's certificate-authority
documentation for production issuance, renewal, and trust-distribution
procedures.

MCP-owned jobs prevent service shutdown while they are queued, running,
post-processing, indexing, or awaiting recovery. This protects jobs that are
not represented by an active Rickshaw container.

The MCP process stores job state in SQLite, while each active job runs under a
detached, host-Podman-managed supervisor container. This lets the job continue
if the MCP service process restarts; on startup MCP reattaches to the
supervisor or reconciles the durable outcome written in the job directory.
While waiting for a supervisor, MCP continues reading lifecycle events and
checks for that durable outcome even if the host `podman wait` request has not
returned. Before finalizing from an outcome while `podman wait` is still
pending, MCP confirms the supervisor has exited or disappeared. A run's
`completed` event records its correlation identifiers and allows MCP to
backfill them from the result summary, but the supervisor outcome supplies the
exit status used for terminal job state. This lets MCP finish a run without
requiring a service restart while preserving recovery behavior when the
outcome is missing. Closing the bridge client's one-shot request also cancels
and reaps its host-side command, so an abandoned `podman wait` does not outlive
the completed job.
The host bridge starts and observes these supervisors through the host Podman
engine. Each supervisor uses the configured controller image and mounts only
the job's supervision directory and Crucible checkout. It invokes the Crucible
CLI in the host mount, network, and cgroup namespaces with the host root. This
includes `crucible run`, local post-processing and indexing, archive and
unarchive, and indexed-result deletion. The CLI therefore sees the same
Crucible checkout, configuration, filesystem, and Podman store as a host CLI
invocation; the job supervisor does not create a nested Podman store.
The supervisor container itself uses the same fixed `crucible-mcp.slice`
cgroup parent. Its own transient cgroup is therefore a child of that durable
slice rather than an owner of service lifetimes or bind mounts.
Dependencies are started by that host-side CLI process and use the normal
readiness checks. Containers created by an MCP host-side CLI process use the
fixed `crucible-mcp.slice` cgroup parent (passed as
`CRUCIBLE_MCP_CGROUP_PARENT`) with `--cgroups=no-conmon`. The service remains
in the durable slice while its `conmon` monitor is not tied to the transient
supervisor cgroup, so both the service and monitor outlive the supervisor and
host bridge containers. `systemctl status crucible-mcp.slice` shows the slice
while any service is running. Host service containers remain running after a
job completes and can be stopped through normal host service management. Only
the separate host bridge and per-job supervisor containers require host
namespace access; the MCP listener itself does not.

#### MCP tools

The MCP endpoint is available at `http[s]://<bind>:<port>/mcp`, depending on
whether TLS is configured. Every request
requires the bearer token from `token-file`. Tool discovery is available
through the standard `tools/list` request; the current interface is:

| Tool | Purpose |
| --- | --- |
| `crucible_info` | Report the MCP contract version and supported capabilities. |
| `list_ssh_identity_profiles` | List SSH profile names, versions, and availability without exposing fingerprints, private keys, agent details, or socket paths. |
| `import_ssh_identity_profile` | Load a key from `/var/lib/crucible/ssh-identities/import` into the managed agent and bind it to a profile; key bytes and passphrases are never tool arguments. Other host paths are rejected; encrypted keys require the interactive CLI import. |
| `list_tools` | List installed Crucible tools and their credential-redacted metadata. |
| `list_endpoints` | List installed endpoint types, schemas, and coarse capabilities; credential-like schema descriptions are redacted. It does not discover configured or reachable targets; callers supply target-specific endpoint configuration. |
| `list_active_runs` | List active MCP jobs, including runs and maintenance operations, with cursor pagination; credential-like text in job metadata and errors is redacted. |
| `list_benchmarks` | List installed benchmarks and credential-redacted metadata. |
| `list_userenvs` | List official and external userenv definitions when no category flag is true. If one or more of `official`, `external`, or `deprecated` is true, return only the selected categories. Reports labels, pull-token requirements, aliases, CI exclusions, and external source repos; it does not establish benchmark compatibility or image buildability. |
| `list_local_runs` | List local run artifacts from approved run roots with bounded responses and offset pagination. |
| `get_local_run_summary` | Read a completed result summary with credential-like fields redacted. |
| `get_local_run_metadata` | Read rickshaw run metadata from an approved local run artifact. |
| `list_run_artifacts` | List metadata for approved artifacts in a local run. |
| `get_run_artifact` | Read a bounded, credential-redacted UTF-8 slice of an approved text artifact. |
| `list_local_archives` | List local run archives without accessing remote archive backends. |
| `archive_local_run` | Archive an approved local run and remove the live run after success. |
| `unarchive_local_run` | Restore a local run archive into the approved run root. |
| `describe_benchmark` | Return credential-redacted metadata for one installed benchmark, including accepted parameter validation rules from `multiplex.json` when available. |
| `validate_run` | Validate an inline run document or an approved run-file path. |
| `prepare_run` | Build a bounded, side-effect-free plan showing benchmark expansion, samples, tools, and static topology; optionally persist an expiring plan handle. |
| `render_run` | Render pages of redacted structural details omitted from a persisted `prepare_run` response, after revalidating its handle and the supplied input. |
| `estimate_run` | Return derived run counts and runtime-confidence information without executing the run. |
| `start_run` | Submit an asynchronous, idempotent Crucible run; optionally verify a `prepare_run` digest or durable plan handle. |
| `postprocess_local_run` | Post-process an approved local run directory asynchronously. |
| `index_local_run` | Generate CDM documents and index an approved local run directory asynchronously. |
| `delete_indexed_result` | Delete one indexed CDM result without deleting its local run artifacts. |
| `list_local_run_tags` | List tags from an approved local run result. |
| `add_local_run_tags` | Add or replace tags in an approved local run result. |
| `remove_local_run_tags` | Remove named tags from an approved local run result. |
| `get_run_status` | Poll lifecycle state, local summary status, and the last observed indexed-query readiness for a submitted run; credential-like text in job metadata and errors is redacted. |
| `get_run_logs` | Read a bounded, credential-redacted slice of runner output; pagination offsets refer to raw log bytes, and the response reports `redacted` plus the number of affected `redacted_lines`. |
| `get_run_summary` | Retrieve a credential-redacted summary of a completed submitted run when the serialized MCP response fits the 1 MiB response budget. |
| `list_indexed_results` | Search historical indexed result run IDs through CDM. |
| `get_indexed_result` | Retrieve structured metadata for one historical indexed run. Set `include_metric_types` to true to include types grouped by source. |
| `list_indexed_periods` | List every primary period and sample associated with an indexed run. |
| `get_indexed_metric` | Query indexed metric data for a historical run with bounded range and resolution options; credential-like text fields are redacted. |
| `list_log_sessions` | List recent logger sessions without returning their full contents; command metadata is credential-redacted and oversized command strings are omitted. |
| `get_log_info` | Return aggregate counts from the logger database. |
| `get_log_session` | Read a bounded, credential-redacted structured slice of one logger session with optional stream and regex filters. |
| `search_logs` | Search logger lines across sessions with bounded regex, stream, and time filters; returned lines, command metadata, and query text are credential-redacted. |
| `search_documentation` | Search curated user-facing documentation; credential-like values in the returned query are redacted. |

Successful MCP responses are limited to 1 MiB after JSON-RPC/MCP serialization.
If a result cannot fit, the tool returns `result_too_large`; narrow the query or
reduce its `limit` where available. Idempotency keys are limited to 256
characters. `list_log_sessions` replaces command strings longer than 4096
characters with a fixed omission marker and sets `command_truncated: true`.

`get_run_status` includes `cdm_run_id` when the result summary identifies one
unique CDM run. If the summary contains multiple run IDs, select the desired ID
from the summary rather than relying on an arbitrary status value.

Indexed-result query tools limit each run ID to 4096 UTF-8 bytes. For
`list_indexed_results`, this limit applies to each comma-separated ID, and an
oversized ID is rejected before the MCP server starts CDM services. While a run
is active and its CDM ID is not yet attached to the job, readiness observations
are retained for up to 24 hours, with a combined limit of 1000 IDs and 1 MiB of
UTF-8 ID data. When either capacity is reached, the oldest observations are
evicted first.

In `get_run_status`, `result_status` describes the local result-summary
artifact only: `available` means the summary can be read, not that CDM-backed
queries are ready. `indexed_query_status` is tracked separately as
`not_checked`, `ready`, or `unavailable`; `indexed_query_checked_at` records
when an indexed query last observed that state. A run-scoped indexed query
updates these fields for the matching MCP job. Status polling itself does not
start services or probe CDM, and the indexed-query state is only the last
observation—not a guarantee that the service is still available. Indexed tools
continue to return an actionable error if OpenSearch/CDM cannot be started or
reached.

For discovery, `get_indexed_result` returns `metric_sources` by default. With
`include_metric_types` enabled it also returns `metric_inventory`, an array
of objects containing `source` and `types`. One extra CDM request covers up to
256 sources. An empty list of types records an empty inventory for that source,
not a measurement of zero. Inconsistent source and type arrays return
`invalid_result_response`. The normal MCP response limit still applies.

CDM query errors include the HTTP status and a recognized CDM code when
available in `details`. When CDM reports `PERIOD_NOT_FOUND`, the tool returns
`period_not_found`. Metric queries always include the run, so a missing
period may also yield a generic failure. Invalid and oversized requests return
`invalid_metric_query` and `result_too_large` respectively. HTTP 500 with
`METRIC_QUERY_FAILED` returns `metric_query_failed` and leaves readiness
unchanged. Check the run's metric inventory, period and breakout before retrying.
A service outage returns `result_query_failed`. Error bodies and internal
service URLs are omitted.

`get_run_logs` redacts affected line fragments without suppressing unrelated
lines in the same page. Its `redacted` flag and `redacted_lines` count describe
redaction within that response page; offsets and `next_offset` remain based on
the original log bytes, not the rendered text.

`validate_run` is intentionally limited to Crucible run documents: clients can
validate an inline run document or an approved run-file path. The CLI's other
validation types—such as multiplex, workshop, tool metadata, repository,
service, and registry configuration—remain CLI-only because they support
benchmark/tool development or host administration rather than normal MCP run
execution.

`validate_run` checks Crucible's run-file schema and installed benchmark names;
it does not expand benchmark parameters. `describe_benchmark` exposes each
benchmark's bounded `parameter_validation.rules` from its `multiplex.json`,
including the parameter names and accepted patterns. `prepare_run` performs
the canonical parameter expansion and reports confirmed value mismatches with
code `invalid_parameter`, the benchmark name, and a pointer back to those
rules. Other expansion failures retain their error classification without
returning raw exception detail. Run-schema, tool-schema, and parameter-error
responses do not echo rejected values, since run-file values can contain
credentials.

Credential-like content in installed benchmark, tool, and endpoint descriptive
metadata is redacted before discovery responses are returned. Endpoint names
containing recognized credential-like values are omitted, and redacted schema
metadata makes endpoint discovery report `complete: false`. Indexed result IDs,
run metadata, period identifiers, and metric text fields are redacted while
numeric measurements are preserved. Tool argument validation errors do not echo rejected
instances, and credential-like text in operation errors and job status
messages is redacted before it is returned. Audit records redact
credential-like text in operation labels and caller-supplied job IDs before
persistence.
Local run and archive discovery omits entries when a recognized credential-like
value appears in their names or paths; credential-shaped run IDs are omitted
from local run listings as well.

By default, `prepare_run` and `estimate_run` are read-only planning operations. They reuse
Rickshaw's canonical parameter-expansion rules through the installed planning
library, return bounded parameter prefixes with exact cardinalities, and honor
client-supplied ceilings for parameter sets, engine IDs, tool entries, and
serialized response bytes. They do not
create run directories, generate credentials, contact endpoints, start
containers, write CDM data, or execute benchmark runtime helpers. Runtime
duration is reported as unavailable unless a future trusted static source is
provided; neither operation predicts benchmark performance. To bound planning
work, Crucible accepts at most 100 benchmark occurrences and rejects requests
whose requested parameter-set ceiling would allow more than 100,000 aggregate
expansions or 1,000,000 aggregate parameter entries; reduce the client-supplied
ceiling or split the workload when the `planning_limit` error is returned. The
planner tools require the companion planner APIs from the managed Rickshaw and
Multiplex checkouts. Those repositories follow their configured upstream
branches until the planner commits are published as fetchable release targets;
when the APIs are absent, the tools return `planner_unavailable` rather than
silently using an unrelated globally installed package.

After inspecting a run with `prepare_run`, a client can pass the returned
`input_digest` as `plan_digest` to `start_run`. Crucible re-plans the submitted
input immediately before launch, rejects a changed document with `stale_plan`,
and stores the verified digest and bounded plan summary on the asynchronous job
for later status polling. Existing digest-only clients remain supported.

For a durable plan reference, call `prepare_run` with `persist: true`. Crucible
returns an opaque `plan_handle` and `expires_at`; the default `persist: false`
does not write plan metadata. The client must still provide the same document
or an approved path to `start_run`. A handle is created only when validation
succeeds; invalid plans return their bounded validation result without a
handle. Before queuing, Crucible checks the authenticated caller fingerprint,
expiration, canonical input digest, planner contract, installed component
versions, effective planning limits, and a fresh fingerprint of the bounded
plan. A changed plan returns `stale_plan_handle`, an expired owned handle
returns `expired_plan_handle`, and unknown or foreign handles return the same
`invalid_plan_handle` error.
If Crucible cannot fingerprint an installed component, it returns
`component_version_unavailable` with the component and failing stage. Check the
MCP service account's access to that checkout, its Git metadata, and its files;
the service log includes the redacted underlying diagnostic.

When `prepare_run` omits detail prefixes to fit its response-byte limit, use
`render_run` with that handle and the same document or approved path to inspect
the remaining details materialized under the saved planning limits. Pass each
page's `next_cursor` back with the same input and handle until `complete` is
true. The response reports each section's exact cardinality when available,
available-item count, planner truncation, and whether the section was omitted
from the original prepare response. Planner truncation remains visible when
more items exist beyond the saved parameter-set, engine-ID, or tool-entry
limits. Page item count and response bytes have separate bounds; a section
summary or one detail item that cannot fit returns `result_too_large`.
Rendering re-plans and revalidates ownership, expiry, input digest, planner
contract, installed component versions, effective limits, and plan fingerprint
on every page. It is read-only and does not queue or execute a run. Handles and
cursors remain usable across a service restart while the handle is live.

Handles expire one hour after creation, remain reusable until then, and
identical persisted preparations by the same caller reuse their live handle.
The SQLite job database retains at most 1,000 live handles globally; handle
operations clean up expired rows and do not evict live rows. Handle records
contain fingerprints and bounded metadata only, never a run document or plan
payload. After cleanup, an owner-and-expiry tombstone is retained for 24 hours
so an expired handle continues to return `expired_plan_handle`; older handles
are treated like unknown handles. Token rotation changes the caller fingerprint
and invalidates access to previous handles. `plan_digest` and `plan_handle`
cannot be supplied together; `start_run`'s idempotency key still governs
duplicate submissions.

#### MCP documentation resources

The MCP server also exposes curated user-facing documentation through the
standard MCP resource interface. Clients can use `resources/list` to discover
available documents and `resources/read` to retrieve one by URI. Documentation
resources use URIs such as `crucible://docs/run-files` and are restricted to an
allowlisted set of Markdown files under Crucible's `docs/` directory; arbitrary
filesystem paths are not exposed. Documents within the normal resource size
limit are returned as one resource. Larger allowlisted documents are exposed as
ordered resources such as `crucible://docs/run-files/chunk/1`; reading all
chunks reconstructs the complete document.

The `crucible://docs/agentic-perf-workflow` resource describes the recommended
discovery, validation, execution, processing, and CDM review sequence for
agentic-perf clients.

The `search_documentation` tool is available for clients that support
`resources/read` but do not provide a resource browser. It returns matching
resource metadata, after which the client can retrieve the selected document
with `resources/read`; it does not return document contents itself.

The discovery, result, metric, log, and documentation tools are read-only.
`start_run`, `postprocess_local_run`, `index_local_run`, `delete_indexed_result`,
`archive_local_run`, and `unarchive_local_run` create asynchronous jobs.
The postprocessing and indexing tools accept either an approved run directory
or a completed MCP job ID as their source.
`delete_indexed_result` accepts an indexed run ID and operates only on the
configured OpenSearch/CDM result; it does not remove local run files.
`get_local_run_summary` reads the local `run/result-summary.json` artifact and
does not query CDM. Credential-like fields in local and MCP-job summaries are
redacted before they are returned.
`get_local_run_metadata` reads the local `rickshaw-run.json[.xz]` artifact and
does not query CDM. Credential-like fields are recursively replaced with
`[redacted]` before metadata is returned; this includes passwords, tokens,
credentials, secrets, and authorization fields in compressed and uncompressed
metadata.
`list_run_artifacts` returns only metadata and stable relative paths from the
approved result subtrees: `run/iterations`, `run/tool-data`, `run/sysinfo`, and
`run/opensearch`, plus `run/result-summary.json`. `get_run_artifact` accepts
those returned relative paths but retrieves only bounded UTF-8 text from the
allowlisted subtrees. Redaction inspects the whole text before slicing it.
An approved text file such as `rx-dim-stdout.txt.xz` can also be read as
a single XZ stream. The inner file name must pass the same text policy.
Stored and expanded content must each fit in 8 MiB. Decoding uses a
128 MiB decoder memory limit and a five-second time budget. The listing
reports stored size and eligibility without decompressing files. For XZ
reads, `compression` is `xz`, `stored_size` is the compressed byte count,
and `size`, `offset` and `next_offset` refer to decompressed bytes before
redaction. Follow the cursor even when redaction changes the text length.
Configuration files, credentials, archives, symlinks, environment dumps,
binary files, other compression formats, CSV, and XML are not retrievable.
CSV and XML remain visible as artifact
metadata, but are marked non-retrievable because the generic redactor does not
parse their formats safely. Artifact paths containing recognized
credential-like values are omitted from listings and denied for direct reads.
Both artifact tools accept a completed or failed terminal MCP job ID when the
job retained a run directory, which supports inspection of failed runs.
Offsets and limits
for artifact reads are measured in bytes. Artifact-list offsets are traversal
positions rather than counts of returned artifacts, and callers should continue
from `next_offset`.
Artifact traversal is bounded; requests that exceed the traversal limit return a
bounded-result error rather than scanning the run tree indefinitely.
Local archive management is limited to the configured local archive directory;
remote archive backends are not exposed through MCP.
Tag operations accept an approved run directory or a completed MCP job ID and
update the local `rickshaw-run.json[.xz]` artifact. Credential-like tag values
are redacted in MCP responses, including tag values read from indexed results.
They do not automatically
re-index the result in CDM; run `index_local_run` separately when the indexed result
must reflect the tag change.
Metric queries should pass a `primary_period_id` returned by
`list_indexed_periods` as the `period` argument; this avoids combining distinct
primary periods implicitly.
Result queries use the local CDM server configured by `cdm-server.port`; log queries
use Crucible's configured logger database. `get_log_session` uses offsets for
bounded polling and does not provide the CLI's live `--follow` mode. Run-file
submission remains restricted to the configured `input-root` and its policy
checks.
Before the direct indexed-result and metric tools call CDM, the MCP server runs
the host-side `crucible start opensearch` service path. OpenSearch and its CDM
companion are started when needed, with the CLI's existing readiness probes for
services it launches. If startup fails, the MCP request returns a structured
`result_services_unavailable` error with a suggested host CLI command and log
checks. CLI-backed tools use the same host execution context and ordinary CLI
service-start behavior. If startup fails for a CLI-backed job, its job status
and runner log report the failure.
Logger tools redact recognized credential-like values from command metadata and
returned lines, including private-key blocks that span logger rows or response
pages and logger streams. Grep and search matching are performed against the
redacted text, so credentials cannot be probed through match/no-match results.
If the bounded history needed to reconstruct redaction state is unavailable or
exceeds its limits, returned lines are redacted fail-closed.

For example, after obtaining the token, a client can verify service health
with:

```bash
curl -H "Authorization: Bearer $(cat /etc/crucible/mcp-server.token)" \
    http://127.0.0.1:8889/health
```

#### MCP integration checks

The live read-only checks are opt-in so the normal unit-test suite does not
depend on local services:

```bash
CRUCIBLE_MCP_INTEGRATION=1 \
CRUCIBLE_MCP_LOG_DB="$HOME/.crucible/log.db" \
PYTHONPATH=mcp python3 -m unittest mcp.tests.test_integration
```

The suite checks CDM run discovery, logger queries, and Podman discovery. Set
`CRUCIBLE_MCP_CDM_URL` to query a non-default CDM endpoint. To exercise a
metric query, also set `CRUCIBLE_MCP_RUN`, `CRUCIBLE_MCP_SOURCE`, and
`CRUCIBLE_MCP_TYPE`, plus either `CRUCIBLE_MCP_PERIOD` or both
`CRUCIBLE_MCP_BEGIN` and `CRUCIBLE_MCP_END`. These checks are read-only and
never submit runs or change containers.

### Remote archive storage

Remote archive storage enables uploading and downloading result
archives to centralized storage services via rclone. This supports
S3-compatible storage (including self-hosted services like rustfs
and MinIO) and other S3-compatible backends.

Unlike the other services listed above, remote archive storage
does not run as a long-lived container. Instead, rclone commands
execute inside the controller container on demand when archiving
or unarchiving results with the `--remote` flag.

Configuration is stored in the `remote-archive` section of
`services.json`. Each named remote specifies a backend type,
credential file path, and backend-specific settings. Credential
files are stored externally and referenced by absolute path —
the same pattern used by registry credentials in
`registries.json`. A `tls-verify` option (default `true`)
controls TLS certificate verification for each remote,
allowing connections to services with self-signed certificates.

Managed via `crucible archive config [add|remove|info|default]`.

## Service lifecycle

### Starting and stopping

```bash
crucible start httpd          # start a specific service
crucible stop opensearch      # stop a specific service
crucible start all            # start all services
crucible stop all             # stop all services
```

The `service_control()` function in `bin/base` manages the
lifecycle for all services.

### Start order

Services have implicit dependencies that affect startup
order:

1. **SSH agent** starts before MCP — required for explicitly selected endpoint
   identity profiles; `mcp-server` also ensures this dependency when started
   directly
2. **Valkey** starts first — required by roadblock, which is
   needed before any engine coordination
3. **Image-sourcing** starts next — needed to build engine
   images before a run
4. **OpenSearch** starts on demand — needed for result indexing
   after a run completes
5. **CDM server** auto-starts with OpenSearch — depends on
   OpenSearch being available
6. **httpd** starts on demand — needed for result browsing

During a benchmark run, `crucible run` automatically starts
valkey and image-sourcing. OpenSearch, CDM server, and httpd
are started later when results are ready for indexing.

### Health checks

Some services require readiness verification after starting:

- **Valkey**: Sends an authenticated RESP `PING` and requires a `+PONG`
  response for both newly started and already-running containers
- **Image-sourcing**: Retries `GET /api/v1/health` for up to 60 seconds,
  for both newly started and already-running containers, and succeeds
  only when the response reports `"status": "healthy"`
- **OpenSearch**: Retries `GET /_cluster/health` for up to 60 seconds,
  for both newly started and already-running containers, and succeeds
  only when cluster status is "yellow" or "green"
- **CDM server**: Polls `GET /health` for up to 120 seconds after
  startup. If an already-running container fails the health probe,
  `start cdm-server` stops and restarts it before returning success.
- **httpd**: Retries an HTTP request for up to 60 seconds, for both
  newly started and already-running containers, and accepts any 2xx,
  3xx, or 4xx response as readiness
- **MCP server**: Authenticated `GET /health` must respond within
  30 seconds. This confirms the MCP HTTP process is serving requests;
  it does not check CDM readiness, endpoint connectivity, or engine-image
  availability.
- **SSH agent**: The managed agent's Unix-domain socket must be present before
  MCP starts accepting requests.

An image-sourcing health check confirms that the builder is ready to accept
requests, not that a particular benchmark image has already been built. Engine
images are requested and cached as part of a run.

### Run protection

Services cannot be stopped while a benchmark run is active.
The `service_control()` function checks for running
`crucible-rickshaw-run` containers and refuses to stop
services if any are found. This prevents accidentally
disrupting an in-progress run.

## Container management

### Naming convention

All service containers follow the naming pattern
`crucible-<service>`:

- `crucible-httpd`
- `crucible-opensearch`
- `crucible-valkey`
- `crucible-valkey-monitor` (optional)
- `crucible-cdm-server`
- `crucible-image-sourcing-<arch>` (e.g.,
  `crucible-image-sourcing-x86_64`)
- `crucible-ssh-agent`

### How they run

Service containers run in detached mode with journald
logging. They use host networking (`--net=host`), share the
host PID namespace, and mount the crucible installation and
result directories. This gives services full access to the
host's network stack and filesystem where needed.

### Port management

Each service listens on a configurable port. If the
configured port is already in use (by another process or a
previous crucible instance), the `find_available_port()`
function automatically searches for the next available port,
trying up to 100 sequential ports. If a different port is
used, `services.json` is updated with the actual port.

Firewall rules are managed automatically — ports are opened
when services start and closed when they stop.

## Configuration

All service configuration lives in `config/services.json`,
which is validated against `schema/services.json`. The schema
enforces valid port numbers, endpoint types, image-sourcing
structure, and OpenSearch instance fields. Changes made via
crucible commands are validated before being saved; manual
edits should be checked with `crucible repo config show` to
confirm validity.

### Structure

```json
{
    "httpd": {
        "port": 8080
    },
    "cdm-server": {
        "port": 3000
    },
    "valkey": {
        "monitor": {
            "enabled": false
        }
    },
    "opensearch": {
        "instances": [
            {
                "name": "local-v10",
                "host": "localhost:9200",
                "cdmver": "v10dev"
            }
        ],
        "index-to": "local-v10",
        "query-from": ["local-v10"]
    },
    "image-sourcing": {
        "use": true,
        "services": {
            "default": {
                "start": true,
                "location": {
                    "address": "localhost",
                    "port": 8888,
                    "protocol": "http"
                }
            }
        }
    }
}
```

The `remote-archive` section configures remote storage backends:

```json
{
    "remote-archive": {
        "remotes": {
            "team-s3": {
                "type": "s3",
                "credentials": "/path/to/s3-creds.json",
                "bucket": "crucible-archives",
                "tls-verify": false,
                "settings": {
                    "endpoint": "https://s3.example.com:9000",
                    "region": "us-east-1"
                }
            }
        },
        "default": "team-s3"
    }
}
```

### Key settings

- **httpd.port**: Web UI listening port
- **cdm-server.port**: CDM query API port
- **valkey.monitor.enabled**: Enable/disable the valkey
  traffic monitor
- **opensearch.instances**: Array of OpenSearch instances
  with name, host, and CDM version
- **opensearch.index-to**: Which instance receives new results
- **opensearch.query-from**: Which instances are available for
  queries
- **image-sourcing.use**: Enable/disable image sourcing
- **image-sourcing.services**: Per-architecture SIS
  configuration
- **mcp-server.enabled**: Include MCP in `start all` when enabled
- **mcp-server.bind/port**: MCP listener address and port
- **mcp-server.token-file**: Root-owned bearer-token file
- **mcp-server.database**: Durable MCP job database
- **mcp-server.input-root**: Default approved run-file directory
- **mcp-server.audit-log**: Credential-safe JSONL security audit log
- **mcp-server.audit-max-bytes**: Active audit-log size limit
- **mcp-server.audit-retained-files**: Number of rotated audit logs retained
- **SSH identity profiles**: Keys are imported into Crucible's managed agent with `crucible ssh profiles import`; the agent socket is managed internally
- **remote-archive.remotes**: Named map of remote storage
  backends
- **remote-archive.default**: Default remote for `--remote
  default`

## OpenSearch instance management

OpenSearch supports multiple instances, enabling scenarios
like:

- A local instance running the latest CDM version for new
  results
- A remote shared instance running an older CDM version with
  historical data
- Separate instances for different teams or projects

### Index-to vs query-from

The **index-to** setting specifies the single instance where
new benchmark results are indexed. The **query-from** setting
is an array of instances that the CDM server queries when
searching for results. This allows querying across multiple
instances while only writing to one.

### Managing instances

The `crucible opensearch` command manages OpenSearch instance
configuration:

```bash
crucible opensearch list          # show configured instances
crucible opensearch add <name>    # add a new instance
crucible opensearch remove <name> # remove an instance
crucible opensearch set-index <n> # set the index-to instance
crucible opensearch repair        # repair OpenSearch state
```

## Image-sourcing service details

The image-sourcing service has unique characteristics compared
to other services because it supports per-architecture
instances.

### The "default" key

The `services.json` image-sourcing section uses a `"default"`
key that maps to the controller's native CPU architecture
(determined at runtime via `uname -m`). This avoids hardcoding
the architecture in the committed configuration file.

### Remote builders

Non-native architectures (e.g., aarch64 on an x86_64
controller) cannot be built locally due to buildah/QEMU
incompatibilities. These must point to remote builder hosts
with `"start": false`:

```json
"aarch64": {
    "start": false,
    "location": {
        "address": "arm-builder.example.com",
        "port": 8888,
        "protocol": "http"
    }
}
```

### Systemd service

For dedicated builder hosts, the image-sourcing service can
be installed as a systemd unit that starts automatically on
boot and restarts on failure:

```bash
bin/services/setup-image-sourcing-service.sh install
bin/services/setup-image-sourcing-service.sh uninstall
```

The systemd service integrates with `crucible update` — the
update process stops the service before updating and restarts
it afterward, using a flag file to survive the update script's
self-restart mechanism.

## Service interaction with crucible update

When `crucible update` runs, it needs to stop services to
avoid conflicts with the update process:

1. **Check for active runs** — refuse to update if a benchmark
   run is in progress
2. **Snapshot running services** — record the top-level services
   that are running before the update begins
3. **Stop systemd image-sourcing** — if the systemd service is
   enabled and active, stop it and set a restart flag
4. **Stop all container services** — `service_control stop all`
5. **Perform the update** — git pull, subproject updates,
   controller image check
6. **Restart systemd image-sourcing** — if the restart flag
   exists, restart the service and remove the flag
7. **Restore the snapshot** — restart only the top-level services
   that were running before the update, in dependency-safe order

The flag file (`/tmp/.crucible-restart-image-sourcing`)
persists across the update script's `exec` self-restart,
ensuring the service is properly restored after the update
completes.

The running-service snapshot is stored internally at
`${HOME}/.crucible/update-restart-services` and also survives the
update script's self-restart.  If a service cannot be restarted,
`crucible update` reports the failure, prints the corresponding
`crucible start <service>` recovery command, continues restoring the
remaining services, and retains the complete snapshot for a later
update retry.  The snapshot is removed only after every recorded
service has restarted successfully.

The first update from an installation that predates service snapshots
is a special transition: the old updater stops services before the new
code is installed, so it cannot record which services were running.
The new updater detects that transition and restores the enabled
service set, equivalent to `crucible start all`, after the update.
Because the old updater could not record the exact service state, this
one-time fallback may start enabled services that were previously
stopped.  If the fallback cannot restore services, `crucible update`
exits nonzero and asks the user to run `crucible start all` after
resolving the service failures.

If the systemd image-sourcing restart fails, the restart flag remains
in place and `crucible update` exits nonzero even when the legacy
container-service fallback succeeds.  A later update retries the
systemd service.

If any update phase fails after services have been stopped, including
the Crucible git update phase, restoration is attempted before
`crucible update` exits nonzero.

Snapshot creation also fails if Podman cannot report container status.

## Logging

### Container logs

Service containers use the journald log driver. Access logs
via:

```bash
journalctl CONTAINER_NAME=crucible-opensearch
journalctl CONTAINER_NAME=crucible-httpd
journalctl CONTAINER_NAME=crucible-valkey
```

### Service-specific log files

Some services also write to dedicated log files:

- **OpenSearch**: `/var/lib/crucible/logs/opensearch.log`
- **Image-sourcing**: `/var/lib/crucible/logs/image-sourcing.log`

### Valkey monitor

For debugging roadblock synchronization issues, enable the
valkey monitor in `services.json`:

```json
{
    "valkey": {
        "monitor": {
            "enabled": true
        }
    }
}
```

This starts a companion container (`crucible-valkey-monitor`)
that logs all valkey commands in real time, useful for
diagnosing synchronization failures or message delivery
issues.

### Crucible log

The `crucible log` command provides access to the main
crucible run log, which includes service startup/shutdown
messages:

```bash
crucible log view last    # view the most recent run's log
```
