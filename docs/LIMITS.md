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

## GPUs

Job Server reserves NVIDIA GPUs by count, the same way it reserves cores and memory. Set
the **GPU budget** in Settings (or the setup guide; **Use this PC's size** counts the
GPUs `nvidia-smi` reports). A job asks for a number of GPUs. It waits until that many are
free, and when it starts the server picks the devices and sets `CUDA_VISIBLE_DEVICES` for
it, before the administrator's setup lines run. Two jobs therefore never get the same GPU.
A forced job that finds too few free GPUs shares the lowest-numbered busy ones rather
than starting with fewer.

Only NVIDIA GPUs are read, through `nvidia-smi`. The server looks for it on `PATH` and
also where the driver installs it: `System32` or `NVIDIA Corporation\NVSMI` on Windows,
`/usr/bin`, `/usr/local/bin` and `/usr/lib/wsl/lib` elsewhere. A PC without it has no
GPUs as far as the server is concerned. Its dashboards show no GPU cards, and a job that
asks for a GPU is refused.

Like the other budgets, this one is advisory. `CUDA_VISIBLE_DEVICES` tells a CUDA
program which GPUs to use, but it does not stop a program from ignoring it. A job that
reserves no GPUs sees whatever GPUs the PC has, as it always did.

Clients send a GPU request only to a server that lists `"gpus"` in `/capabilities`
(1.10 and later). An older server refuses the field, so Job Manager says so instead of
submitting.
