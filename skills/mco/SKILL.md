---
name: mco
description: Operate Mission Control (mco) training sweeps on local or remote hosts, including GPU scheduling. For mco-backed training projects, use when asked to stage or launch a sweep, add seeds or hyperparameter variants, inspect experiments/trials/runs, diagnose crashed or stale jobs, rerun failed work, stop or drain hubs, retire or replace trials, or clean outputs. Includes requests such as "launch this sweep", "add five more seeds", "why did my runs crash", and "delete these mco results". Not for general ML explanations or projects that do not use mco.
compatibility: Requires mco on PATH; tested with mco 0.1.0. Remote actions additionally require SSH access and a shared project path. JSON examples can be processed by standard shell tools; jq is optional.
metadata:
  mco_version: "0.1.0"
---

# Use mco

## Check the installed contract

Run `mco --version`. This skill was tested with **0.1.0**. If the version differs, trust the installed program and `mco --help` / `mco SUBCOMMAND --help` over this file, and tell the user about differences that affect the request. Check help before using rare options; this file is not a flag reference.

## Model and targets

The results root contains `results/` and managed `.venvs/`; `--path ROOT` selects it instead of the current directory. The training project supplies source and config and may be different from the results root. An **experiment** contains one **trial** per hyperparameter variant and one or more **runs** (replicas) per trial. Runs share configuration but have different `run_id` values. A **hub** is a host's worker process, started by `mco go`; it claims READY runs, which finish DONE, FAILED, or ABORTED. Hubs exit when idle, so no hub plus completed runs is normal.

Targets are `EXPERIMENT`, `EXPERIMENT/TRIAL`, or `EXPERIMENT/TRIAL/RUN`. Use the full trial from `stats --json` (`trials[].trial`), or the numeric ordinal shown by text stats (`EXP/2` can select `0002_lr=0.1`). Run numbers accept plain integers; canonical output uses two digits. `retire` needs a trial; `clean` accepts an experiment or trial (never one run); `extend --runs` accepts an experiment or trial, while adding trials needs an experiment; `abort` accepts all three but a run target affects its whole trial; `go` needs an experiment; `stats` accepts all three.

## Safety: classify before every command

Every normal mutating command is a dry run without `--do`. The hidden `hub` worker has no dry-run mode; use `go`, not `hub` directly.

| Group                                            | Commands                                                                                                  | Agent behavior                                                                                                                                |
| ------------------------------------------------ | --------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| Read-only                                        | `mco --help`, `mco --version`, `stats`, and `stage`/`extend`/`go`/`abort`/`retire`/`clean` without `--do` | May run freely. Reads or previews can still have setup side effects, such as environment resolution, so do not claim that no file can change. |
| Adds or starts computation                       | `stage --do`, `extend --do`, `go --do`; internal `hub`                                                    | Show the dry-run plan, then apply only if the user requested this action. Never invoke `hub` directly in a normal workflow.                   |
| Stops work, deletes, resets, or cannot be undone | `abort --do`, `retire --do`, and every `clean --do`                                                       | Show exactly what is affected and ask for confirmation after the preview, every time.                                                         |

Apply these rules even when they slow down a fix:

- Asking to investigate a problem is not asking to stop, reset, replace, or delete it. Read status and logs, then report choices.
- Never get past a refusal by adding `--force`, declaring a host dead with `--assume-dead`, changing an experiment name to evade a conflict, or editing process/state files. Explain the refusal and let the user decide about an override. A stale heartbeat is not proof of death.
- Never edit, move, or delete mco state or staged/run files by hand, including `results/`, `.mco/`, snapshots, and per-run `cfg.yaml`; use commands to change them. Reading logs and configs is fine.
- Read each outcome before the next command. After partial success or a failed mutation, inspect the affected targets with `stats`; do not repeat the whole operation blindly. Deletion failures can leave earlier files deleted.
- After starting long training, check `stats` once to confirm that runs started, report how to follow them with `mco stats EXP`, and stop. Do not poll or wait for completion.
- Host names, GPU IDs, `--max-procs`, and `--procs-per-gpu` come from the user or project. Never guess them. The workflow below assumes permission for one local CPU process; otherwise ask or read `references/cluster.md` before choosing resources.

## Main workflow

Run from the training project's directory. Config and source are resolved from the current directory; `--path` changes the results/environment root, not the source root.

When creating or changing the project, first read `references/preparing.md`. The `hps` layout and source snapshots can otherwise produce plausible training with wrong inputs.

### 1. Preview and stage

Replace `CONFIG`, `ENV`, and `EXP` with the project's actual config directory, approved Python environment, and experiment name.

```sh
mco stage CONFIG --env ENV --name EXP --runs 3
```

Check the trial rows, run ranges, source/environment, and warnings. Zero trials is valid to mco but usually means an empty grid list. If correct, apply the same arguments:

```sh
mco stage CONFIG --env ENV --name EXP --runs 3 --do
mco stats EXP
```

Observed 0.1.0 output (shortened; names and counts vary):

```text
Would stage example: 2 trials x 3 runs = 6 runs

[source/environment/metadata omitted]

Trial  Runs    lr
0000   00..02  0.01
0001   00..02  0.1

Dry run: nothing was changed. To apply:

[apply command omitted]
```

A repeated identical stage is `unchanged`. A conflicting experiment name is refused; do not bypass that refusal. Staging/adding runs has no unstage/un-extend command.

### 2. Preview and start computation

For the explicitly approved one-process local CPU case:

```sh
mco go EXP --max-procs 1
mco go EXP --max-procs 1 --do
mco stats EXP
```

Every requested host must say `ready` before applying. If any host is `blocked` or `failed`, or the outcome is `partial`, do not apply and do not narrow the host list yourself: report the conflicts and ask for revised placement or explicitly authorized reduced scope. `go --do` returns after starting hubs, not after training finishes. Check that READY/RUNNING/DONE counts are plausible once; for a long job, report and stop here. Do not add `--force` because another experiment owns a hub.

For other hosts or GPUs, read `references/cluster.md` before constructing these commands.

### 3. Read results and failures

```sh
mco stats EXP
mco stats EXP --failed
mco stats EXP/TRIAL/RUN
```

DONE records successful process exits. FAILED is training data, not a failed `stats` command: `stats` exits 0 even with failed, stale, or CLEANING runs. Use the failed-run table for exit status and the recorded last stderr line, then read the named run's `out`/`err` if needed. READY or RUNNING means the experiment is not finished; do not monitor it in a loop.

Use `mco stats EXP --failed --json` for automation. If text detail for `EXP/TRIAL/RUN` fails after abnormal death, repeat that single-run target with `--json`; `--failed` omits ABORTED hub-death records. Read `references/diagnosis.md` for JSON fields, large-result handling, retired-trial totals, and stale-run details.

## Choose the operation

Select by inputs first. If source, environment, or effective configuration changed, use retirement plus replacement below; a retry cannot incorporate that fix. Use crashed-only retry only when those inputs should remain unchanged.

Run every mutation preview by itself. Group B may be applied afterward only when the user requested that action. Group C needs three separate turns: preview and show exact scope; ask whether to apply that exact command; apply with `--do` only after the user's answer. The original request to retry, clean, stop, or delete is not a post-preview confirmation. Never chain a preview and apply. Read `references/recovery.md` before selecting or running a reset, replacement, stop, or deletion. A reset does not itself start training: preview `go` separately only when starting is also requested.

| Want                                          | Operation                                                                                       | Critical distinction                                                                                                                                                                                                                                                                  |
| --------------------------------------------- | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| More seeds for every active trial             | `mco extend EXP --runs TOTAL`                                                                   | TOTAL is the desired number per trial, not an increment. Compute it from current run counts. Target one trial with `EXP/TRIAL`. New runs reuse stored source and config.                                                                                                              |
| More hyperparameter variants, code unchanged  | `mco extend EXP CONFIG_DIR`                                                                     | Reuses the existing source/environment; accept the source-changed warning only when config-only reuse is intended. `--source . --env ENV` includes current code but can give every variant a new identity when config files changed, so check for duplicated variants in the preview. |
| Retry transient FAILED/ABORTED runs unchanged | `mco clean EXP --crashed-only`                                                                  | Resets crashed runs, resumes CLEANING cleanup, preserves files, and can clear abort even with zero selected runs. It does not apply a code fix. Narrow to a trial if appropriate.                                                                                                     |
| Replace one trial after a source/config fix   | `mco retire EXP/TRIAL`, then `mco extend EXP CONFIG_DIR --source . --env ENV --replace-retired` | Retirement needs confirmation and has no undo. Extension adds a replacement lineage; cleaning would rerun the old inputs.                                                                                                                                                             |
| Stop active work now                          | `mco abort EXP`                                                                                 | Stops processes and sets abort control; queued work stays READY. A run-form target still aborts its whole trial.                                                                                                                                                                      |
| Finish current runs, claim no more            | `mco abort EXP --drain`                                                                         | Local experiment-only form; never combine with `--hosts`. Returns before draining finishes and permits a later `go` for queued work. Check `stats`, not only the returned hub list.                                                                                                   |
| Reset completed/failed/aborted runs           | `mco clean EXP` or `mco clean EXP/TRIAL`                                                        | Resets eligible ended runs to READY, preserves files, and can clear abort control. It never accepts one run as target.                                                                                                                                                                |
| Delete run outputs before restarting          | `mco clean EXP --artifacts`                                                                     | Deletes each selected run's contents except `cfg.yaml`; includes ordinary READY runs without `--crashed-only`. Irreversible and not transactional. It does not delete the experiment, source snapshot, state, or environment.                                                         |

## Diagnose without guessing

Use the fewest targeted calls:

```sh
mco stats --json                 # project counts, hubs, warnings
mco stats EXP --failed --json   # failed run exits, error text, paths
mco stats EXP --stale --json    # stale hubs and their uncertain RUNNING runs
mco stats EXP/TRIAL/RUN --json  # one run
```

Do not combine `--failed` and `--stale`: their filters are ANDed and normally hide the records needed for either diagnosis. `--failed`/`--stale` require an experiment or trial target. A FAILED filter also excludes ABORTED runs.

A stale hub has no recent heartbeat. **Stale means unknown, not dead**: the process may still run. Show the recorded hub/run state and ask before any host-death declaration or scoped abort. Read `references/cluster.md` for local versus remote evidence and hub recovery, `references/diagnosis.md` for the exact stale definition, and `references/recovery.md` before mutating anything.

## Read command outcomes programmatically

JSON has `{schema, command, outcome, result, warnings, errors, next}`. Use `outcome`, not exit status alone:

| Outcome / condition                     | Exit | What to do                                                                                                                                                                 |
| --------------------------------------- | ---: | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ok`, `planned`, `applied`, `unchanged` |    0 | `ok` is only a successful read; `planned` changed no mco state; `applied` can mean only a request or hub start; `unchanged` did nothing. Check warnings and current state. |
| `failed`                                |    1 | Read `errors[]`; a mutation may still have partial filesystem effects. Do not retry blindly.                                                                               |
| invalid arguments                       |    2 | Correct usage against installed help.                                                                                                                                      |
| `partial`                               |    3 | Some requested change applied but completion is unconfirmed. Inspect only affected targets, report both parts, and do not rerun everything.                                |

Dry-run `next[]` contains apply commands and preserves the previewed invocation, including `--json` if used; suggestions are not authorization. Stats `next[]` contains read-only follow-ups but omits `--path` (and can repeat the current filter), so preserve your results-root argument yourself. Text warnings/errors go to stdout; unexpected JSON-mode errors can also print a traceback to stderr.

For `stats`, base decisions on `experiments[].counts` and `control`, `trials[].control`/`replaces`, `runs[].status`/`exit`/`path`/`stale`, and `hubs[].host`/`control`/`last_seen`/`stale`. `exit.error` is only the last stderr line. Neither text nor JSON paginates run lists; start with summaries and narrow to a trial/run before reading detailed records.
