# Read-only endpoint example

The adapter in `reader.py` exposes explicitly selected synthetic exports. It uses the same versioned JSONL format as the [sample conversation](../endpoint-sample/README.md). To check that file from a checkout, run:

```console
agent-pigeon endpoint inspect --sample examples/endpoint-sample/conversation.jsonl --json
```

To adapt this example, copy the module into `src/agent_context_hub/endpoints/<your_endpoint>/`, choose a unique endpoint name, and return its registration from the application's explicit registry. Supply a mapping from stable source IDs to display names and export files. A caller can then discover an ID with `list_message_peers(purpose="read")` and pass it to `read_context`.

`list_sources` returns metadata. `open` resolves an allowed ID and captures a single bounded read. `records` supplies the original order, stable positions, text and coarse roles. The snapshot token covers the ordered source content and timestamps. This endpoint declares only `context_read`. The example directory stays outside the installed package and is never scanned by the service.

The sample reader bounds each encoded JSONL row (including its newline) to 1 MiB and an export to 20,000 rows and 64 MiB. Format and size errors stop the inspection before it returns statistics.
