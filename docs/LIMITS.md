# Limits

CPU and memory budgets are **advisory**: they decide when jobs start, not what a job may
use. The CPU budget counts physical cores, and a new server starts at this PC's core
count rather than its thread count: with hyper-threading a PC has more threads than cores,
and calculations rarely gain from the extra ones. On Linux only the CPUs the server may
run on count (`taskset`, containers, systemd limits). All jobs share the service OS
account, so they are not isolated from each other.
This is a service for trusted users. See [SECURITY.md](../SECURITY.md) and
[Execution and limits](EXECUTION.md).

**CPU in use now** is a share of every thread, so 100% means all threads are busy. When
the PC has more threads than cores, a dotted line on its trend ("Phys. cores") and a
dotted tick on its dial mark where every core is busy. The dial's colour follows the cores: green, amber from 70% of them, red from 90%
up to every core busy and a little beyond (10 points of the whole PC, since the OS uses some too), and purple past that, when jobs share cores with hyper-threads.

## Policy for AI agents

An administrator may give the server a page of rules for AI agents: **Agent policy page**
(Settings > Resources, `policy_url`, an `http://` or `https://` address such as a page on the
lab's intranet; empty by default, which turns this off). The server fetches the page, at most
once an hour, and keeps the last copy it got if the page cannot be reached.

Jobs that Job Manager submits for a program through its Local API carry the header
`X-Job-Origin: local-api`. While a policy page is set, the server refuses such a job with
`428 policy_ack_required` unless the same user and device confirmed the current copy within
**Policy confirmation lasts** hours (`policy_ack_hours`, default 24). A changed page needs a
new confirmation at once. Jobs submitted by hand are not asked.

| Request | What it does |
|---|---|
| `GET /api/v1/policy` | The page's address, its text, the SHA-256 of the fetched copy and how long a confirmation lasts |
| `POST /api/v1/policy/ack` `{"sha256": "..."}` | Confirms that copy for this user and device (`409 policy_changed` if the page changed since) |

If the page has never been fetched, Local API jobs are refused with `503 policy_unavailable`.
This is a reminder for well-behaved clients, not a security boundary: the server cannot tell a
program from a person, nor whether the page was actually read.
