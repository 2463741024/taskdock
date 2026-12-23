# AI Summarizer

The default extractive mode runs in TaskDock without contacting Ollama.

Before enabling Ollama summaries, the deployment operator must disable Ollama
cloud features and enforce a network policy that blocks outbound connections
from Ollama while permitting the loopback API. TaskDock cannot verify these
controls. Approve only installed models that run entirely locally.

Set `TASKDOCK_AI_SUMMARIZER_LOCAL_MODELS` in the TaskDock process environment
to a comma-separated list of exact approved model names or tags, for example
`qwen2.5:3b,gemma3:4b`. Restart TaskDock to apply changes. An unset, empty, or
malformed list disables Ollama summaries.

Each request requires explicit consent and an exact allowlist match. TaskDock
sends the full submitted text to `http://127.0.0.1:11434/api/generate` in its
own network namespace. Leave the allowlist unset when the operator cannot
enforce the required controls.
