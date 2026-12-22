# One-Click VidGen (OCV) · AI video workbench and MCP server

[简体中文](./README.md) · [Illustrated video](https://www.bilibili.com/video/BV1ouY16zE8j?p=2) · [On-camera narration](https://www.bilibili.com/video/BV1tmHQ6UExA) · [Agent skill](./skills/ocv-video/SKILL.md) · [License](./LICENSE)

Turn a script or a recorded voice-over into a subtitled explainer. Preview the storyboard, fix a pronunciation or replace a single shot, then export again without regenerating the entire video.

Use the Windows desktop workbench yourself, or connect an AI assistant such as WorkBuddy, Codex, Claude or Cursor through the local Model Context Protocol (MCP) server.

| What you need | What to use |
| --- | --- |
| A voice-over, a transparent PNG or an image-to-video clip | Request an individual asset without creating a project. Available formats depend on the provider. |
| A photo that speaks in time with an authorized recording | Check for **lip sync** with the original audio. A soundtrack or a rhythm reference alone is not lip sync. |
| A narrated video with subtitles and editable shots | Start an illustrated or motion project. Review the prompts and frames, then render. |
| Changes to an existing OCV video | Reopen the project, keep approved assets and change just the lines or shots you need. |

## Get started on Windows

1. **Find the app.** Check the [author's walkthrough](https://www.bilibili.com/video/BV1ouY16zE8j) for the original setup and [official contact page](https://oneclickvidgen.com/contact/) for current package information (both in Chinese). GitHub's source ZIP does not include the portable runtime or model weights. Developers can use the [source setup](./README.md#安装).
2. **Open the workbench** with `OCV_Launcher.exe`. Manual editing needs neither a skill nor MCP. Without a dedicated GPU, use existing audio or check the cloud services available to your account. Local H3 uses Tela and requires compatible hardware, weights and license acceptance.
3. **To connect an assistant**, open **AI 助手 → 本机直连** on the PC running OCV. Register the client, open a fresh conversation and use the connection check there. See [MCP setup](./plugins/codex_bridge/README_MCP.md) or [URL-only clients](./plugins/codex_bridge/README_HTTP.md). Importing a skill alone does not install the app or grant access.

Try this before spending anything:

> Can you make the person in my photo speak using my recording? Check what is available on this PC, what would leave the computer and what might cost money. Don't upload or generate anything yet.

## For AI agents

Read [AGENTS.md](./AGENTS.md). Call `ocv_guide(topic="start")` and then `ocv_connection` in the current conversation. Confirm `connected=true` and inspect actual options for the requested task. A project feature need not exist as a standalone tool. If OCV is required but unavailable, report the blocker instead of silently switching tools.

Keep the user's script intact unless asked to edit it. Confirm any uploads, generation and costs before submission. Check the original task after an interruption rather than submitting it again. Deliver a result reference or task ID and distinguish OCV work from outside editing.

See [AGPL-3.0-only](./LICENSE), [additional terms](./ADDITIONAL_TERMS.md) and [third-party notices](./THIRD_PARTY_NOTICES.md).
