---
description: tracetap - choose the traces folder and which coding agents to capture
allowed-tools: Bash(*/bin/tracetap configure*)
---
!`"${CLAUDE_PLUGIN_ROOT}/bin/tracetap" configure --json 2>&1`

Ask me two things, ideally in one form: (1) which folder to save traces in - offer `output_dir` as the default (say whether I chose it before, see `output_dir_chosen`) and let me type another path; (2) which coding agents to capture - list `agents` as a checklist with `selected` ones checked, noting any that aren't `installed_on_machine` (use a multi-select question if you have one, otherwise a numbered list I can answer with numbers).
Then apply with `"${CLAUDE_PLUGIN_ROOT}/bin/tracetap" configure --out <folder> --only <comma-separated agents>` and show me the result.
Last, one optional question: also sync traces somewhere for storage? Options: (1) no, keep them only on this computer (the default), (2) my own S3 bucket, (3) my DataMLS vault. Show what's on now from `s3.enabled` and `datamls.enabled`/`datamls.connected`. For (2), ask for the s3:// URL (and region/profile only if I want to set them), then run `"${CLAUDE_PLUGIN_ROOT}/bin/tracetap" configure --s3 <url>` (it checks it can write there before turning on; if boto3 is missing, tell me to run `pipx inject tracetap boto3`). For (3), unless already connected, run `"${CLAUDE_PLUGIN_ROOT}/bin/tracetap" connect --json --no-wait`, show me the link and code, and after I approve run `"${CLAUDE_PLUGIN_ROOT}/bin/tracetap" connect --wait --json`.
