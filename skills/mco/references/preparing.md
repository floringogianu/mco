# Preparing a training project

Read this before writing or changing configs, `train.py`, output handling, or environments.

## Configuration layout

A config directory contains:

```text
CONFIG/
├── default.yaml       # required complete defaults
├── grid.yaml          # optional first grid
└── grid_more.yaml     # optional additional grids: grid_*.yaml
```

Example `default.yaml`:

```yaml
seed: 0
lr: 0.01
steps: 10
model:
  depth: 2
```

Example `grid.yaml` (four variants):

```yaml
lr: [0.01, 0.1]
model.depth: [2, 4]
```

Grid keys are dotted paths into `default.yaml`; each must already exist there, and each value must be a list. Every grid file expands to the Cartesian product of its lists. Variants from `grid.yaml` and all sorted `grid_*.yaml` files are concatenated; separate files do not form one larger cross-product. Duplicate effective configs across files are refused. With no grid file there is one trial.

Check these traps in the dry-run trial table:

- An empty value list (`lr: []`) creates zero trials with exit 0. Zero trials is not a successful sweep.
- Unquoted scientific notation such as `1e5` is parsed as the number `100000.0`; quote it if it must be a string.
- Top-level `run_id`, `out_dir`, `src_dir`, `env_dir`, and `hps` are refused; a key named `keys` is refused at any depth. mco supplies run metadata, including `entrypoint`, whose staged value is overwritten; do not use that name for an independent hyperparameter either.
- A changed source, environment, entrypoint, or full config changes trial identity. Changing only a varied value is not interchangeable with replacing source after a bug fix.

## What the training process receives

The hub runs approximately:

```text
ENV/bin/python STAGED_SOURCE/train.py RUN_DIRECTORY/cfg.yaml
```

There is exactly one script argument: the absolute path of the merged run config. The working directory is the run directory. `train.py` is the default entrypoint; `--entrypoint` selects another file inside the project.

A minimal working entrypoint that records exactly what it received is:

```python
import json
import random
import sys
from pathlib import Path

from mco import load

cfg = load(sys.argv[1])
rng = random.Random(cfg.seed + cfg.run_id)
result = {"run_id": cfg.run_id, "lr": cfg.lr, "sample": rng.random()}
Path("result.json").write_text(json.dumps(result) + "\n")
print(json.dumps(result))
```

The environment running this file needs `mco` and the project's own dependencies installed. `mco.load` supports dotted access (`cfg.model.depth`) and mapping operations on the config.

Config keys from `default.yaml` and grid overrides are at the top level. `cfg.hps` contains **only grid-varied keys**, for logging or identifying the variant. For example, read `cfg.steps`, not `cfg.hps.steps`; a non-varied key in `hps` raises an error in every run.

mco injects:

- `run_id`: zero-based run ordinal;
- `out_dir`: this run's directory;
- `src_dir`: immutable staged source snapshot;
- `env_dir`: selected Python environment;
- `hps`: varied values;
- `entrypoint`: staged entrypoint path relative to the source root.

mco does not choose the project's random seed. Derive independent run seeds from `run_id` and a configured base seed, as above; otherwise added replicas can repeat identical random sequences.

Write results inside the current run directory or under `Path(cfg.out_dir)`. Never write into `src_dir`, another run, or shared trial state. Normal stdout and stderr are captured as `out` and `err` in the run directory. On failure, print the actionable exception to stderr and exit nonzero: mco records only the last nonblank stderr line in run status, capped at 200 characters; use `err` for the full traceback.

## Source and environment

`stage` snapshots the current source; training does not automatically track later edits. In a Git repository, the snapshot contains tracked and non-ignored untracked files from the repository root. Outside Git it walks the project. Standard mco/results/environment directories are excluded. Check the dry-run source ID/file count after changing code.

The selected config/source is independent of `--path`: source comes from the current project, while results and managed environments go under `--path` (the current directory by default).

For an existing environment, pass its path with `--env`; it must contain `bin/python` and is linked under the results root's `.venvs/`. Without `--env`, mco uses the training project's `pyproject.toml` and uv to construct an environment. A missing lock file causes a warning because dependency resolution can change later. An environment outside a shared results root can be unusable on another host.

After a code fix, do not assume `extend` or `clean` picks up the edit. New replacement trials need `extend ... --source .`; retries with `clean` reuse the old stored source. More replicas with `extend --runs` read the trial's stored `00/cfg.yaml`, which is another reason never to edit staged run configs by hand.

A config edit also changes the project snapshot when the config directory is inside it. Consequently, `extend EXP CONFIG --source .` can identify every variant as a new trial, not just the added hyperparameters; observed adding one learning rate to an existing two produced three new trials rather than one. When code is unchanged, omit `--source`/`--env` and accept the intentional config-only reuse warning to add the new variants against the existing source. When source must change, inspect the preview for these extra identities before applying. Replacement with `--replace-retired` is different: it selects variants matching retired trials, not every active variant.

No GPU is visible to a training process by default: `CUDA_VISIBLE_DEVICES` is empty unless a hub assigns a user-approved GPU. CPU-only local training needs no GPU flags.
