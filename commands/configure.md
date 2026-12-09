---
description: tracetap - choose the traces folder and which coding agents to capture
allowed-tools: Bash(*/bin/tracetap configure*)
---
!`"${CLAUDE_PLUGIN_ROOT}/bin/tracetap" configure --json 2>&1`

Ask me two things, ideally in one form: (1) which folder to save traces in - offer `output_dir` as the default (say whether I chose it before, see `output_dir_chosen`) and let me type another path; (2) which coding agents to capture - list `agents` as a checklist with `selected` ones checked, noting any that aren't `installed_on_machine` (use a multi-select question if you have one, otherwise a numbered list I can answer with numbers).
Then apply with `"${CLAUDE_PLUGIN_ROOT}/bin/tracetap" configure --out <folder> --only <comma-separated agents>` and show me the result.
