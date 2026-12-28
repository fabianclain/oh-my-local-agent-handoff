# Direct local coding requests

`handoff run` is an experimental, local-only front door. It discovers files from a natural-language request and produces a reviewable patch in an isolated copy. It neither applies changes to the original repository nor commits or falls back to a hosted model. The existing `do`, `resume`, and `verify` commands retain their plan-based behavior.

## Once per project

Copy `templates/general-agent.json` to the target project's `.handoff/general-agent.json`. This declarative JSON is not sourced as shell code. Set:

- `profile`: defaults to `omnicoder-q6-128k`.
- `exclude_dirs`: existing relative root directories to omit from the snapshot, such as `crawler` in a mixed Laravel/Rust project. These are input exclusions, not write-deny rules inside the candidate.
- `instructions`: stable project conventions, up to 128 KiB of plain text.
- `checks`: owner-selected command argv arrays, for example `[["/work/vendor/bin/pest", "tests/Feature/Calendar", "--colors=never"]]`. Replace this example with a real test family that already passes on the source. Empty checks deliberately leave the result unverified.
- Optional `vendor_path`: the Composer dependency directory, relative to the target repository or absolute. Defaults to `REPO/vendor`; `--vendor-path` overrides it.

The implementation requires the existing Linux tools Python 3, Git, PHP, bubblewrap, socat, installed Composer dependencies, and a separately running llama.cpp router. It does not install dependencies or read/copy project `.env` secrets. Laravel snapshots receive an empty synthetic `.env` and a fixed isolated testing environment. Build assets and external services are not synthesized: choose checks whose baseline works in this environment.

## Start a local model

The router is explicit; `handoff run` does not start or replace a server. From the local-implementer checkout:

```bash
tools/general-agent/launch-router \
  --profile omnicoder-q6-128k \
  --model-path /absolute/path/omnicoder-9b-q6_k.gguf \
  --llama-server /absolute/path/llama-server \
  --port 18071
```

Keep this command running in its own terminal. Model weights are not bundled. The copied profile requests 128K context; the installed server and GPU must support it. Review existing GPU workloads before loading another model.

## Run a request

```bash
bin/handoff run \
  --repo /absolute/path/project \
  --output /tmp/local-request-001 \
  --upstream-port 18071 \
  --repair-once \
  "Fix the reported calendar text escaping and add regression coverage."
```

The output must be a new directory outside the source repository. Config is found at `REPO/.handoff/general-agent.json`; `--config PATH` selects another JSON file. `--profile` overrides the project profile. Repeatable `--check-json '["command","argument"]'` replaces the configured owner checks for this invocation.

Limits are per attempt: `--max-seconds 480`, `--max-turns 35`, `--max-tokens 4096`, `--request-timeout 240`. `--max-files` defaults to 10,000 and `--max-bytes` to 250,000,000 selected source bytes. An overall deadline is automatically bounded to the number of allowed attempts times `max-seconds`, plus 60 seconds. Optional `--deadline` supplies an earlier ISO-8601 upper limit, including GPU-lock waiting. The outer wrapper independently times out a stuck driver at that deadline. It first sends SIGINT so the driver can clean up its separate agent/proxy sessions, then bounds cleanup with TERM/KILL (up to nine additional seconds). Before interrupting, it captures descendant PID/start-time identities, including separate sessions; pidfd-based signals avoid targeting reused PIDs, and retained identities still cover reparented children.

If the agent consumes its attempt budget before verification, the wrapper runs only missing or timed-out owner/PHP checks in a fresh candidate copy, for at most 60 seconds within the remaining global deadline. Raw attempt states remain unchanged; `post-attempt-verification.json` records the additional checks and effective result. A real check failure can enable the single repair; a pass can mechanically verify a candidate whose agent remains cut off. Completed checks are not repeated by this recovery step.

`--repair-once` permits one further local attempt only when the first candidate is nonempty, its integrity and patch reconstruction pass, and an executed owner check or PHP syntax check has a nonzero exit. Timeouts alone, missing artifacts, unsafe changes, empty patches, missing checks, and an incomplete model summary do not trigger repair. Repair additionally requires explicit server-slot evidence that the model is idle (`idle_confirmed: true`, `orphan_risk: false`, last sample `active: 0`). Missing, malformed or active/unknown evidence blocks retry and records `evaluation.repair_blocked_reason`, preserving the candidate. The second attempt starts from the first candidate and receives failed check output; both attempts remain in the output. There is no automatic reroll after a second failure.

## Read the result

- `attempt-1/`, optionally `attempt-2/`: baseline, candidate workspace, individual patch, check results and runtime evidence. Raw model logs are retained locally and may contain repository content.
- `changes.diff`: verified aggregate patch relative to the **original first baseline**, retaining useful first-attempt changes. Repair input drift causes integrity failure instead of silently dropping changes.
- `states.json`: separate agent, candidate, integrity, checks and evaluation states. All aggregate changed PHP files are linted again, including files not touched during repair.
- `configuration.json`, `request-*.txt`, `console-*.txt`: reproducible invocation inputs and diagnostics.

Exit 0 means a nonempty candidate passed configured owner checks, aggregate PHP syntax checks and integrity verification. It does **not** mean the model completed its workflow or the requested behavior is semantically correct. `evaluation.agent_completed` and `evaluation.mechanically_verified` remain separate: an empty model summary can coexist with a mechanically verified patch. Exit 1 means the result is unverified or failed; preserved attempts can still contain useful work. CLI validation errors exit 2.

Review the full diff and the coverage before manually applying it. Existing tests may pass while a requested behavior remains wrong. Hidden semantic checks used by experiments are not exposed to the model and are not part of this runtime.

## Provenance and CPU checks

`tools/general-agent/PROVENANCE.json` records exact copied files and their SHA-256 values from the frozen `local-agent-lab/2026-09-11/portable-v10` experiment. Only the runtime, profiles, proxy and router launcher are included; model weights and historical experiment artifacts are external. `run.py` adds project configuration, the bounded repair gate and aggregate verification.

```bash
python3 tools/general-agent/test_run.py
bash -n bin/handoff
```

The mocked driver checks do not claim GPU quality. They cover dispatch outside Git, invalid configuration, repair gates, preserving both patches, rejecting repair-input drift, preserving incomplete agent state, absent owner checks, server-idle repair gating, post-budget check recovery without erasing agent cutoff, outer driver timeout with detached descendants and unrelated-process preservation, and linting unrepaired PHP from the first attempt.
