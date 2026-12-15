# StepLedger

A local checkpoint journal for a project. It uses Python 3.9+ and the standard library at runtime; it does not call a model or network service, or stage, commit, or push Git changes. The CLI records facts provided by its caller; it can check a registered local process but cannot verify whether a reported test passed.

**Distribution:** This source is installed from a checkout. The name `stepledger` on PyPI belongs to a different project; do not install this project with `pip install stepledger` or assume that package is this tool.

## Install

Run `bin/stepledger` from this checkout without installation, or invoke `python3 -m stepledger` from the checkout. The wrapper requires `python3` on PATH. For a local installation, create a virtual environment and run its `python setup.py install` from this checkout. This offline installation was verified with the machine’s Python 3.9 virtual environment; it uses setuptools. Pip installation requires the build dependencies setuptools and wheel.

## Relay contract, version 1

All invocations select a project using `--project /absolute/project/path` (default: the current directory). Put global options **before** the subcommand. `--json` produces one JSON object on stdout. Success exits 0. Errors include `schema_version`, `error_code`, and `error` as JSON on stderr: exit 2 / `invalid_input` is permanent until input or configuration changes; exit 3 / `storage_error` needs storage investigation; exit 75 / `storage_busy` is transient; exit 1 / `internal_error` needs investigation. A closed stdout pipe also exits 75 but can prevent an error response from being delivered. These codes classify the failure, not whether a write committed. No successful write is reported until its transaction commits. Commands run independently and can be invoked from a fresh process.

1. `stepledger --project "$PROJECT" --json init` opts in. The result contains the resolved `project` and `database` path. Initialization is idempotent.
2. Pipe a JSON object to `stepledger --project "$PROJECT" --json start`:

   `{"run_id":"run-1","goal":"Review changes","owner":"relay","definition_of_done":"Review receipt saved"}`

   The caller supplies a stable `run_id`. Repeating the same run returns `created:false`; reusing it with different content fails.
3. Pipe a JSON object to `stepledger --project "$PROJECT" --json record`:

   `{"event_id":"job-1-complete","run_id":"run-1","step_id":"review","actor":"worker","state":"completed","outcome":"Review receipt saved","next_action":"Inspect findings","evidence":[{"kind":"receipt","description":"Review receipt","path":"review.txt"}]}`

   Required fields are `event_id`, `run_id`, `step_id`, `actor`, and `state`; `outcome` is also required for `completed`. States are `started`, `completed`, `blocked`, and `cancelled`. `outcome`, `next_action`, `revision`, and `evidence` are optional otherwise. Evidence kinds are `report` (a claim), `receipt` (a caller-provided receipt), and `artifact`. A path is optional, must resolve to a regular file within the project, and is hashed when recorded. This hash identifies bytes; it does not authenticate the receipt or prove its claim. The current Git revision is observed automatically if the project is inside a Git repository, unless the caller supplies `revision`. Git environment overrides are ignored.

   Reuse the same `event_id` **and identical input** for retries. The first successful write returns `created:true`; subsequent identical writes return `created:false`. Reusing an ID for different content fails. IDs are unique within a project, across runs. A write can commit before its response fails. After a transient error or lost response, retry the identical input with the same ID to determine whether it was saved; do not generate a replacement ID. For permanent errors, resolve the cause rather than retrying indefinitely. Preserve a failed write as a visible error until its result is known. Record `started` before dispatch and a separate event after completion. A completed or cancelled step cannot later be marked started or blocked; use a new `step_id` for a new attempt. Later terminal events are accepted as corrections. Do not put credentials, raw provider conversations, prompts, or private notes into fields or referenced files.
4. `stepledger --project "$PROJECT" --json resume --run run-1` returns the run, latest event for each step, last event, evidence and current Git revision. A `started` step has an unknown outcome, not a proven interruption. For file evidence, `stale:true` means the file changed, disappeared, or cannot be read since recording. `status` provides the same view. `history --run run-1` returns all ordered events without reading the current files. Neither command executes or retries work.

Every successful response has `schema_version:1` and `project`; error responses contain `schema_version` and `error`. Event history includes monotonically increasing project-local `sequence` and UTC `recorded_at`. `last_event` is null before any events. Optional fields may be absent, and callers should ignore unknown response fields. Runs are explicitly selected: there is no implicit latest-run selection. JSON input is UTF-8, limited to 1 MiB, and must be an object with only documented fields.

## Recovery handoff

Run `stepledger --project "$PROJECT" handoff --run run-1` for a short operator view.
Add `--json` **before** the command for the same response as `resume` and `status`.
All three include a `handoff` object. They never signal a process, dispatch a job,
change the journal or authorize a retry. The latest event for each step wins.

- `completed`, `blocked` and `cancelled` list step IDs. Completion is a caller report.
- `unresolved` lists open starts, their event IDs, timestamps, worker observations
  and suggested actions. The outcome stays `unknown` even when a worker is visible.
- `prior_workers` preserves separate observations for earlier bound starts on
  unresolved or blocked steps. A new start never inherits the previous identity.
  Check earlier workers before proceeding. Terminal steps retire these observations.
- `recheck` identifies steps with stale file evidence or a recorded revision
  that differs from the current revision or can no longer be checked.
- `action` and `guidance` prioritize unresolved work, then stale evidence,
  blockers and cancellation. Review every flagged step. `automatic_retry` is always
  false. Caller suggestions are data and may be obsolete.

### Optional local worker registration

After recording a `started` event, have **the actual long-lived worker** invoke
the CLI directly as its child, before doing work. For example, from a Python worker

```python
import subprocess

subprocess.run(["stepledger", "--project", project, "--json", "bind-worker",
                "--run", run_id, "--event", started_event_id],
               check=True, capture_output=True)
```

The CLI binds its immediate parent. Do not run this from an interactive shell,
a supervisor or an intermediary process that will outlive the worker. Use the
exact project and ledger home used for the start. Only the latest event of a
step can be bound, and it must be a start. The same worker can repeat the bind
(`created:false`). Another process cannot replace the binding. The first bind
creates an optional table in schema 2. It leaves the event and retry input intact.
No migration is needed for a schema 2 journal. Existing integrations, including
Relay, remain `untracked` unless their worker launchers participate.

The private journal stores the PID, a digest of process identity and the binding
time. No command line or environment is stored. Checks compare the local user,
boot session, process ID and kernel start time on macOS and Linux, including
the PID namespace on Linux. Use the same local machine and namespace. Registration
requires access to this information. It can fail in restricted environments.
A binding is a cooperative observation from a trusted caller, never proof of
progress, session ownership, descendant status or successful work.

| Worker observation | Interpretation |
| --- | --- |
| `live` | A matching non-zombie process was visible during the check. Wait and check the receipt. |
| `not_found` | No such process was visible or it had exited. |
| `identity_changed` | The process identity differs, for example after PID reuse. |
| `unavailable` | The operating system or stored information prevented verification. |
| `untracked` | This start has no worker binding. |

Checks are point-in-time samples. A process may exit during a read. For every
uncertain outcome inspect the original worker, receipt and effects before
considering new work. Keep existing continuation claims intact. Retrying a
checkpoint write with its original ID and input never requires relaunching a job.

## Data and scope

By default data lives at `~/.local/share/stepledger/<sha256-of-resolved-project-path>/ledger.sqlite3`; `STEPLEDGER_HOME` overrides the base directory and must be nonempty and absolute after expanding `~`. The resolved path identifies a project, so moving or renaming it changes its identity; there is no migration command yet. The storage base and project folder must be private directories owned by the current user, and the database must be a private user-owned regular file; a symlink database is rejected. New directories and databases are created with owner-only permissions. SQLite uses FULL synchronization and requests fullfsync on macOS. Journal contents remain local until the user copies them elsewhere. Protect the files as private data. There is no automatic redaction or retention policy.

This is an initial local CLI. Step lookups use a database index; resume selects the latest event for each step. Large runs have not been benchmarked. Relay integration is managed separately. A file hash detects changes to that file, including uncommitted changes, but the CLI does not capture a full Git working-tree snapshot or check unregistered workers. A crash before the completed event is committed leaves only previously committed facts; inspect the worker or its receipt before retrying. Deleting the data directory removes its checkpoints.

## Database upgrades

The JSON contract version and the local database version are independent. New databases use schema 2. For a schema 1 project, stop writers, back up the database and its journal files, then run `stepledger --project "$PROJECT" --json migrate`. Migration runs in a single transaction, validates the old event step identifiers, and creates the indexes. It returns `migrated:true` once or `false` if already current. A failed migration rolls back. Other commands refuse old or unknown database versions; there is no downgrade command. Never copy a live SQLite database as a backup without a consistent SQLite backup procedure.

Run tests with `python3 -m unittest discover -s tests -v`.

## License

MIT. See [LICENSE](LICENSE).
