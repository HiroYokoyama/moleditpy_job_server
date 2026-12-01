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

## Queue order

Waiting jobs start in this order: force-run requests first, then higher priority, then
users by turns (below). **Active jobs per user** and **Queued jobs per user** cap how many jobs
one user may have running and waiting.

With **Users take turns in the queue** (Settings > Resources, `fair_queue` in the settings
file; on by default) jobs of equal priority start by turns instead of strict submission
order: every user's next job before anyone's following one, counting the jobs each user
already has running, so a user with fewer jobs running goes first. A user who
submits a batch of ten jobs therefore no longer keeps a colleague's single job waiting
behind all ten:

| Submitted | First come, first served | Users take turns |
|---|---|---|
| a1 a2 a3 b1 b2 c1 | a1 a2 a3 b1 b2 c1 | a1 b1 c1 a2 b2 a3 |

Priority and force run still come before turns, a held job does not use its owner's turn,
and a job waiting for its predecessor keeps its place but is passed over until it may run.
Turn it off for strict first come, first served. The shared queue, "jobs ahead" and the
dispatcher all use the same order. Like the other settings, it applies after a restart.

### After a long job

With users taking turns, a user whose job ran for **3 days** or more (**Long job from**,
`long_job_hours`, default 72) waits behind everyone else for **2 days** after that job ended
(**Wait after a long job**, `long_job_cooldown_hours`, default 48; 0 turns it off). During
that time their waiting jobs start after other users' jobs of the same priority, but still
start whenever nothing else is waiting, so the PC does not stand idle. Afterwards they take
turns as usual. A job counts by how long it ran, whatever it ended with (done, failed,
cancelled or lost). Priority and force run still come first, so an administrator can let a
job through. The shared queue marks such jobs with `"cooldown": true`.
