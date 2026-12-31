# Working on a cluster

Read this before using `--via`, `--hosts`, GPU options, or more than one process per host. Host names, shared paths, GPU IDs, and process limits must come from the user or project; never infer them.

## Shared project roots and host options

Experiments live under `ROOT/results/EXP`; source snapshots and managed environments also live under `ROOT`. Hosts accessing the same experiment need the same absolute `ROOT` on a shared filesystem.

- With neither remote option, mco reads state and checks processes locally. Local `go` cannot detect a hub running on another machine.
- `--via SSH_HOST` runs `stage`, `extend`, `stats`, `abort`, `retire`, or `clean` on that host over SSH. `--path ROOT` is the remote project root. Without an explicit path, a remote root saved by an earlier remote stage can be reused; otherwise mco refuses with `path_required`, so supply `--path`.
- `stage --via` takes source and config from the local current project, uploads them, and stages on the remote root. mco can install its self-contained launcher beneath that root; a remote login `PATH` does not need to contain `mco`.
- `go --hosts SSH_HOST ...` and `abort EXP --hosts SSH_HOST ...` fan out over SSH. They require the same shared root; abort host fanout accepts an experiment only. Do not combine `--drain` with `--hosts`: host abort is immediate, not a drain.
- `--hosts` on `stats` is different: it only filters hub rows, without SSH and without filtering runs.

SSH aliases can differ from recorded short hostnames. Go results include both the recorded `host` and connection `ssh`; warnings tell which name later host filters use. Use recorded names for stats filters and host-scoped recovery, not guessed aliases.

A typical remote stage, with all three placeholders supplied by the user/project, is:

```sh
mco stage CONFIG --name EXP --runs 3 --via SSH_HOST --path SHARED_ROOT
mco stage CONFIG --name EXP --runs 3 --via SSH_HOST --path SHARED_ROOT --do
mco stats EXP --via SSH_HOST --path SHARED_ROOT
```

This example lets mco construct an environment from the project's `pyproject.toml`. For an existing environment, use the project-approved `--env` value that is valid at the shared remote root. Preview source/environment paths and warnings before applying.

A multi-host start takes its explicit resource policy from the project/user:

```sh
mco go EXP --hosts SSH_HOST_A SSH_HOST_B --max-procs N --path SHARED_ROOT
```

Require every requested host to say `ready` before applying. One host can be ready while another is blocked, and a mixed multi-host preview can return `partial` (exit 3). Never apply that original mixed plan or automatically launch on the ready subset. Report all host conflicts and stop without `--do`. Only a new explicit user request to launch on the free subset permits a separate narrowed preview:

```sh
mco go EXP --hosts SSH_HOST_A --max-procs N --path SHARED_ROOT
mco go EXP --hosts SSH_HOST_A --max-procs N --path SHARED_ROOT --do
mco stats EXP --path SHARED_ROOT
```

Do not add `--force` when a row says another experiment has a hub. Explain the conflict; never silently narrow the requested placement. One apply can start hubs on several hosts, independently rather than atomically; even after an all-ready preview, a competing launch or host failure can produce partial starts. Inspect affected hosts rather than blindly retrying, and do not assume the tool reserved resources. Host checks discover mco-managed hubs; they do not establish that arbitrary non-mco CPU processes, external jobs, or actual GPU capacity are free. Do not claim general resource availability from a ready preview.

## Hubs and process management

A hub is a detached worker started by `go`, normally one active hub per host. It registers its host/resource limits, maintains a heartbeat, claims READY runs up to its process limit, writes per-run logs, and exits when it has no work. `go` can start another hub when new work is pending.

Checks of live local/remote processes are performed on the host executing `go`. Stats instead reads recorded state and heartbeat files, not process tables. A stale (old or absent) heartbeat is uncertain, not a confirmed crashed host. A `dead_hub` refusal from `go` concerns a recorded hub lacking a detected process for that experiment; it is not permission to start around it, and `--force` does not bypass it. `other_hub_running` concerns a different experiment; never resolve it with `--force` unless an informed user explicitly chooses that override after seeing the conflict.

Abort `--hosts` always uses SSH, even for a machine also used locally; there is no local-host shortcut. If such SSH is unavailable, host recovery can fail, so report that rather than invoking hidden workers or editing state. A local abort of an unresponsive hub can return `partial`, exit 3 while runs remain recorded as RUNNING. Do not repeatedly abort or assume it rolled back. Host-scoped death/bury operations belong to informed, confirmed recovery.

## GPUs and process limits

Without GPU options, training is CPU-only: the hub sets `CUDA_VISIBLE_DEVICES` to an empty string. The default process limit is one process with zero processes per GPU, but use defaults only when the user/project permits that local CPU policy.

- `--max-procs N` caps concurrent processes for a hub.
- `--gpus G ...` selects specific GPU IDs and requires `--procs-per-gpu N`.
- `--procs-per-gpu N` without `--gpus` asks mco to discover suitable GPUs with `nvidia-smi`.
- A run assigned GPU G sees `CUDA_VISIBLE_DEVICES=G`.

On a host without `nvidia-smi`, requesting GPU discovery/options can produce an unhandled executable-not-found error. Do not probe random GPUs or add GPU flags on a known CPU-only host. Conversely, the absence of local GPUs says nothing about user-approved remote hosts.

Check help on the installed version for uncommon environment/remote staging flags, and compare every host row, GPU list, max-procs value, and path in a dry run before adding `--do`.
