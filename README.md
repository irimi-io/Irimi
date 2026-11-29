# irimi

Shadow runs for AI agents. Record a workflow run in production, replay it with one change (a model,
a prompt, code) with every write faked, and see how the two runs differ.

## Set up

With a coding agent, paste this into it from your project's directory:

```text
Set up irimi in this project. Follow https://raw.githubusercontent.com/irimi-io/Irimi/main/SETUP.md and ask me before each step.
```

It installs irimi, adds `irimi.init()`, and offers to mark your workflows and label the calls irimi
cannot see, asking you at every step. [`SETUP.md`](SETUP.md) is what it follows.

Or install it yourself:

```sh
pip install irimi
```

This installs the SDK, the `irimi` command and the irimi server, and needs Python 3.12 or newer.
An app that only records can `pip install irimi-sdk` instead: the SDK alone, with no dependencies,
on Python 3.10 or newer.

Early development: the rebuild is not released yet.

## Replay a run

A replay runs a recorded run's workflow as the code is now, answers its calls from the recording,
and records the result as a new run. Run it from the app's directory. With `IRIMI_SERVER_URL` set it uses that server; without it, it
reads the runs the app recorded to `.irimi` in that directory:

```sh
irimi replay <run id>
irimi runs <new run id>
```

`irimi replay <run id> --diff` ends by printing how the replay differs from the recorded run,
call by call, as `irimi diff <run id> <new run id>` does.

[`packages/sdk/README.md`](packages/sdk/README.md) says which calls are answered from the
recording, which are faked, which are sent for real, and which writes a replay cannot stop.

## Development

```sh
uv sync
uv run pytest
```

See `CLAUDE.md` for layout and conventions.
