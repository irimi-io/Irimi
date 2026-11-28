# irimi

Shadow runs for AI agents. Record a workflow run in production, replay it with one change (a model,
a prompt, code) with every write faked, and see how the two runs differ.

```sh
pip install irimi
```

Early development: the rebuild is not released yet.

## Replay a run

A replay runs a recorded run's workflow as the code is now and records the result as a new run.
Calls that match the recording are answered from it. HTTP writes and functions marked
`@irimi.function(write=True)` are never performed; a read with no match is sent for real. The
workflow must live in a module that can be imported. Run the replay from the app's directory, with
`IRIMI_STORE_URL` set:

```sh
irimi replay <run id>
irimi runs <new run id>
```

A replay does not yet guard against an unlabelled database write: a write that is not made over
HTTP and not marked `@irimi.function(write=True)` really happens.

## Development

```sh
uv sync
uv run pytest
```

See `CLAUDE.md` for layout and conventions.
