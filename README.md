# StepLedger

A local checkpoint journal for a project. It uses Python 3.9+ and the standard library at runtime; it does not call a model or network service, or stage, commit, or push Git changes. The CLI records facts provided by its caller; it cannot verify whether a worker is still running or whether a reported test passed.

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

## Data and scope

By default data lives at `~/.local/share/stepledger/<sha256-of-resolved-project-path>/ledger.sqlite3`; `STEPLEDGER_HOME` overrides the base directory and must be nonempty and absolute after expanding `~`. The resolved path identifies a project, so moving or renaming it changes its identity; there is no migration command yet. The storage base and project folder must be private directories owned by the current user, and the database must be a private user-owned regular file; a symlink database is rejected. New directories and databases are created with owner-only permissions. SQLite uses FULL synchronization and requests fullfsync on macOS. Journal contents remain local until the user copies them elsewhere. Protect the files as private data. There is no automatic redaction or retention policy.

This is an initial local CLI. Step lookups use a database index; resume selects the latest event for each step. Large runs have not been benchmarked. Relay integration is managed separately. A file hash detects changes to that file, including uncommitted changes, but the CLI does not capture a full Git working-tree snapshot or check worker liveness. A crash before the completed event is committed leaves only previously committed facts; inspect the worker or its receipt before retrying. Deleting the data directory removes its checkpoints.

## Database upgrades

The JSON contract version and the local database version are independent. New databases use schema 2. For a schema 1 project, stop writers, back up the database and its journal files, then run `stepledger --project "$PROJECT" --json migrate`. Migration runs in a single transaction, validates the old event step identifiers, and creates the indexes. It returns `migrated:true` once or `false` if already current. A failed migration rolls back. Other commands refuse old or unknown database versions; there is no downgrade command. Never copy a live SQLite database as a backup without a consistent SQLite backup procedure.

Run tests with `python3 -m unittest discover -s tests -v`.

## License

MIT. See [LICENSE](LICENSE).
