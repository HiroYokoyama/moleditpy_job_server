# Web UI

Open **http://127.0.0.1:8766/** on the server PC, or the address you set up for other PCs.
Users can submit jobs, follow output, browse job folders, download files, change their
password and revoke their own devices. **Shared queue** shows every user's running and
waiting jobs by name and owner, in the order they start, and each waiting job says how
many jobs are ahead of it. Commands, files and output stay private to each job's owner. Administrators also get queue controls and
**Users & devices**.

The overview shows the same dials as the desktop window, with the last 5 minutes drawn
under each figure; point at a line to read a value. The lines come from the server's own
record, so they are already there when you sign in or reload. The record is kept in
memory only: restarting the server starts it again, and the time it was down shows as a gap.

Each job has a **No.**: its place among all jobs on the server, oldest first, the same in
every user's list and on every page (so gaps in your own numbers reflect other users' jobs). Click a column heading in **Jobs** to sort the page
by it; click again to reverse. The list starts newest first.

Every job can carry a **Note**: free text of up to 2000 characters, for whatever you want
to keep with the job. Enter it when you submit a job (**New job**), or change it later in the job's details
with **Save note**; its owner and administrators can change it in any state, finished jobs
included. The note appears in the jobs list, in the job's details and in **Shared queue**,
so everyone signed in can read it — leave out anything they should not see. The server
stores it and never runs or interprets it.

Administrators can change a job's **Reservation** (cores, memory and, on a server with
GPUs, GPUs) in its details, while it waits or while it runs — for example to correct a
mistaken request. For a running job the change counts at once; the running process itself
is not touched. A running job's GPU count cannot change, because its devices were chosen
when it started.

On a server with NVIDIA GPUs the overview adds **GPU in use now** — the dial is the
average of all GPUs, the graph has one line per GPU, and the key under it lists each GPU's
use and memory — and **GPU budget**, the GPUs reserved out of those available. The submit
form gains a **GPUs** field. Without GPUs neither appears.

Click a job row to open it, and narrow the list by text or by state (unfinished, finished,
failed or stopped). Each page has its own address, so the browser's Back and Forward move
between pages, a reload stays where you were, and a job's address (`#job/<id>`) can be
bookmarked. Lists refresh in the background without flickering.

![Web user administration](web-accounts.png)

![Web job folder browser](web-job-folder.png)

Sign-in lasts at most 15 minutes in that tab. Administrator actions need a sign-in
within the last 5 minutes. Browser sign-in registers no device and saves no password.
