# Local AI with Ollama

DataPilot uses a language model **only through a model server on your own machine or private network**. The default is
[Ollama](https://ollama.com) with `qwen2.5-coder:7b`. There is no cloud AI integration, and none can be enabled by
configuration.

## What the model does, and what it sees

The model is used to:
- write SQL (or, for MongoDB, an aggregation pipeline) for a question;
- repair a candidate that failed validation;
- describe tables and columns while a database is indexed. This is optional: `SEMANTIC_LLM_ENABLED=false` keeps indexing
  to local heuristics.

The model receives the question, the relevant part of the schema, and short descriptions of tables and columns. With
`INDEX_SAMPLE_VALUES=true` (the default) it can also receive a few sample values of categorical columns. Query results are
sent to the model for written explanations only if an administrator enables *Allow query results to be sent to the AI
provider* in the organisation settings (off by default).

Because the model is local, none of this leaves the machine running Ollama.

## Guarantees enforced in code

| Guarantee | Where |
|---|---|
| The model endpoint must be loopback, a private address, or a host you list in `LOCAL_LLM_ALLOWED_HOSTS` | `core/llm_providers.py` (`endpoint_is_local`) |
| Model names that point to cloud services are refused (e.g. Ollama `*-cloud` models) | `core/ai/registry.py` |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` and `GROQ_API_KEY` in the environment are ignored and reported | `config.py` |
| Embeddings (semantic search) use a sentence model bundled in `core/rag/data/minilm`, computed in-process | `core/rag/sentence_encoder.py` |
| A prompt that does not fit the context window is refused, never silently truncated | `core/llm_providers.py` |

`scripts/verify_offline_local_ai.py` runs a full index-and-answer cycle with every outbound network connection blocked
inside the DataPilot process, and reports any attempt.

## Choosing a model

| Model | Download | RAM (CPU) | Notes |
|---|---|---|---|
| `qwen2.5-coder:7b` | ~4.7 GB | 16 GB recommended | **Default.** The configuration the project's benchmarks were measured with |
| `qwen2.5-coder:3b` | ~1.9 GB | 8 GB | Faster, noticeably less accurate on complex questions |
| `qwen2.5-coder:14b` | ~9 GB | 32 GB, or a GPU with ≥ 12 GB | Not benchmarked by the project |

To switch models:

```bash
ollama pull qwen2.5-coder:3b
```

then in `.env`:

```ini
LLM_MODEL=qwen2.5-coder:3b
```

Restart DataPilot and run `python scripts/check_llm.py` to confirm.

Other self-hosted servers with an OpenAI-compatible API (for example llama.cpp's server or vLLM) can be used with
`LLM_PROVIDER=openai_compatible` and `LLM_BASE_URL=http://127.0.0.1:8080/v1`. They are subject to the same local-endpoint
rule.

## Important settings

| Setting | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | `ollama` | `ollama` or `openai_compatible` (self-hosted) |
| `LLM_BASE_URL` | `http://127.0.0.1:11434` | where the model server listens |
| `LLM_MODEL` | `qwen2.5-coder:7b` | model name on that server |
| `LLM_NUM_CTX` | `8192` | context window per request |
| `LLM_TIMEOUT_SECONDS` | `300` | longest wait for one model call |
| `LLM_MAX_CONCURRENCY` | `1` | model calls in parallel (raise only with enough GPU memory) |
| `LLM_KEEP_ALIVE` | `30m` | how long Ollama keeps the model loaded after use |
| `LLM_FALLBACK_PROVIDERS` | empty | optional second **local** model, e.g. `ollama:qwen2.5-coder:3b` |
| `SQL_CANDIDATES` | `5` in `.env.example` | SQL candidates per question. More candidates are slower but more accurate |

The full list is in `.env.example` and [CONFIGURATION.md](CONFIGURATION.md).

## Performance

Answer time is dominated by the model. Rough guide for the default model:
- a modern GPU answers in seconds;
- a laptop CPU takes from about half a minute to a few minutes per question, depending on the schema size and
  `SQL_CANDIDATES`.

Indexing a large database with `SEMANTIC_LLM_ENABLED=true` also calls the model once per table. Lower
`SEMANTIC_LLM_MAX_TABLES` or disable it for very large schemas.

## Keeping Ollama private

- Keep Ollama on `127.0.0.1:11434`, its default. Do not set `OLLAMA_HOST=0.0.0.0` unless the model server is meant to serve
  other machines on a trusted network.
- Consider turning off Ollama's automatic updates on servers, so a model runtime change happens only when you choose it.
- `ollama pull` is the only step that needs the internet. After that, DataPilot and the model run fully offline.
