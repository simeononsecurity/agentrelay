# AgentRelay 0.6.0

| Feature | What changed |
| --- | --- |
| Embeddings | Generate ordered vectors, rank supplied passages and find related recent private tasks. Each operation requires its own profile grant. |
| Vision | Analyze PNG and JPEG attachments through approved OpenAI-compatible and Anthropic models. An offline sandbox normalizes each image and strips metadata. |
| Agent profiles | Delegate reasoning, architecture, reviews, public research, document reading and numeric analysis. Continue scoped sessions and grant temporary repository access. |
| Routing | Inspect model health and GPU contention. Enable automatic routing around repeated failures without changing pinned requests. |
| Reporting | Separate work, synthetic tests and explicit skips across repository and text workspaces. |

## Upgrade

1. Drain jobs, back up configuration and queue, then update the listener and worker together. The worker needs database schema update privileges on first startup.
2. Preserve existing grants. Review workspace retention before enabling private text jobs. Rebuild and pin the profile sandbox before enabling image processing.
3. Configure one dedicated embedding endpoint per participating workspace. Grant only the intended operations. History search sends eligible task prefixes to the configured embedder.
4. Refresh the MCP client and check workspace, profile and model listings. Run synthetic tests before delegating private data.

See the [profile guide](https://github.com/simeononsecurity/agentrelay/blob/v0.6.0/docs/profiles.md) and [embedding guide](https://github.com/simeononsecurity/agentrelay/blob/v0.6.0/docs/embeddings.md).
