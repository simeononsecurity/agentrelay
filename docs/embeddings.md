# Text embeddings and ranking

Use semantic search to choose relevant excerpts before asking a chat model for a review. All three tools queue jobs. Read the JSON string in `get_job_status.result` after success. No vector database or extra index is required.

| Tool | Inputs in addition to workspace | Result |
| --- | --- | --- |
| `create_embeddings` | `texts` | Vectors in input order |
| `semantic_search` | `query`, `texts`, optional `top_k` | Zero-based input indexes and cosine scores, best first |
| `find_similar_jobs` | `query`, optional `top_k` | Job IDs and cosine scores from recent tasks |

## Enable a dedicated model

Merge the following example into the listener and worker configuration. Preserve existing workspace grants and budgets. Replace the example model name and dimensions with the served values. Each profile is a separate permission. Omit the history profile to prevent processing previous tasks.

```toml
[endpoints.vectors]
base_url = "http://127.0.0.1:8081/v1"
capacity = 1
timeout_s = 120

[endpoints.vectors.models."example-embedder"]
embedding_dimensions = 1024

[profiles.create_embeddings]
role = "create_embeddings"
[profiles.semantic_search]
role = "semantic_search"
[profiles.find_similar_jobs]
role = "find_similar_jobs"

[workspaces.general]
text_only = true
endpoints = ["local", "vectors"]
embedding_endpoint = "vectors"
profiles = ["create_embeddings", "semantic_search", "find_similar_jobs"]
retention_days = 1

[workspaces.general.budget]
daily_tokens = 250000
max_concurrent = 1
```

Use one dedicated automatic endpoint with one OpenAI-compatible embedding model. The worker sends a string array to `POST /embeddings` under the configured root. For a local Unix adapter use `base_url = "http://localhost/v1"` and an absolute `unix_socket` path without an API key. Keep permissions narrow. The adapter must independently restrict model, operation and request size.

Embedding models never receive chat, vision or coding jobs. Each workspace has one embedding endpoint to keep vectors comparable. Never mix vectors across models or revisions. Token budgets reserve request bytes and settle against reported prompt tokens with zero generated tokens. For spend caps configure both rates, including a zero output rate for input-only billing.

## Verify

1. Check `list_agent_profiles` and `list_inference_models` for the workspace. Look for the granted roles and `embedding_dimensions`.
2. Call `semantic_search` with the following synthetic example. Expect index 1 first.

```json
{
  "workspace": "general",
  "query": "How do I fix a flat bicycle tire?",
  "texts": ["Bake sourdough bread.", "Replace a punctured inner tube."],
  "top_k": 1,
  "purpose": "test",
  "request_id": "test-ranking-01"
}
```

3. Keep the job ID and check the returned model, dimensions, scores and usage. Reuse the same request ID only for retries. Older clients with `submit_profile_job` also support these roles. Use the profile name, set `task` to the query or first text, and supply `assignment.texts` for candidates or remaining batch entries.

## Limits and privacy

- One to eight texts, up to 4,096 characters each. The query has the same length limit. Ranking returns up to eight matches, default three. Model context, endpoint byte limits and the 1 MB response limit still apply.
- Up to 8,192 total output elements for raw embeddings and 32,768 intermediate elements for ranking, including the query. Reduce the batch for larger models. Scores range from −1 to 1. A top result alone does not establish relevance.
- History search embeds only the first 4,096 characters of up to eight recent successful plain-text tasks from the same workspace, caller, purpose and policy revision. Expired tasks, profile jobs, attachments and answers stay out. No matches means no provider call when history is empty. Embedding profiles do not support linked sessions.
- Authenticated clients need workspace and submit grants. Shared credentials share an identity. Treat embeddings as sensitive. Inputs and job results, including requested vectors, follow workspace retention. Ranking does not store intermediate vectors. Provider logs and backups have independent retention.
