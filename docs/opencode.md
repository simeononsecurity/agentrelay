# Sandboxed OpenCode jobs

The OpenCode runner is opt-in. The built-in runner remains the default. Run the worker as a normal user on macOS or Linux with a local Docker Engine or Docker Desktop Unix socket.

## Set up the image and workspace

From the repository root, build the local image. The recipe uses the pinned official OpenCode 2.0.24 image and adds Python for the runner and checks.

```sh
docker build -f Dockerfile.sandbox -t agentrelay-sandbox:2.0.24 .
```

Set `[sandbox]` once and opt in each workspace. The following example permits OpenCode proposals for a Python repository with offline tests.

```toml
[sandbox]
image = "agentrelay-sandbox:2.0.24"
cpus = 2
memory_mb = 2048
pids = 128

[workspaces.demo]
path = "./demo"
endpoints = ["local"]
include = ["src/*", "tests/*", "pyproject.toml"]
exclude = ["*.env", "*.key"]
writable = true
opencode = true

[[workspaces.demo.checks]]
name = "unit-tests"
argv = ["python", "-m", "unittest", "discover", "-s", "tests"]
timeout_s = 60
```

The example assumes an endpoint named `local` is already configured. Include the files your checks need. If the check requires dependencies, add those dependencies to a trusted image at image build time. The worker only uses images already present in the selected daemon. Docker Desktop must share the directory containing `state_dir` for the transient bind mounts.

Set `max_request_bytes` on the inference endpoint if the OpenCode tool schemas and transcript need a larger wire budget. Set a model's `context_tokens` to its actual provider limit. The runner defaults to a 32,768-token context when none is set. `max_turns` caps total inference requests, including OpenCode's auxiliary requests. `max_runtime_s` covers the whole job.

## Submit a job and read its checks

Call `run_agent` with `runner="opencode"`. Use `mode="inspect"` for read-only analysis, or `mode="propose"` for edits and verification. Proposals require at least one configured repository or protected check. The CLI uses the same queue.

```sh
uv run agentrelay submit --workspace demo --mode propose --runner opencode \
  'Add validation and cover the invalid-input case in a unit test.'
uv run agentrelay status <JOB_ID>
uv run agentrelay patch <JOB_ID> > proposal.patch
```

The `checks` array appears in MCP `job_status`, `wait_job`, and `get_patch`. Each check records its name, outcome, exit code if available, and bounded output. Checks run only for jobs producing a patch. When checks fail, the job reports `failed` and keeps the proposed patch for review. The CLI `patch` command emits a Git diff, and `status` emits the check evidence as JSON. OpenCode usage records the number of inference requests and provider-reported token totals when available.

Checks run exactly the argument vectors listed by the operator. They verify the proposed tree against those commands. A changed test is part of the proposal and merits the same review as changed source. Retain any required external acceptance tests in a trusted image. Treat check output as model-controlled data.

## Protected acceptance checks

Build a trusted image from the sandbox base and copy executable checks to its read-only
`/opt/agentrelay-checks/` directory. Choose the resulting image in `[sandbox]`. Configure
the checks for each workspace.

```toml
[[workspaces.demo.protected_checks]]
name = "acceptance"
executable = "/opt/agentrelay-checks/verify"
args = ["--strict"]
timeout_s = 60
```

The checker's working directory is `/workspace`. Protected checks run with the same
image on separate read-only base and candidate snapshots. Use isolated checker imports
and invoke candidate code from a subprocess if the check needs to execute it. The
`protected_checks` results record both outcomes, their comparison, and the image ID.
[Comparison and scorecard reference](batches-and-scorecards.md)

## Isolation

1. The worker exports allowed committed UTF-8 files into a disposable workspace. OpenCode and repository-supplied plugin configurations are isolated from your host configuration. The workspace omits local Git metadata, symlinks, binaries, untracked files, and paths outside the allowlist.
2. An unprivileged container runs OpenCode with a read-only root filesystem, a bounded temporary filesystem, no Docker socket, disabled networking, and limited CPU, memory, and processes. Shell, script execution, browser tools, subagents, and external-directory tools are denied. Inspection also mounts the workspace read-only.
3. A loopback server inside the container sends chat requests over attached stdio. The worker validates the route and model, applies provider credentials, and streams the response back. Tests run in a separate container with no inference bridge and a read-only workspace. Test tools receive neither provider keys nor host environment variables.
4. The worker rejects unapproved paths and unsafe file types, then derives a Git patch against the pinned base. The job database stores the submission, result, patch, and verification evidence. Job cancellation requests removal of the worker-owned container.

## Reproduce the integration test

With the pinned image available and Docker running:

```sh
AGENTRELAY_DOCKER_SMOKE=1 uv run --locked pytest tests/test_docker_smoke.py
```

If Docker Desktop restricts file sharing, pass `--basetemp` with a dedicated scratch directory inside a shared location. The fixture uses real containers and two simulated streaming inference APIs. To include protected checks, build the test fixture image and set its tag before running the smoke test.

```sh
docker build -t agentrelay-protected-smoke:local tests/fixtures/protected
AGENTRELAY_DOCKER_SMOKE=1 AGENTRELAY_PROTECTED_SMOKE_IMAGE=agentrelay-protected-smoke:local \
  uv run --locked pytest tests/test_docker_smoke.py
```
The smoke test checks a successful proposal, a retained patch after a failed check, and isolation inside the verification container.
