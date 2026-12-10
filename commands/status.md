---
description: tracetap status - is trace capture on and collecting?
allowed-tools: Bash(*/bin/tracetap doctor*)
---
!`"${CLAUDE_PLUGIN_ROOT}/bin/tracetap" doctor 2>&1`

Summarize this tracetap status for me in at most 4 short lines: is capture ON or OFF, is the agent I'm using right now hooked, when it last captured a session, and the exact command to fix anything marked ✗. Do not run any other commands.
