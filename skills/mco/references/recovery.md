# Recovery and destructive operations

Read this before aborting, retiring, cleaning, retrying, or replacing work. Diagnosis does not grant permission to recover. Every operation below follows the main skill's preview/apply/check transaction; stop, reset, retirement, and deletion require fresh confirmation after their previews.

## Retry unchanged work versus replace fixed work

Use this retry only after establishing that source, environment, and effective config should remain identical. If any must change, skip directly to retirement plus replacement below. For a transient FAILED or ABORTED run with unchanged inputs:

```sh
mco clean EXP --crashed-only
```

Narrow the target to `EXP/TRIAL` when appropriate. Check that the preview selects only intended runs and whether `clears_abort` is true. The reset preserves `out`, `err`, metrics, and other artifacts. Confirm, then apply exactly the previewed command:

```sh
mco clean EXP --crashed-only --as-of REVISION --do
```

Preserve the dry-run's generated `--as-of REVISION`; it is a state-revision cutoff, not a timestamp, and prevents newer outcomes from entering the deletion/reset plan. Afterward inspect `stats`. New READY work requires a separate user-requested, previewed `go`.

When code, environment, or configuration must change, cleaning would retry the old stored inputs. To replace only an affected trial, first preview retirement. Later commands use `CONFIG_DIR`, the directory containing `default.yaml` and optional grid files (usually `config`), not a grid YAML file:

```sh
mco retire EXP/TRIAL
```

Show its runs, explain that retirement preserves files but removes the trial from active totals with no unretire, and ask. Apply once confirmed:

```sh
mco retire EXP/TRIAL --do
```

Then preview the corrected replacement:

```sh
mco extend EXP CONFIG_DIR --source . --env ENV --replace-retired
```

Check that the source/environment/config really changed and that the preview links only the intended retired trial to a replacement. Apply as a requested group-B operation:

```sh
mco extend EXP CONFIG_DIR --source . --env ENV --replace-retired --do
mco stats EXP --json
```

In stats, `trials[].control` identifies retirement and `replaces` identifies lineage; the old trial remains. Replacement needs changed source, environment, or effective config. New trials use source supplied by `--source`; without it, local edits can be ignored with only a warning. Starting replacement runs is again a separate `go` decision.

`extend EXP/TRIAL --runs TOTAL` is for extra replicas only. It neither resets failed runs nor incorporates a code fix, and an experiment-wide `--runs` extends every active trial.

## Stop now, drain, or retire

- `mco abort EXP` requests immediate stop, sets experiment abort control, and normally terminates active training as ABORTED. Queued runs stay READY and files remain. `go` cannot resume until a clean clears abort control.
- `mco abort EXP/TRIAL` does the same at trial scope. Despite accepting an `EXP/TRIAL/RUN` reference, abort treats it as the **whole trial**; do not offer it as individual-run control.
- `mco abort EXP --drain` lets active runs finish DONE, stops new claims, then lets hubs leave. It is experiment-only and leaves experiment control as `run`, so a later `go` can resume queued work. Drain applies return immediately and can display no hubs while draining continues; use `stats` for actual state. Never combine `--drain` with `--hosts`: host fanout performs an immediate stop/bury instead of draining.
- `mco retire EXP/TRIAL` permanently excludes a trial, including a READY-only queued trial, from active totals without deleting it. It refuses trials with RUNNING or CLEANING runs and is not a way to stop them.

Every abort/retire preview needs its exact target, affected runs/hubs, immediate-stop versus drain behavior, and confirmation before `--do`. Do not run an apply in the same command chain as its preview.

## Reset versus delete

`clean` accepts an experiment or trial, not one run. Selection by ordinary state is:

| State/scope | Default | `--crashed-only` | `--artifacts` effect |
| --- | --- | --- | --- |
| DONE/FAILED/ABORTED ended by the plan revision | Reset to READY | Only FAILED/ABORTED | Deletes selected run contents except `cfg.yaml`, then resets |
| Ordinary READY | Not selected | Not selected | Selected without `--crashed-only`; contents except `cfg.yaml` are deleted |
| RUNNING | Default clean refuses the selected scope | Skipped as a deletion target, but incomplete-abort checks can still refuse | Without `--crashed-only`, refuses the selected scope; with it, RUNNING is skipped |
| CLEANING | Selected for recovery | Selected for recovery | Continues deletion/reset; already deleted data stays deleted |
| Retired trial | Skipped by default clean | Skipped | Files can be selected/deleted, but trial remains retired |

Both clean forms can clear their target's abort control even with zero selected runs, but a remaining experiment hub record (including stale/dead) blocks experiment abort clearing with `still_stopping` until recovery buries it. Experiment clean skips ordinary run selection for separately aborted child trials and does not clear their abort control; handle only intended child trials after warning about them. Cleaning is not a way to undo retirement.

Artifact deletion is irreversible and **not transactional across runs**. Check selected run paths/counts, byte total, `clears_abort`, and active hubs in the preview. State clearly that every selected run keeps `cfg.yaml` but loses its other contents. mco does not provide a command that deletes the experiment definition, all state, source snapshots, or environments; never substitute manual `rm -rf`.

If deletion fails mid-way, `failed` does not mean nothing happened. Earlier files can be gone and selected runs left CLEANING. Inspect the error and stats. After the underlying OS problem is resolved with appropriate authorization, make a fresh preview of the same intended scope, verify that it selects only CLEANING/intended runs, ask again, and apply once. Never clear CLEANING by editing state or deleting run directories.

## Partial stops and crashed hubs

For a host crash report, first establish only what mco knows:

```sh
mco stats EXP --stale --json
mco stats EXP/TRIAL/RUN --json
```

Use the exact affected trial/run targets rather than inspecting everything. Stale/missing heartbeat state is unknown, not host death. Report hubs, last heartbeat, affected runs, and whether their status is confirmed or uncertain.

Only after the user supplies operational evidence and approves recovery, preview scoped host action:

```sh
mco abort EXP --hosts RECORDED_HOST
```

Show all affected hosts/hubs/runs and ask before applying. `--hosts` always uses SSH fanout without a local-host shortcut and accepts only an experiment target. `--assume-dead` bypasses normal termination/liveness handling and can bury recorded work while processes still survive; use it only together with `--hosts`, explicit host-death evidence, and fresh confirmation. Without `--hosts` it does not bypass local abort waiting, and with `--hosts` it still refuses a fresh heartbeat. Never add it in response to a refusal, and never use `--force` to work around a dead-hub block.

A plain local abort on an unresponsive hub can time out after about 30 seconds with `partial`, exit 3. Its control change may be durable while the hub record and RUNNING run remain. After `partial`, `requested`, `stopping`, or `unknown`:

1. Read the full report and inspect the affected targets with `stats` once.
2. Distinguish confirmed stopped/completed targets from uncertain ones.
3. Do not immediately repeat abort, clean, start another hub, kill processes, or declare death.
4. Present what is known and let the user choose informed host-scoped recovery.

Clean can refuse `still_stopping` or `run_running`; those are safety checks, not errors to filter around. If recovery cannot establish what is running, leave state untouched and report the uncertainty.
