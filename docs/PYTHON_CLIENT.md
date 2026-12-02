# Python client

```python
from job_server.client import JobServerClient

client = JobServerClient("https://compute.example.org", "device.key")
# Once per device: client.enroll("alice", initial_password)
job = client.submit(
    {"name": "example", "command": "mycommand {input} > {stem}.out",
     "resources": {"cpus_per_task": 2, "memory_mb": 1024, "walltime_seconds": 3600}},
    {"input.inp": "./input.inp"},
    idempotency_key="b176bbfe-bc31-463e-af17-18a2f0678dbd",
)
status = client.request("GET", f"/jobs/{job['id']}")
client.download(job["id"], "result.out", "./results/result.out")
```

A job may carry a `"note"`: free text of up to 2000 characters, kept with the job and
shown in the job lists and the shared queue to everyone signed in. It is never run or
interpreted. Change it later, in any state, as the job's owner or an administrator:

```python
client.request("POST", f"/jobs/{job['id']}/note", {"note": "revised text"})
```

Job lists (`GET /jobs`, `GET /admin/jobs`) give each job a `number`, its place among all
jobs on the server, oldest first. `GET /capabilities` lists `job_notes`, `job_numbers` and
`edit_running_resources` when the server offers them; an older server rejects a `note`.
`POST /admin/jobs/{id}/resources` changes the reservation of a waiting or running job.

Reuse an idempotency key to retry a submission. Uploads and Python downloads resume and
verify SHA-256. Browser downloads hold the file in memory, so use Python for large results.
