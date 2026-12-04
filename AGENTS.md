# AGENTS.md — OCV (One-Click VidGen) for AI agents

OCV is a local Windows workbench that turns a script into a narrated explainer video:
script → TTS voice-over and subtitles → storyboard (static images / motion shots) → image & video generation → export.
AI agents operate it through a local **MCP server** (stdio). Humans review and approve paid steps.

## Set up (do this, do not skip)

1. Get OCV running: the Windows portable package (Releases page) already contains Python, Node and FFmpeg.
   From source, follow README.md.
2. Manual use only needs the Launcher. For AI access, run once from the OCV root folder:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File tools\setup_ocv_mcp.ps1
   ```

   The last step **registers OCV automatically** with the AI tools found on this computer
   (Claude Code, Codex, Cursor, Claude Desktop): it adds one MCP server named `ocv`, keeps an existing `ocv`
   entry unchanged and backs up every file it edits. Pass `-NoRegister` to skip.
3. Re-register any time (e.g. after installing another AI tool):

   ```bat
   runtime\ocv_mcp\Scripts\python.exe plugins\codex_bridge\mcp_server.py --register
   ```

   `--dry-run` shows what would change without editing anything.
4. **Tell the user to open a new conversation** (or restart the AI tool): clients load MCP servers only when a
   session starts. Then call `ocv_connection` to verify.

Clients that only accept an MCP URL (e.g. Cindy) cannot be registered automatically: the user copies the URL and
token from OCV's「AI 助手」page. See plugins/codex_bridge/README_HTTP.md.

## Use

- Start with `ocv_guide(topic="start")`, then `ocv_connection`.
- OCV not running? Call `ocv_start_app` (starts it hidden, never restarts a running OCV, no cost).
  Without MCP access: `runtime\ocv_mcp\Scripts\python.exe plugins\codex_bridge\mcp_server.py --start-app`.
- Reads via `ocv_read`; changes via `ocv_prepare` → review → `ocv_commit` → `ocv_receipt`.
- Generation can cost money: ask the user first. The user's AI budget (OCV「AI 助手」page) is enforced by OCV.
- Permissions (generation, upload folders) come from OCV's「AI 助手」page (`--use-app-settings`).

Full agent guide: plugins/codex_bridge/AI_GUIDE.md · MCP details: plugins/codex_bridge/README_MCP.md

## Contributing code

If you are modifying OCV itself rather than using it, read README.md and keep changes scoped; run the tests in
`tests/` that cover the files you touch. Never commit API keys, `.env`, user projects or generated media.
