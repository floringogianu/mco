# Diagnosing experiments and reading results

Use this for JSON automation, large experiments, detailed failures, retired trials, or stale runs. Do not read `.mco/state.json` directly; `mco stats` is the supported view.

## Choose the narrowest useful view

| Command | JSON result |
| --- | --- |
| `mco stats --json` | Project level: all experiment summaries, hubs, and warnings; no trial/run lists. |
| `mco stats EXP --json` | Adds `trials[]` with each trial's counts, control, hps, source, env, and replacement lineage. |
| `mco stats EXP --failed --json` | Adds `runs[]` containing FAILED runs instead of `trials[]`; summary counts remain unfiltered. |
| `mco stats EXP --stale --json` | Adds only stale RUNNING runs instead of `trials[]`; hub rows are not filtered by `--stale`. |
| `mco stats EXP/TRIAL --json` | Trial level: all runs of that trial in `runs[]`, with `level: "trial"`; use this to narrow a large experiment. |
| `mco stats EXP/TRIAL --failed --json` | Same failure fields, limited to one trial. Use `--stale` separately when needed. |
| `mco stats EXP/TRIAL/RUN --json` | One run record, `level: "run"`. Do not add `--failed` or `--stale`. |

`--failed` includes FAILED but not ABORTED runs and can include retired trials. Combining `--failed` and `--stale` applies both filters (AND), normally producing no useful failure list. Both filters require an experiment or trial; project and run targets are refused. Their summary experiment counts remain unfiltered.

For a known failed experiment, `mco stats EXP --failed --json` is the minimum call for counts plus per-run exit code/signal, the recorded last stderr line, hps, source/env, and run path. Use that run path to read full `out`/`err` only when the summary is insufficient.

## Fields that drive a decision

Every report has `schema`, `command`, `outcome`, `result`, `warnings`, `errors`, and `next`.

- `experiments[].counts`: READY/RUNNING/DONE/FAILED/ABORTED/CLEANING totals for active (non-retired) trials. `FAILED` selects failure diagnosis; `CLEANING` means interrupted artifact cleanup, not training failure.
- `experiments[].control`: `abort` means automatic starting is disabled; `run` is normal. `retired_trials` is separate from active trial totals. `stale_runs` counts uncertain recorded runs (including retired trials).
- `trials[].counts`, `control`, `hps`, `source`, `env`, `replaces`: narrow failures by trial, distinguish retired trials, and confirm that a new source/config actually differs.
- `runs[].status`, `exit.code`, `exit.signal`, `exit.error`, `path`, `stale`: select individual diagnosis. A signal can leave a null code and error. JSON avoids text-format quirks for abnormal exits.
- `hubs[].host`, `control`, `last_seen`, `stale`, `running`: identify the recorded site and uncertainty. An idle hub disappearing is normal.
- `warnings[].code`: `runs_failed`, `hub_stale`, or `runs_cleaning` needs attention even though `stats` exits 0.
- `errors[].code` and `target`: distinguish missing project/experiment/trial/run, invalid references/arguments, and internal errors.
- `next[]`: stats suggestions are read-only; mutating dry-run suggestions add `--do`. They are suggestions, not authorization, and stats suggestions can omit a necessary `--path`.
- `result.level`: `project`, `experiment`, `trial`, or `run`; `read_at` is the timestamp used for age/staleness calculations.

Experiment totals exclude retired trials, while trial rows and filtered run lists can still include them. Reconcile both before claiming that failures disappeared. Text tables also omit a dedicated CLEANING count column; use JSON for exact health checks.

In 0.1.0, prefer JSON for abnormal deaths: an ABORTED run buried after hub death can have null `exit.code` and `exit.signal` with `exit.error: "hub died"`, which can crash the text single-run view and show `None` in a table. Text single-run detail negates signal numbers, while JSON records the positive signal. Query `mco stats EXP/TRIAL/RUN --json` directly rather than relying on `--failed`, which excludes ABORTED runs.

## Avoid overflowing context

No stats view has pagination or a row limit. Text tables and JSON arrays can both contain thousands of entries. Start at project or experiment level, identify the relevant trial from per-trial counts, then request only that trial/run. Do not print all per-run records merely to find one error.

When `jq` is available, project JSON before displaying it:

```sh
mco stats EXP --failed --json | jq '{
  counts: .result.experiments[0].counts,
  failed: [.result.runs[] | {
    run,
    code: .exit.code,
    signal: .exit.signal,
    error: .exit.error
  }]
}'
```

For many failures, further aggregate by exit code/error/hps in the JSON processor and inspect representative logs rather than every record. Another standard JSON processor is fine; jq is not required by mco or this skill.

## Stale means uncertain

A stale hub has a missing heartbeat or one older than about 60 seconds. This is consistent with a crashed hub, an unreachable/sleeping host, a paused process, filesystem/clock delay, or an unhealthy hub while training survives. It proves neither liveness nor death. RUNNING plus stale is an uncertain recorded state. A fresh heartbeat also does not prove liveness: `stats` reads files and never probes a process or host. A local, non-`--do` `mco go EXP` can separately detect a recorded hub with no local process before its heartbeat becomes stale.

Report `hubs[].last_seen`, affected run references, and the separate evidence needed from the user or operator. Do not kill processes, clear state, start another hub, or declare the host dead from this signal alone.

`--hosts HOST ...` on `stats` only filters the returned hub rows by their recorded host names and the `hub_stale` warnings derived from them. It is not SSH fanout, and it does not filter experiment or run records; an unknown host therefore does not imply there is no affected run or stale hub. `--via HOST` instead executes the read on that host over SSH, against the remote root supplied by `--path` or saved by an earlier `--via` stage; without either it refuses with `path_required`.

## Programmatic failure handling

Stats `outcome: "ok"` only means the read completed. FAILED/stale/CLEANING records still produce exit 0. Read `counts`, `warnings`, and `errors` rather than treating exit 0 as healthy training.

For all commands, invalid arguments exit 2; `failed` exits 1; `partial` exits 3; other outcomes exit 0. `applied` does not mean training completed. A failed mutation is not necessarily atomic, and a partial abort may already have changed control state. Inspect affected targets before deciding what remains to do.
