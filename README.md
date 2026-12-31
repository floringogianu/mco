# Mission Control

Mission Control (`mco`) runs training grids on Linux and macOS. Experiments live on a shared filesystem, and one hub per host executes the runs without a central scheduler.

## Agent skill

`skills/mco/` teaches a coding agent to operate `mco` safely in a training project. It uses the portable Agent Skills format. The `mco` command must be on the agent's `PATH`, and `mco` must also be installed in the training environment for `from mco import load`.

Install the whole `mco` skill directory, including `references/`, in one of these locations:

| Harness | For one user | For one project |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/` | `.claude/skills/` |
| opencode | `~/.agents/skills/` | `.agents/skills/` |
| Pi | `~/.agents/skills/` | `.agents/skills/` |
| Oh My Pi | `~/.agents/skills/` | `.agents/skills/` |

opencode also discovers skills in the Claude Code locations, so one copy under `.claude/skills/` or `~/.claude/skills/` is enough for both.

From an `mco` repository checkout, copy the skill for the current user (substitute the Claude Code path from the table when needed):

```sh
SKILLS_HOME="$HOME/.agents/skills"
mkdir -p "$SKILLS_HOME"
cp -R skills/mco "$SKILLS_HOME/"
```

For one training project, run from the mco checkout and set `SKILLS_HOME="/path/to/training-project/.agents/skills"` (or its `.claude/skills` path) before running the same `mkdir` and `cp`. To link rather than copy, which also makes later skill changes visible without recopying:

```sh
ln -s "$PWD/skills/mco" "$SKILLS_HOME/mco"
```

`$PWD/skills/mco` is the source in the mco checkout; `SKILLS_HOME` is the chosen user or training-project destination.

Update a copied installation after updating the repository checkout:

```sh
rm -rf "$SKILLS_HOME/mco"
cp -R skills/mco "$SKILLS_HOME/"
```

For a linked installation, update the repository checkout; no recopy is needed. Remove either installation with:

```sh
rm -rf "$SKILLS_HOME/mco"
```

These paths follow the current [Claude Code](https://code.claude.com/docs/en/skills), [opencode](https://opencode.ai/docs/skills), [Pi](https://pi.dev/docs/latest/skills), and [Oh My Pi](https://omp.sh/docs/skills) skill documentation.
