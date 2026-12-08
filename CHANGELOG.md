# Changelog

All notable changes to Multi-Agent Hub are listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/) (0.x while the app and its data format still change).

Add what you change under **Unreleased** as you go. When releasing, rename it to the new version
(`## [0.2.0] - YYYY-MM-DD`), start a fresh Unreleased section, and tag the release on `main`; the release
workflow uses that section as the release notes and refuses a tag without one. See `RELEASING.md`.

## [Unreleased]

### Added
- Lint and format checks for contributors: ruff for the backend and Biome for the UI, both run in CI; the
  one-time formatting commits are listed in `.git-blame-ignore-revs` so `git blame` skips them.
- A test coverage report in CI for contributors (printed in the test step and as a table on the run's summary
  page; no minimum yet) and `uv run pytest --cov` locally.
- MCP tools in Settings: each agent's MCP servers and tools (a **Refresh** asks Claude Code or Codex without sending a
  prompt; Claude's list also updates as you use it), and an allow list of tools Claude or Codex may run without an
  approval card, off by default. Codex's built-in servers are listed collapsed and can't be allowed; tools whose names can't go safely on
  a command line are shown but can't be allowed. Pictures an MCP tool returns (PNG, JPEG, GIF, WebP up to 10 MB)
  are saved to the session's files and shown in the chat like other pictures agents make.
- Approval cards in the chat: when an agent asks to do something outside the project, a card shows what it wants,
  why, and the command or path, with **Allow once**, **Allow for this session** and **Deny**; answered cards fold
  to one line saying who answered, and Codex's reviewer decisions (Auto) show as a small line. A waiting card
  marks the session "Needs approval", and when the window isn't focused the app sends a desktop notification and
  flashes its taskbar button. Claude's local git commands (add, commit, status, restore, switch, branch, mv,
  rm, run as `git -C <repository folder>`) can now be allowed for the session ("Allow `git -C … add *` for
  this session"), so staging and committing ask once per kind of command; push, fetch and other commands still
  ask each time.
- An access level picker under the text box and in a new session (Project, Ask, Auto, Full access, with a one-time
  warning before Full access), a badge in the session header showing the level the agent runs at, and a
  **Default access level** in Settings.
- Access levels for each session (backend; the picker and approval cards come in the UI next): Project (as before),
  Ask (anything outside the project waits for your approval, answered through the API), Auto (Claude's auto mode and
  Codex's own reviewer decide) and Full access. The default is `HUB_ACCESS_LEVEL`. An approval left
  unanswered for `HUB_APPROVAL_TIMEOUT` seconds (10 minutes) pauses the session until you send a message. The hub
  never changes your Claude or Codex settings files when you allow something for the session.
- Claude's drawings show in the hub: an SVG file Claude writes (a logo, icon, chart or diagram) is drawn in its
  card in the chat, enlarges on click, and opens in the side panel; an HTML file (a poster or page layout) is
  drawn in the side panel with **Source** to see its code. Scripts, links and outside images are turned off
  there, so interactive pages stay still; **Open** shows the file in File Explorer. Claude is told to draw this way
  and to suggest Codex for photo-style images.
- Images Codex generates show in the chat as image cards: a placeholder while the image is made, then the
  picture with the prompt Codex used and **Save to project**. The hub keeps its own read-only copy. A reached
  image limit or a stop shows on the card. When Codex also copies the picture into the session's files, the
  chat shows it once. A handoff shows the next agent the newest generated images.
- Every picture in a chat (your attached images, agents' image files and generated images) enlarges in the
  middle of the window when clicked, over a blurred background. Right-click a picture for **Save as…**,
  **Copy**, **Edit image** (adds it to your next message, to ask for changes) and **Display on side panel**.
- CI on every pull request and push to `staging` and `main`: backend tests on Windows, UI typecheck and
  build, and a check that every file has the same version. A push to `staging` that passes moves `main`
  forward to it.
- Release workflow: a tag like `v0.2.0` on `main` builds the Windows installer and, after approval,
  publishes it as a GitHub Release with notes from this file.
- The backend copies `hub.db` to `data\backups` before applying database migrations, keeping the last 5.
- `SECURITY.md` (private vulnerability reporting) and `CONTRIBUTING.md`.
- Claude's own commands in the `/` menu: every command Claude Code supports without a terminal, such as
  `/context`, `/usage` and `/code-review`, is sent to Claude as typed. A "Conversation compacted" row shows
  the token drop, including when Claude compacts on its own.
- Codex commands: `/compact`, `/context`, `/usage`, `/status`, `/mcp` and `/code-review` (also `/review`,
  with optional focus text) run through Codex's own app server, so a review's findings stay in Codex's
  conversation and "fix those" works next. `/diff` shows the session's changes and `/init` asks Codex for
  an `AGENTS.md`.
- Local model commands: `/compact` has the local model summarize its own conversation (the hub's summary if it
  can't), with **View summary** on the "Conversation compacted" row; `/context` shows how full its context is;
  `/usage` says it has no limits; `/code-review` asks it to review the session's git changes.
- Attachments: attach images (PNG, JPEG, GIF, WebP), PDF, Word, Excel, CSV, text and code files with the
  paperclip button, by pasting a screenshot, or by dropping files on the window. Claude sees images and PDFs
  directly, Codex sees images, and the local model sees images when it has vision; every agent can open the
  files, and the hub makes a plain-text copy of PDF, Word, Excel and CSV files for them. The transcript shows
  images inline and opens other files with a click. After a handoff the next agent gets the list of files and
  the recent images again. Files are kept in `%LOCALAPPDATA%\MultiAgentHub\attachments` and deleted with
  the session.
- Working on documents: every agent gets `hub-doc`, the hub's document toolkit. Agents fix Excel formulas in a
  recalculated copy that lists the errors left (charts kept), read sheets and Word files, review a Word file's
  formatting from a report (styles, fonts, spacing, lists, tracked changes, inconsistencies), replace Word text
  without losing its formatting, and list changed paragraphs. With Microsoft Office, Word page images and a
  tracked-changes copy of an agent's edits. Agents write only to the session's outputs folder; its files show
  in the side panel, and in the chat where they were created or edited, with **Preview**, **Open** and
  **Save as…**. Settings shows whether Microsoft Office was found.
- Preview pane: click an attached file, or **Preview** on a file from an agent, to see it beside the chat
  without leaving the hub. PDF, Word (with tracked changes as stored) and Excel (`.xlsx`) open in built-in
  viewers that work offline; images, text, CSV and code show as they are; anything else (such as `.xls`) shows
  the hub's text copy with **Open**. When an agent overwrites the file, the pane shows the new version. Links in
  a document open in your browser.
- Third-party notices: the installer now includes `THIRD-PARTY-NOTICES.md` and the license texts of every
  package it ships (Python, npm and Rust packages, the Python runtime and its libraries, and the NSIS installer), and the README
  credits BetterOffice, which powers document support and the Word and Excel previews. A release fails if a
  shipped package is missing from the notices or has a license the app can't ship.

### Changed
- Sessions now default to the **Ask** access level (`HUB_ACCESS_LEVEL`, was Project): in sessions that never set a
  level, existing ones included, agents ask before anything outside the project instead of being refused. Set a
  default in Settings or `HUB_ACCESS_LEVEL=project` to keep the old behavior.
- A turn's tokens now show as new and cached ("320 new · 32.9k cached") instead of one total, for Claude
  and Codex, in the chat and the History view. Cached tokens are the agent's setup and the earlier
  conversation read back from the prompt cache at about a tenth of the price. Hover the count for what each
  part means.
- Each Claude chat now keeps one Claude Code process open for all its messages instead of starting a new
  one per message. Stop ends the running command cleanly and the next message goes on in the same process;
  model, effort, a first attachment and skills toggled reach the open process. It closes after 15 idle
  minutes (`HUB_CLAUDE_IDLE_TIMEOUT`; a background command keeps it open up to an hour), and when the chat is
  deleted, hands off or the app closes. The cost shown for each turn stays that turn's own.
- Codex runs through `codex app-server`, Codex's documented protocol, instead of `codex exec`: one server per
  chat, closed when the chat is deleted, hands off, sits idle (`HUB_CODEX_IDLE_TIMEOUT`, 15 minutes) or the app
  closes. Usage limits, the usage meter, the model and edit diffs now come from Codex's own messages; the hub no
  longer reads Codex's session files. Stop interrupts the turn and ends any command it left running. Codex chats
  started before this may not continue.
- README rewritten for people installing the app with their own accounts. Development notes moved to `docs/`.
- `/compact` compacts the agent's own conversation (Claude's and Codex's own compaction, the local model's
  own summary), so the conversation continues instead of starting fresh from the hub's summary. `/clear`, `/model` and `/rename` answer with where to
  find that in the hub.
- Codex offers four reasoning efforts, as in Codex itself: Light, Medium, High and Extra high. A Max
  effort (from Settings' default or a switch) reaches Codex as Extra high.

### Fixed
- `/compact` sent to Claude Code or Codex after its usage limit was already reached failed with a server error.
  It is now handled like any other message at that point: saved, not sent, and the session hands off.
- Handoff tests that sometimes failed with "session still working": the tests shared one database
  connection between threads, so a status update could be lost. Tests now use a database file each, as the
  app does; the app itself wasn't affected.

## [0.1.0] - 2026-11-12

First version: Claude Code, Codex and a local Ollama model as parallel sessions, with handoff on usage
limits, per-session git worktrees, history and summaries, a skills library and `/` commands, and the
Windows desktop app. Not released as an installer.
