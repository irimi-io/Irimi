# irimi

Shadow runs for AI agents. Record a workflow run in production, replay it with one change (a model,
a prompt, code) with every write faked, and see how the two runs differ.

https://github.com/user-attachments/assets/234e5e84-d2d8-47de-9843-60b6ddf5a0df

[irimi.io](https://irimi.io)

## Set up

Paste this into Claude Code, or any coding agent, from your project's directory:

```text
Set up irimi in this project. Follow https://irimi.io/setup.md and ask me before each step.
```

It installs irimi, adds `irimi.init()`, and offers to mark your workflows and label the calls irimi
cannot see, asking you at every step. [`SETUP.md`](SETUP.md) is what it follows.

Or install it yourself with `pip install irimi` (Python 3.12 or newer). An app that only records
can `pip install irimi-sdk` instead: the SDK alone, with no dependencies, on Python 3.10 or newer.

## Demo

A refund agent with one read and one write. `agent.py`:

```python
import irimi


@irimi.function(read=True)
def look_up_order(order_id: str) -> float:
    return 24.99


@irimi.function(write=True)
def issue_refund(order_id: str, amount: float) -> None:
    print(f"Refunded ${amount:.2f} on order {order_id}")


@irimi.workflow
def handle_refund(order_id: str) -> None:
    total = look_up_order(order_id)
    issue_refund(order_id, total)
```

`main.py`:

```python
import irimi

from agent import handle_refund

irimi.init()
handle_refund("4821")
irimi.flush()
```

Run it once. irimi records the run to `.irimi` in that directory:

```console
$ python main.py
Refunded $24.99 on order 4821
$ irimi runs
35e0527e48117619695264953b5f805d  handle_refund  2026-11-30T20:06:01Z  0.1ms  ok  -
```

Now break it: change the refund in `agent.py` to `issue_refund(order_id, total * 100)` and replay
the run.

```console
$ irimi replay 35e0527e48117619695264953b5f805d --diff
replayed 35e0527e48117619695264953b5f805d as 85d691c506d8bf57b237dd5d4ff6a577
irimi runs 85d691c506d8bf57b237dd5d4ff6a577 shows it

diff  35e0527e48117619695264953b5f805d  85d691c506d8bf57b237dd5d4ff6a577
input  same
output  same
writes  changed
calls  2 same, 1 changed, 0 new, 0 missing

workflow handle_refund  same
  function look_up_order  same
  function issue_refund  changed
    input.args.1  24.99 -> 2499.0
```

The lookup is answered from the recording and the refund is faked, so nothing is refunded and
nothing prints. The diff shows the change would have refunded $2,499 instead of $24.99.

With `IRIMI_SERVER_URL` set, runs are recorded to that server instead, and `irimi` reads them from
there.
[`packages/sdk/README.md`](packages/sdk/README.md) says which calls are answered from the
recording, which are faked, which are sent for real, and which writes a replay cannot stop.

## Development

```sh
uv sync
uv run pytest
```

See `CLAUDE.md` for layout and conventions.
