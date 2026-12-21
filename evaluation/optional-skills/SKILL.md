---
name: optional-skills
description: Find on-demand skills for PDF, slides, images, web UI or testing, internal communications, IUAP code generation, or conversation-log diagnosis.
---

# Optional skills

These skills are installed outside YonBuddy's default skill scan. Select the matching capability and read only its `SKILL.md`; follow its linked resources only as needed. Resolve the links below relative to this file, not the shell's working directory.

The selected `SKILL.md` directory is that skill's installation directory. Resolve references to its own scripts, assets and installation placeholders there, including old `$CODEX_HOME/skills/<selected-name>` or `${CLAUDE_SKILL_DIR}` examples. Other skills and external project paths retain their own locations.

| Request | Skill |
|---|---|
| Collaboratively draft a document | [doc-coauthoring](../../optional-skills/doc-coauthoring/SKILL.md) |
| Design a web interface | [frontend-design](../../optional-skills/frontend-design/SKILL.md) |
| Generate or edit raster images | [imagegen](../../optional-skills/imagegen/SKILL.md) |
| Prepare internal communications | [internal-comms](../../optional-skills/internal-comms/SKILL.md) |
| Generate IUAP formula code | [iuap-c-formula-codegen](../../optional-skills/iuap-c-formula-codegen/SKILL.md) |
| Generate an IUAP OpenAPI client | [iuap-c-openapi-clientgen](../../optional-skills/iuap-c-openapi-clientgen/SKILL.md) |
| Read, edit or create a PDF | [pdf](../../optional-skills/pdf/SKILL.md) |
| Use Playwright CLI for a browser task | [playwright](../../optional-skills/playwright/SKILL.md) |
| Read, edit or create PowerPoint slides | [pptx](../../optional-skills/pptx/SKILL.md) |
| Capture a desktop screenshot | [screenshot](../../optional-skills/screenshot/SKILL.md) |
| Build a web artifact | [web-artifacts-builder](../../optional-skills/web-artifacts-builder/SKILL.md) |
| Test a local web application | [webapp-testing](../../optional-skills/webapp-testing/SKILL.md) |
| Find or repair conversation logs or diagnose a native history index | [session-log-recovery](../../optional-skills/session-log-recovery/SKILL.md) |

For ordinary browser operation, follow the active browser skill. For continuing registered work after compaction or restart, use YonTask / `yonclaw-tasks` state and checkpoints. Load the log diagnostic only when the transcript file or native history index itself needs investigation.

The maintained print-template entry is `advanced-print-template`. Historical compatibility entries are not separate workflows.
