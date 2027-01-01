# AgentRelay 0.15.0

## Upgrade

Drain the queue and back up configuration and state before switching all workers, MCP listeners and dashboards together. Schema 7 stays in place. Refresh client tool discovery. The settings fingerprint now includes locality and billing because these fields govern model preferences. Roll back by restoring the previous build and configuration while idle.

## Pace submissions

Set `submission_waves = 1` on a workspace to bound accepted work to one group of concurrent jobs. Two waves allow one additional waiting group. Omission preserves existing queue limits. The admission check counts queued and running jobs against global, workspace and pinned endpoint limits in the submission transaction. A batch fits in full or fails before insertion. Idempotent retries still return the original result.

Read `submit_slots` from `recommend_delegation`. Zero means wait for a completion and refresh. Null means the optional window is off. Room is advisory and does not reserve a particular model. Keep a separate cap per pinned endpoint.

## Local model preference

Pass `preferred_model` to route advice, text, profile, tool or repository submissions, or individual repository batch items. The hint keeps unpinned fallback on local, unmetered automatic routes. Use `endpoint` and `model` for mandatory choices. Hard pins take precedence. Existing tool, workspace, skill, context and image checks apply.

A workspace with provider backoff supports per-endpoint `breaker_samples` from 2 to 20. A run of transient failures pauses automatic use for the configured interval. Recovery probes use eligible work. Connectivity tests never count toward routing evidence.

## Replicas

Give a second copy of the same model a separate endpoint, capacity one, and the same logical model ID. Use `replica_only = true` with an isolated backend, dedicated broker alias and verified private model mapping. Include the endpoint in a text workspace's endpoint and local recovery lists. Only grant skills where appropriate. Keep the primary pool's complete resource list on each endpoint. Each isolated backend reserves a strict subset. Only use disjoint sets for independently verified hardware.

The replica requires a fresh ready broker. It accepts eligible standalone text and never falls through to the shared pool. Leave pins unset. Keep backend IDs, probe URLs and deployment credentials outside the repository.

## Dashboard

Queue groups show oldest wait and observed capacity, GPU, pin or broker constraints. Pending means the dashboard lacks evidence for a narrower cause. Capacity compares 30-day average successful work runtime and sample counts by resident or unleased state. Unleased is a startup hint, not a measured model load. Estimates incorporate available startup hints. Reliability and speed comparisons use first attempts within the configured priority tier and sample threshold.

## Also included since 0.14

Search the provider catalog, inspect endpoint limits and compare connectivity with production activity. The worker now supports bounded local recovery, separate profile timing, dependency pauses and shared GPU reservations. No external provider is enabled by this upgrade.
