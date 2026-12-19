# AgentRelay 0.4 compatibility review

## Findings

| Reference | AgentRelay decision | Verification |
| --- | --- | --- |
| [MCP tools, 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) | Give tools readable titles and structured output schemas. Keep canonical names stable. Treat annotations as hints. Enforce access on the server. | Stdio catalog and call tests, HTTP workspace denial and OIDC ownership tests. |
| [MCP progress](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/progress) | Send increasing sequence values with a progress token. Provide a polling tool for clients without notification support. | HTTP test follows queued, running and successful states and compares the final notification to a poll. |
| [MCP tools, 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/server/tools) and [Tasks extension](https://tasks.extensions.modelcontextprotocol.io/specification/2026-07-28/tasks) | Keep queue operations as application tools. The locked Python SDK 1.30.0 supports protocol versions through 2025-11-25. | No claim of 2026 protocol or negotiated Tasks support. Test extension negotiation before adding a Tasks adapter. |
| [LocalAgents](https://github.com/ccebelenski/localagents) | LocalAgents offers local agent execution and monitoring. AgentRelay adds pinned Git snapshots, isolated proposal verification and recoverable workspace submissions. | Integration tests exercise request IDs, batches, checks and scoped recovery. |
| [GitHub Copilot toolsets](https://docs.github.com/en/copilot/how-tos/copilot-in-your-ide/customize-copilot/extend-copilot-with-tools-and-context/configure-toolsets) | Selective tool exposure reduces catalog size. AgentRelay offers a server-wide switch to omit aliases. | Both transports test the smaller catalog. Permissions apply independently of naming. |

## Model names

Compare exact IDs first. [Ollama](https://docs.ollama.com/api/tags) also lists native names. [llama.cpp](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) and [Strata](https://github.com/niko1221/strata) support aliases. [LiteLLM](https://docs.litellm.ai/docs/proxy/load_balancing) exposes public model groups and aliases. Gateway provider metadata is optional. No universal rule allows stripping a prefix, guessing a tag or inferring the route from ownership.

The [catalog tests](../tests/test_model_catalog.py) use recorded response shapes and synthetic inputs. They cover alias collisions, malformed entries and fallback boundaries. Confidence is high for those inputs. A catalog advertises names. Only a successful inference verifies a working route at a point in time. See [configuration examples](service-operations.md#provider-differences).

## Release checks and limits

- Follow [GitHub Actions security guidance](https://docs.github.com/en/actions/reference/security/secure-use) with commit-pinned actions, read-only verification and package write access confined to publication.
- Include development packages in the [Trivy Python lock scan](https://trivy.dev/docs/latest/guide/coverage/language/python/). Scan source and both runtime images for secrets and known package issues on AMD64 and ARM64. Scan the staged registry digest before assigning tags.
- Both images install patched Alpine packages and replace BusyBox. If the stable mirror lacks the required SQLite fix, the build requests signed `sqlite-libs=3.55.0-r0` from Alpine Edge for that step only. Recheck the stable package before the next image refresh.
- Results depend on the advisory database and detectable package metadata. Opaque dependencies inside compiled binaries, historical commits and deployment secrets fall outside these checks. A clean report provides no guarantee against unknown vulnerabilities.

Review method, December 2026. Compare the linked specifications and implementation docs with the locked SDK, tool schemas, transport tests and package scan reports. Peer comparisons describe documented behavior, without a performance ranking.
