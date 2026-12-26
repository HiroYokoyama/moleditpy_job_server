# Execution and limits

- Linux native and WSL-native daemon: Bash and process groups.
- Windows native: PowerShell `-NoProfile -NonInteractive`, suspended launch into a
  Windows Job Object before execution, process-tree cleanup on cancellation.
- Windows-hosted WSL: configure `executor: "wsl"`, an approved `wsl_distribution`,
  and a `/home/...` `wsl_root`. Upload/commit/work directories live in the distribution
  through its UNC filesystem; commands run through `wsl.exe` and `setsid`.
- CPU/RAM limits are **advisory queue budgets**, not kernel-enforced usage limits.
  Walltime and output storage checks stop offending jobs. **Storage per user/job**
  (`storage_quota_mb`, **1 GiB** unless changed) limits the work-directory size of each
  job, scratch files included, and a user's queued inputs together. A running job is
  measured every 10 seconds or more and stopped as FAILED once it is over; its reason and
  the last line of `job.log` then name the limit. Large ORCA or Gaussian jobs can write
  many GiB of scratch, so raise it to what the disk can spare per job, in the setup guide,
  the Settings tab, or with `init --storage-quota-mb`, and restart the server.
  The web page shows the limit on the submit form, and `/capabilities` reports it.
- Dependencies use server job IDs. Failed dependencies remain visibly BLOCKED unless
  `chain_any` is set. Arbitrary existing directories, HPC module/directive options,
  scheduled start times and force-run at submission are rejected. An administrator can
  force a waiting job afterwards (`moleditpy-job-server jobs force-run`).
- An ambiguous dispatch claim or missing supervisor is held with `NEEDS_RECHECK`,
  preserving its allocation and never automatically executing it again.
- Repeated reconciliation of an unchanged `NEEDS_RECHECK` warning does not start
  another update transaction. Uncertain jobs remain RUNNING with allocations reserved
  until an administrator chooses **Mark as lost**, which the server refuses while the
  job's own supervisor is still running.
- Job Manager backend operations reuse bounded in-memory authentication state;
  polling no longer creates a session and authentication event each time. Reuse is
  isolated by server/credential/TLS trust, respects expiry and administrative freshness,
  and is invalidated by key/trust changes or HTTP 401. Bearer tokens are not persisted.
- Privileged administrative operations require device authentication within 5 minutes.
- Automatic deletion is off; data and the idempotency ledger are retained.

This is a trusted-user service. Arbitrary commands have the OS account's permissions:
HTTP ACLs and working directories do not isolate mutually untrusted jobs. See
[SECURITY.md](../SECURITY.md) and [the specification audit](SPEC_AUDIT.md).
