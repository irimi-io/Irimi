# irimi

Shadow runs for AI agents. Record a workflow run in production, replay it with one change (a model,
a prompt, code) with every write faked, and see how the two runs differ.

```sh
pip install irimi
```

## Replay a run

A replay runs a recorded run's workflow as the code is now and records the result as a new run.
Calls that match the recording are answered from it. Writes sent through the HTTP clients irimi
intercepts (httpx, httpx2, requests, urllib3 and aiohttp) and calls to functions marked
`@irimi.function(write=True)` are never performed; a read with no match is sent for real. The
workflow must live in a module that can be imported. Run the replay from the app's directory, with
`IRIMI_STORE_URL` set:

```sh
irimi replay <run id>
irimi runs <new run id>
```

The `irimi` command comes from the irimi command line, which is not published yet:
`pip install irimi` does not install it.

A replay stops when it finds a client irimi cannot intercept, such as a database driver
(psycopg, SQLAlchemy, redis and others) or an HTTP client irimi could not patch. It checks once
the workflow's module has been imported, and again whenever the workflow imports such a client
later. Label every write through it `@irimi.function(write=True)`, then allow it by name with
`irimi replay <run id> --dangerously-allow-unpatched psycopg` or
`irimi.init(dangerously_allow_unpatched=["psycopg"])`.

Some writes still really happen: those through a client irimi does not know by name, and HTTP sent
through `urllib.request` or `http.client`, which irimi does not intercept. Code that catches the
refusal keeps the replay running, without the driver it tried to import.

Early development. Source and issues: https://github.com/irimi-io/Irimi
