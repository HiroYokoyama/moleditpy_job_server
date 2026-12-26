# Changelog

Compiled from the GitHub release notes, pull requests and git history. Dates
are those of the GitHub releases.

## 1.13.4 — 2026-12-27

- Outdated Python libraries, such as `cryptography`, are found when the window opens. Until now only missing ones were; with an outdated one the first setup created the administrator and then failed, because the server refuses to start. The message names the installed and the needed versions and gives the command for the Python that MoleditPy uses, with a button to copy it.

## 1.13.3 — 2026-12-23

### Wrong results

- A job's own Python could import this server's packages instead of its environment's (up to 1.13.2, servers installed with pip). The server's `site-packages` came first in the job's `PYTHONPATH`, so a PySCF or Psi4 job in another environment used the server's copy of any package installed in both (`pydantic`, or `numpy` if present), or failed to import it. Jobs now get the `PYTHONPATH` the server was started with. Check the package versions printed by such Python jobs and repeat those that must use their own environment's versions. ORCA, Gaussian, WSL jobs and servers started from the plugin folder are not affected.
- `{memory}` and `{walltime}` in a command give a value with its unit, `8GB` and `24:00:00`, as in Job Manager; they gave `8192` and `86400`, which a program may read in another unit. Both are empty when nothing was requested. A command written for the old plain numbers must be changed. Check jobs whose command used either tag.

### Other fixes

- An input named `job.gjf` or `job.com`, or one with the stem `job` in a command that writes `{stem}.log`, is refused with a request to rename it. Its output has the name of the server's own log, so the result was missing from the file list and the download of a job reported as DONE.
- Windows: a command with `2>&1` or `2> file` no longer fails at the first line a program writes to stderr (Windows PowerShell 5.1). A failing cmdlet or an unknown command still ends the job as FAILED. Commands that set `$ErrorActionPreference` themselves run as before.

## 1.13.2 — 2026-12-23

- A job stopped for its size now says so. A running job is stopped as FAILED once its work folder, scratch files included, passes **Storage per user/job** (`storage_quota_mb`, 1 GiB unless changed), which larger ORCA or Gaussian jobs do easily; until now the only trace was the word `storage_quota`. The reason, and the last line of `job.log`, give the folder's size, the limit and the setting that raises it. Jobs that FAILED with the reason `storage_quota` have to be run again after raising it.
- The limit is shown before it matters: the setup guide asks for it, the Settings tab explains it, `init` prints it and takes `--storage-quota-mb`, the web page's submit form names it, and `/capabilities` reports `storage_quota_mb`. The limit itself and its default are unchanged.
- Dashboard: the job details window shows the reason a job ended.

## 1.13.1 — 2026-12-21

- Web page: scoped the server's `theme_color` setting strictly to the left navigation sidebar (with automatic dark/light contrast for sidebar text, hover states and borders, plus a subtle accent on the login PC card), leaving the main workspace unaffected.
- Web page: added Dark mode support for the main workspace with an `Auto` / `Light` / `Dark` toggle in the header (`Auto` follows the OS `prefers-color-scheme`, and manual choices persist in `localStorage`).

## 1.13.0 — 2026-12-20

- Configurable background color (`theme_color`, optional `#RRGGBB`, default empty). Unset keeps the exact existing appearance in both the desktop dashboard and the web page.
  - Dashboard: `View` menu (`Background color...` / `Reset background color`) and `Settings -> This PC` include a color picker with live preview (cancel restores the previous color) and a Reset button. Card, input and text colors are derived automatically with WCAG contrast >= 4.5 and scoped strictly to the dashboard window.
  - Server: `/api/v1/health` reports `theme_color` and reloads changes from `settings.json` on disk without restarting the daemon; `init --theme-color` accepts it during setup.
  - Web page: follows the server's `theme_color` from `/api/v1/health` via CSS custom properties set through the CSSOM (CSP `style-src 'self'` compliant).
- Editable `after_job` dependencies after submission. Waiting (`PENDING`) jobs can change or clear their predecessor and `chain_any` flag via `POST /api/v1/jobs/{job_id}/dependency`, with self- and cycle-dependency rejection and owner/admin authorization. `/api/v1/capabilities` advertises `"edit_dependencies"`.
  - Dashboard: `Change dependency (after job)...` in the Jobs right-click context menu and `Queue` menu.
  - Web page: `After job` editor panel on waiting job detail pages.

## 1.12.0 — 2026-12-17

- Server load history reaches back three months. The last hour keeps every 10-second sample; older load is kept as averages that grow coarser with age (2 minutes up to a day, 10 minutes up to a week, 1 hour up to 30 days, 3 hours up to three months), with queue counts at their peak so a short burst of jobs still shows. The 6-hour view is now drawn from 2-minute averages. A full history is about 3,500 rows, under 2 MiB of memory. It is still kept in memory only, so a restart begins it again.
- Dashboard: the span buttons run from 5 minutes to 24 hours, and a list at their right end offers 7 days, 30 days and 3 months. The lines open on 5 minutes and, until a span is chosen, widen with the time the window has been open, up to 24 hours. A chosen span is kept. Lines through the averaged stretches break only where the server was not running, and a window left open thins the samples it collects the same way.
- Dashboard: lighter on the PC it runs on. A trend draws at most two points per pixel column (the lowest and highest, so peaks still show), which cuts a long span's repaint by half or more; a window left open re-averages only the samples that crossed into an older band; and a minimized window stops asking the server for updates until it is restored.
- Server: less of the PC spent on the server itself, so more goes to the calculations.
  - A finished job's result files are listed once when the job is opened, in the web page, instead of every 5 seconds; the Refresh button reads them again. The job details window lists a running job's files every 30 seconds rather than with each 5-second update of its log.
  - On Windows the dispatcher no longer asks for each running job's process status every second, which made psutil list every process on the PC; the process's start time already proves it is the same one.
  - A job folder's size is measured with one directory listing per folder rather than a file-system call per file, about 40 times faster on large folders.
  - Where nvidia-smi is, or that it is missing, is remembered for ten minutes, and a GPU reading is shared for 10 seconds, so the dashboard and browsers no longer start an nvidia-smi process every couple of seconds.
  - The 5-second checks for job records needing an update and for activity old enough to archive do nothing while nothing has changed, instead of comparing every job.

## 1.11.0 — 2026-12-17

- `{1}`, `{2}`, ... in a command name the job's input files in the order they were listed, by their path in the job folder, and `{all}` is every file, each its own quoted argument. The server used to fill in only the first file, so Job Manager jobs with several inputs handed the program a literal `{2}`. A number with no file behind it, or `{0}`, is refused when the job is submitted; `${1}` and `[1]` are left to the shell.
- Web page: the submit form has an ordered input file list. Files and whole folders can be dropped on it, chosen with the file and folder pickers or pasted; folders keep their structure in the job folder. Rows are numbered as the command sees them and can be dragged or moved with arrows, renamed or moved into a folder, and removed. Choosing a file with a listed name again replaces it in place.
- Web page: file names the server would refuse (reserved names, duplicates that differ only in case, a file named like another row's folder) are flagged on their row before anything is hashed or uploaded, and the command field shows what each `{N}` stands for and warns about numbers with no file.
- Web page: uploads show progress over all files, can be stopped and continued by submitting again unchanged, hash files over 256 MiB in slices instead of reading them into memory whole, and a file dropped outside the form no longer makes the browser leave the page.

## 1.10.3 — 2026-12-15

- The user input storage quota counts only jobs still uploading, waiting or running. Before, every finished job's inputs counted too, so a user who reached the quota once could never submit again.
- A file that a running job is still writing can be downloaded. The checksum and the length now come from one look at the file, and the client takes the size from the response instead of the earlier listing; a resumed download reuses the digest of a file that has not changed.
- Job inputs are hashed outside the shared database lock, so a large upload no longer stalls other requests; a file that changes while it is hashed is refused with 409.
- Uploads left unfinished for 24 hours are cancelled (`upload_expired`) and their staging folders removed, including when an upload is cancelled by hand.
- One unreadable `done.json` or `worker.json` marks only that job for a recheck, and the dispatcher keeps going. Job records that cannot be written are retried with a back-off.
- WSL: a job whose process group file is missing is no longer marked LOST when it is cancelled.
- Behind Tailscale Serve, every sign-in arrives from the loopback address, so sign-ins there are rate-limited per account and per device, with a shared limit of 200 a minute.
- Finished folder names are limited to 180 UTF-8 bytes, not only 180 characters, and typographic single quotes are doubled when quoting for PowerShell.
- Unknown keys in the settings file are ignored rather than stopping the server from loading it. `pc_cpus` counts only the physical cores of the CPUs the server is confined to.
- The web page stays signed in once the administrator window lapses and then shows the administrator's own jobs, with a note saying so.
- Dashboard: a call stuck behind a queued server operation recovers, job detail refresh works again after its connection is replaced, GiB fields that nobody edited keep their exact megabytes, and the local CA is retired only after the new settings are saved.
- Daemon: `daemon.log` is written as UTF-8, printing never fails on a narrow console, a UTF-8 character is never split between two log pieces, following a log survives rotation, SIGTERM closes the server cleanly without local HTTPS, and the LAN certificate is renewed while the daemon runs.
- Command line: options written before a subcommand are kept, and a short job ID or a state filter finds jobs older than the newest 1000.
- The launcher's Exec line is escaped at both levels the desktop entry specification reads, the companion ZIP ships the client's licence and provenance files, the publication audit detects encrypted and DSA private keys, and the PyPI publish workflow smoke-tests the scripts of the release it publishes.
- Tests that could pass without checking what they claim now fail when they miss it.

## 1.10.2 — 2026-12-14

- Metadata release: re-released to refresh the Zenodo record so it
  picks up the CITATION.cff author metadata from 1.10.1. No code or
  behaviour changes.

## 1.10.1 — 2026-12-14

- Metadata release: added CITATION.cff so Zenodo records list the
  correct author. No code or behaviour changes.

## 1.10.0 — 2026-12-09

- NVIDIA GPUs can be reserved. A job asks for a number of GPUs, the administrator sets how many the server may hand out, and a job that starts is pinned to free devices through `CUDA_VISIBLE_DEVICES`. A waiting job holds until enough are free; a forced job shares busy ones. `/capabilities` lists `gpus`, so a client can tell an older server apart.
- nvidia-smi is found on Windows and Linux even when it is not on PATH (System32, NVSMI, WSL).
- The dashboard and web page show GPU cards only on a server that has GPUs: a dial with the mean use of every GPU and a graph with one line per GPU, with a coloured legend. The running and waiting queue cards are one and a half rows tall, their graphs fill them, and every card has the same height.

## 1.9.1 — 2026-12-05

- The job lists now show when each job started, in the dashboard and on the web. The dashboard drops "(local)" from the Submitted and Started headings and moves the Job ID column last; on the web, form buttons line up with the fields beside them.

## 1.9.0 — 2026-12-05

- Each job folder now holds a server job record, `.moleditpy_server_job.json`, written from the database whenever the job has new activity: owner, note and note history, state, times, command, work directory, the account and machine it ran under, the server id and the event history. The previous file's history is merged in, so the record keeps its history even after old activity rows are archived out of the database.
- Records can be rewritten for every job at once — POST /admin/jobs/write-records, or Queue → "Write job records to job folders..." in the dashboard — which covers jobs submitted before records existed. The record's name is reserved, so uploads cannot replace it, and it can be downloaded like any other job file.

## 1.8.0 — 2026-12-02

- Jobs can carry a note, shown in the dashboard and web job lists and editable in the job details and over the API. A note lives in the job's spec, and every change is recorded as a `job_note_changed` event with the previous and new text. (by @YRyota-lab)
- Jobs are numbered server-wide, and the job lists in both interfaces can be sorted. (by @YRyota-lab)
- A running job's CPU and memory reservation can be edited; before, only a waiting job's reservation could be changed. (by @YRyota-lab)

## 1.7.6 — 2026-12-02

- PySide6-Essentials 6.12.x is allowed, except 6.12.0, which is excluded.

## 1.7.5 — 2026-11-27

- The standalone dashboard keeps its close-button hint when it becomes a window.

## 1.7.4 — 2026-11-27

- **Wrong results**, in earlier versions on Windows: a command placeholder with a suffix could be quoted as separate words, so a job could run with different arguments from the ones submitted. A placeholder and its suffix are now quoted as one word.

## 1.7.3 — 2026-11-27

- The standalone dashboard is given the Window window type, so its close button works on Windows.

## 1.7.2 — 2026-11-26

- A new install-launcher registers the standalone dashboard in the Linux application list and on the desktop.

## 1.7.1 — 2026-11-26

- The standalone dashboard uses the Job Server icon in the Windows taskbar and the macOS Dock, and shows a tray icon. (by @syyysaber)

## 1.7.0 — 2026-11-25

- The execution core that runs jobs on the server is updated to Job Manager 3.17.1. Retired command placeholder spellings are refused instead of being passed through.

## 1.6.4 — 2026-11-24

- The plugin ZIP now ships the README inside it, so the manual travels with the plugin.

## 1.6.3 — 2026-11-24

- Documentation only: the README's long sections moved into docs/, leaving summaries behind, and the README links the Job Manager agent skill.

## 1.6.2 — 2026-11-24

- The web submission form can submit a job with no walltime limit.

## 1.6.1 — 2026-11-22

- Sign-ins are recorded with where they came from. The event log carries the address a password sign-in used, and devices show their last address — and the Tailscale login, for connections that came through Tailscale — as "Last from".

## 1.6.0 — 2026-11-22

- Command-line administration: the server can be started, stopped, restarted and drained from the terminal, with status and logs, sign-in and sign-out, and the queue, jobs, users and devices inspected — the same administration the dashboard offers, without opening it.

## 1.5.0 — 2026-11-21

- On the web, an administrator can hold jobs and change a job's owner, and a priority edited there is kept instead of being reset by the next refresh. The dashboard gains Change owner in the job menu.
- The dashboard shows its messages in a status bar at the foot of the window, and the text above the dashboard tabs is dropped.

## 1.4.5 — 2026-11-21

- The dashboard's message line keeps its height, and status messages that appeared twice are shown once.

## 1.4.4 — 2026-11-21

- The restarting state is shown only in the dashboard banner, not repeated in other messages.

## 1.4.3 — 2026-11-21

- The dashboard recovers when a refresh never starts or its result is lost, instead of leaving the window stuck.

## 1.4.2 — 2026-11-20

- The dashboard window no longer freezes on "Server is not responding" while it waits for an answer.

## 1.4.1 — 2026-11-18

- The server runs cleanly as `moleditpy -r job_server`, and `--help` works when its output is piped instead of shown in a terminal.

## 1.4.0 — 2026-11-17

- Downloads are verified against the X-SHA256 digest the server sends. Result lists for running jobs no longer include digests, so a running job's files are not hashed while it is still writing them.

## 1.3.6 — 2026-11-17

- Hashing a job's result list happens off the dispatcher thread, so building the list no longer stalls job dispatch.

## 1.3.5 — 2026-11-17

- The advisory sits under the trend note in both interfaces, the dashboard gains an About dialog, and the web monitor can filter to Running and waiting jobs.

## 1.3.4 — 2026-11-17

- Waiting jobs are named QUEUED in the job lists, and jobs waiting on a dependency are named PENDING. The web advisory note moved.

## 1.3.3 — 2026-11-17

- The server's description is returned by /health again, and the web monitor names its PC in large type.

## 1.3.2 — 2026-11-17

- A job's result list is stored once, digests included, instead of hashing every result file each time the outputs are listed; the job detail shows the file list first and fills the digests in after. The owner's PC description stays on the server PC. The web sign-in screen has an address of its own.

## 1.3.1 — 2026-11-16

- A running job's disk usage is tracked as its output grows, instead of being measured only when the job ends.

## 1.3.0 — 2026-11-16

- The dashboard can run standalone, without MoleditPy (`python -m job_server gui`), as a modeless window with a full-screen mode.
- Status answers name the PC and carry the owner's description of it; the description is edited in the dashboard and shown in its status banner. Job lists show each job's disk usage.

## 1.2.0 — 2026-11-14

- The names of moved, finished job folders now start with the submission time, so the folders sort in the order the jobs were submitted.

## 1.1.2 — 2026-11-14

- A stop request can interrupt a job folder move that is still in progress.

## 1.1.1 — 2026-11-14

- The supervisor's and dispatcher's background loops use less CPU. A job whose process group is gone — on Linux and WSL, one whose supervisor has certainly stopped — is released at once instead of being held for a recheck.

## 1.1.0 — 2026-11-14

- Activity log rows older than three months are moved into monthly archive files, so the live log stays small without losing history. startup.log is timestamped, daemon starts and stops are recorded in daemon.log, and sign-in failures are logged instead of routine successes.

## 1.0.0 — 2026-11-13

- First stable release. The only code change since 0.13.3 is that native job waits get the same Windows timeout budget as the Job Manager tests.

## 0.13.3 — 2026-11-13

- The overview trend lines stay inside their cards when the browser's and the server's clocks differ. Holding a job re-checks the session inside the hold transaction.

## 0.13.2 — 2026-11-13

- The dashboard job list shows each job's reservation and elapsed run time, and times are shown without a UTC offset.

## 0.13.1 — 2026-11-13

- Job folder downloads now include the job log and the job script in the ZIP. The dashboard opens on the active jobs.

## 0.13.0 — 2026-11-13

- Waiting jobs can be held, and an administrator can change a waiting job's reservation. A job may reserve 0 cores and 0 memory: it reserves nothing and always fits the budget. The web layout adapts to phones.

## 0.12.2 — 2026-11-13

- The CPU budget is counted in physical cores, and the dial marks where every core is busy — red as the cores fill, purple past the limit. GiB is always shown to one decimal place, and each trend's scale is named at the top line's right end. README screenshots were retaken.

## 0.12.1 — 2026-11-12

- Trend lines run up behind their figures, with headroom and a round top to the scale.

## 0.12.0 — 2026-11-12

- The dashboard shows dials and 15-minute trend lines. The server records its own load history, the web interface draws the same history, and the span the trends cover can be chosen.
- Job lists keep their place across refreshes; on the web, job rows are clickable and the list has a state filter, and the job details window follows a job that has not finished.

## 0.11.0 — 2026-11-12

- Finished jobs are moved into a per-user finished-jobs folder, and jobs that ended earlier without being moved can be queued for moving. server.db is backed up. The web interface shows the signed-in user more clearly.

## 0.10.1 — 2026-11-11

- Reserved job files are refused under their Windows 8.3 short names as well, closing a way to write a reserved file by its short alias.

## 0.10.0 — 2026-11-11

- Every user can see the shared queue and how many jobs are waiting ahead of their own.

## 0.9.1 — 2026-11-11

- Documentation only: a guide for connecting from a Mac, and the README describes the 0.9.0 setup and restart behaviour.

## 0.9.0 — 2026-11-11

- Setup, saving and stopping are less fiddly: `init` is a complete one-command setup, saving asks for a restart only when a save actually changed something, and Start can recover a server that stopped badly.

## 0.8.1 — 2026-11-11

- New passwords must be at least 4 characters. Otherwise test and documentation fixes: intermittent Windows test failures, and the DOI badge in the README.

## 0.8.0 — 2026-11-06

- Account administration is rebuilt in the desktop and web interfaces: password change and reset, re-enabling accounts, role changes and per-user usage reporting.
- A new server starts sized to its PC, and the CPU reading is corrected. An administrator can release a job the server can no longer follow.

## 0.7.0 — 2026-11-05

- Job folders can be browsed and downloaded securely: a job's owner can look through its folder and download its files.

## 0.6.2 — 2026-11-05

- The server can listen on several LAN addresses and under a .local name. The local CA is limited to one .local name, and CA bootstrap no longer requires the fingerprint to be typed in.
- A job working directory setting is added, and Settings is tidied. Guides cover trusting the local CA in a browser, connecting from another PC, and firewall setup on Linux and Mac servers.

## 0.6.0 — 2026-11-05

- Local HTTPS with the server's own CA: the server can create a local certificate authority and serve native HTTPS with it. CA exports and existing certificates are validated, and a local CA that could issue certificates beyond private addresses is refused.
- Direct LAN listening is fixed and the Web access URLs are unified. Server controls wait for confirmed lifecycle changes, and sessions are rechecked before job mutations.

## 0.5.0 — 2026-11-05

- Optional private-LAN HTTP connections. HTTPS remains the default; LAN HTTP needs an explicit opt-in and accepts only private IPv4/IPv6 literal addresses. LAN and Tailscale origins can be registered together in Settings or the setup guide, and saved connection addresses can be copied from the Server menu.
- HTTP clients bypass environment proxies and refuse redirects; authentication and exact browser-origin checks remain enforced. LAN HTTP is unencrypted, including passwords, tokens and job contents, so it is for a trusted LAN. Job Manager 3.8.3 adds the matching per-host client option.

## 0.4.3 — 2026-11-03

- The dashboard gains a status banner and a single menu entry, and sizes are shown in GB.

## 0.4.2 — 2026-11-03

- `walltime_seconds` defaults to 0 — no time limit — instead of every job needing a limit set.

## 0.4.1 — 2026-11-03

- The web job list refreshes as jobs are submitted and complete, and reloading the web page preserves the sign-in.

## 0.4.0 — 2026-11-03

- Guided first-run setup, which ends signed in on the desktop once the administrator account is created. Web sign-in uses temporary password-authenticated sessions with a bounded lifetime, without device keys; disabling web access also rejects existing sessions.
- Administrator queue controls appear in the desktop and web job details: queue priority and an explicit Force run, which is revoked if administrator authority is removed. Web users and devices refresh after changes made from other clients.

## 0.3.3 — 2026-11-03

- Release metadata only: the plugin registry compatibility metadata is stated explicitly.

## 0.3.2 — 2026-10-29

- **Wrong results**, in earlier versions on macOS: cancelling a job could leave it recorded as RUNNING with NEEDS_RECHECK after the program had already exited. The process-group shutdown now reaps an exited leader and retries the signal; real permission failures remain errors.
- The release is published to PyPI with Trusted Publishing and PEP 740 attestations, using the same wheel and sdist as the GitHub release. Installed-package integration tests against the real Job Manager were added, run manually across Ubuntu, Windows and macOS.

## 0.3.1 — 2026-10-26

- Monitoring writes far less to the database. Job Manager backends can reuse bounded, expiring authentication snapshots in memory instead of creating a new challenge, session and authentication event for every poll; the cache is per server, credential and TLS policy, and is dropped on credential or trust changes or a 401.
- Reconciliation skips repeated transactions for an unchanged NEEDS_RECHECK reason, and stale snapshots cannot overwrite jobs that have finished. Uncertain allocations stay reserved and jobs are never relaunched automatically. The client side needs Job Manager 3.3.2 or later.

## 0.3.0 — 2026-10-25

- Execution, validation and browser-session fixes from a full source audit. **Wrong results**, in all earlier versions: a literal command such as `$null` or `0` could alter the PowerShell supervisor, and the payload marker was replaced wherever it appeared in a command; only the standalone marker is replaced now, so the command submitted is the command that runs.
- Bash wrappers for Windows-to-WSL execution are written with LF line endings, and background descendants are cleaned up before reservations are released. Non-boolean security settings, blank commands, malformed remote job IDs and invalid walltime fields are rejected. Late browser responses arriving after sign-out or a selection change are ignored.

## 0.2.1 — 2026-10-21

- Dashboard worker callbacks are fixed, and the bundled companion Job Manager source is updated.

## 0.2.0 — 2026-10-19

- Migrated to PySide6 for MoleditPy 5, and the plugin declares support for MoleditPy 5.0.0 through 5.x. First-party code is relicensed to LGPL-3.0-or-later.

## 0.1.4 — 2026-10-14

- First-run administration is fixed, and the dashboard's feedback for an action stays visible instead of flashing past. The simpler Tailscale HTTPS setup is explained for LAN users.

## 0.1.3 — 2026-10-14

- When a library the server needs is missing, the error now says which one. The companion Job Manager ZIP is kept out of releases.

## 0.1.2 — 2026-10-13

- A loopback listener that turns out not to be this Job Server is refused. A manual release can skip the registry update.

## 0.1.1 — 2026-10-13

- Credentials are revalidated before privileged writes, and HTTP size and range validation is hardened. Windows-to-WSL job submission and its limits are documented.

## 0.1.0 — 2026-10-13

- First release: an authenticated Job Server that runs MoleditPy jobs for several users — submission and execution with shared admission against the server's CPU and memory budget, a plugin dashboard inside MoleditPy and a web dashboard, and plugin packaging that does not depend on runtime build tools.
