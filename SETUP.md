# Set up irimi

This guide is for a coding agent setting up irimi in a user's project. irimi records runs of an AI
agent's workflows in production, replays a run with one change (a model, a prompt, code) with
every write faked, and shows how the two runs differ.

## How to work

- Ask the user before every step and wait for the answer. Ask one thing at a time. When you found
  options, list them and put the one you recommend first.
- Once the user says yes, make the change yourself, then show what you changed.
- Do not commit, push or deploy unless the user asks.
- Before running anything that calls real services or an LLM, say what it will call and ask.

## 1. Choose what to do

Ask:

- Install the library only, or do a complete setup: install it, call `irimi.init()`, mark the
  workflows and label the calls irimi cannot see?
- If the project is a git repository: work on a new branch, or on the current one? For a new
  branch, propose a name.

## 2. Choose where

- If the repository holds more than one Python project or service (several `pyproject.toml`,
  `requirements*.txt` or `setup.py` files, or several apps), list them and ask which to set up.
- Find how the project manages dependencies (uv, Poetry, pip with requirements files, Pipenv, or
  another tool) and which Python it runs on. Say what you found and ask the user to confirm.

## 3. Install

- The app needs `irimi-sdk`: the SDK alone, with no dependencies, on Python 3.10 or newer. Add it
  as a normal dependency, with the project's own tool.
- Replaying and comparing runs needs `irimi`: the `irimi` command and the irimi server, on Python
  3.12 or newer. A replay imports the app's workflow, so `irimi` goes in the environment the app
  runs in. If the project is on Python 3.12 or newer, offer to add it as a development dependency.
  If not, tell the user replays need Python 3.12.
- Check that `import irimi` works in the project's environment.

If the user chose to install the library only, stop here and sum up what you installed.

## 4. Call `irimi.init()`

- Find where the app starts: its main module, the web app's factory, a worker's startup, or its
  settings. `irimi.init()` runs once in every process that runs workflows, including worker
  processes a workflow starts, before any workflow runs. A replay imports a workflow's module
  rather than starting the app, so the best place is one that importing a workflow's module also
  runs, such as the package's `__init__.py`. Propose the place and ask.
- Recordings go to an irimi server when `IRIMI_SERVER_URL` names one. Without it, they are written
  to `.irimi` in the directory the app runs from, and the `irimi` command run from that directory
  reads them, so trying irimi on a developer's machine needs no server. Ask whether the user has a
  server for the environments where the app is deployed.
- Ask which environments should record (production, staging, a developer's machine) and what each
  is called. Each sets `IRIMI_ENVIRONMENT`, and `IRIMI_SERVER_URL` and `IRIMI_API_KEY` when it
  sends to a server. In an environment that should not record, `irimi.init()` must not run: ask
  how the project tells its environments apart, and propose calling it only where it should. Ask where the project keeps its environment settings (a `.env` file, settings modules,
  deployment manifests) before changing them. Do not hard-code a server URL or a key. If nothing
  in the project loads a `.env` file, do not add a loader; tell the user which variables to set.
- irimi names each deployment by its git commit. If the app runs where there is no git checkout,
  ask what identifies a deployment and pass it as `IRIMI_VERSION`.

```python
import irimi

irimi.init()
```

## 5. Mark the workflows

- Read the whole codebase for the app's units of work: a function that handles one request, job,
  task or conversation turn. Most of an agent's call an LLM, directly or through the code they
  call; list the ones that do not as well, and say which they are.
- List what you found in plain English, each with where it is, for example: "The consumer checkout
  workflow, `shop/checkout/agent.py:run_checkout`, called by the `POST /checkout` handler." Ask
  which to mark.
- A workflow can be replayed when it is a module-level function in a module that can be imported,
  not in a script run directly, and its arguments are plain data (strings, numbers, lists, dicts),
  dataclasses or Pydantic models. If the natural entry point takes a request object, a database
  session or a client, propose marking the function it passes plain data to instead.
- Mark each one the user picks with `@irimi.workflow`. Add `name=` when the function's name does
  not say what the workflow does.

```python
@irimi.workflow(name="consumer-checkout")
def run_checkout(order: Order) -> Receipt: ...
```

## 6. Label the calls irimi cannot see

irimi records HTTP calls made through httpx, httpx2, requests, urllib3 and aiohttp, which covers
LLM SDKs built on them such as OpenAI's and Anthropic's, and fakes the writes among them in a
replay. It does not record anything else: a database, a queue, gRPC, files, or HTTP sent through
another client such as `urllib.request` or `http.client`. Some of these clients irimi knows by
their import name: `psycopg`, `psycopg2`, `asyncpg`, `pymysql`, `MySQLdb`, `sqlalchemy`,
`pymongo`, `redis`, `kafka`, `pika` and `grpc`. A replay stops when the app loads one of them,
until the user allows it. A write through any other client, such as `sqlite3` or a file, really
happens in a replay unless it is labeled.

- Read the code the marked workflows reach for calls irimi cannot see. List the functions
  that make them in plain English, each with where it is and whether it reads or writes, for
  example: "Saves the order to Postgres, `shop/orders.py:save_order`, through psycopg, a write."
  Ask which to label.
- Label a write `@irimi.function(write=True)`: a replay does not run it, and returns what the
  recorded call returned. When the recording has no such call, the replay returns `fake=`, or
  `None` without one. If the caller uses what it returns, add `fake=` with a value shaped like the
  real one, and ask the user what it should be.
- Label a read `@irimi.function(read=True)`: a replay answers it with the value it returned in
  the recording. A function whose value changes from run to run, such as one that reads the clock,
  can be labeled a read too, so the replay sees the recorded value.
- If a write sits inside a larger function, propose moving it into a small function of its own so
  it can be labeled, and ask first.
- Once every write through one of the clients irimi knows by name is labeled, offer to allow that
  client, which tells a replay to trust the labels. Only those names have any effect:

```python
irimi.init(dangerously_allow_unpatched=["psycopg"])
```

```python
@irimi.function(write=True, fake={"order_id": 0})
def save_order(order: Order) -> dict[str, int]: ...


@irimi.function(read=True)
def load_customer(customer_id: str) -> Customer: ...
```

## 7. Check it works

- Run the project's tests, and its linter and type checker if it has them.
- Offer to record one run: run a marked workflow from the app's directory, then `irimi runs` lists
  the run and `irimi runs <run id>` shows it. `irimi replay <run id> --diff` replays it and prints how the
  replay differs. A replay answers a call from the recording when its request is unchanged; an
  LLM call whose request changed is sent for real.

## 8. Sum up

Tell the user what you installed, where `irimi.init()` is, which workflows you marked, which
functions you labeled, which environment variables each deployment needs, and anything left to
do. Offer to commit the changes.
