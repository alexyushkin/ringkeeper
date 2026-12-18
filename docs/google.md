# Google: Google's own servers for AI agents, and what stays on the app's own tools

Google's terms for AI tools that reach Workspace data (workspace.google.com/terms/ai-tools)
say that a tool that is, or is driven by, an AI agent must reach Gmail, Drive, Docs, Sheets,
Slides, Calendar, Chat and Tasks through Google's own MCP servers (or Google's Workspace CLI),
not the REST APIs. Google enforces it from **February 1, 2027**; from then on, an external
agent still on REST gets only Google's free quota. Google also wants agent and non-agent
features on **separate OAuth clients**, and an agent's client marked "Use this client for an
AI-powered agent" (developers.google.com/workspace/guides/workspace-mcp-agent-setup,
support.google.com/cloud/answer/15549257).

## How Ringkeeper does it

- Each Google app (an OAuth client in the owner's own Google Cloud project) can hold its
  **AI-agent client**: a second client in the same project, a "Web application" marked for
  AI agents, with the desktop app's fixed address as its redirect URI
  (`http://127.0.0.1:<hooks port>/oauth/callback`). Google's MCP setup guide says a "Desktop
  app" client doesn't work for its servers.
- A Google account signed in through it is **on Google's servers** (`route: mcp`). Agents
  see two tools, `google_tools` and `call_google_tool`: Google's own tools, by Google's own
  names and descriptions, each answer saying which of Google's servers gave it. Nothing is
  renamed (the terms bar hiding what a tool is). Ringkeeper still decides what waits for
  approval: reading runs, a draft follows the account's setting, every other change asks.
- **Switch to Google's servers**, on the account's page, signs the same account in through
  the AI-agent client: it keeps its name, client and Google app. Agents may use the app's own
  (REST) tools on accounts from before until the end of **January 31, 2027, Pacific**; after
  that, and on accounts added once an AI-agent client exists, they're refused with a plain
  message and the switch.
- Google's free tier allows **5,000 requests a day per Cloud project per product**, and
  Gmail's `search_threads` and `list_drafts` count as 10. Ringkeeper counts them per Google
  app, per product, per Google quota day (midnight Pacific), warns from 80%, and past the
  limit sends nothing: the agent gets plain data with the time it resets. A big client is
  best on a Google app of its own.

## What stays on the app's own (REST) tools, and why

These have **no AI model** in them, so Google's agent rule doesn't reach them; Google wants
them on the app's own client, which is where they are:

- **Signing in, refreshing and revoking** a Google account (Google's OAuth endpoints).
- **The Test button**: who the account is (`/userinfo`).
- **Backup to Google Drive**: the app uploads its own encrypted backup to the owner's own
  account, on a schedule, with the `drive.file` scope. No model reads or writes it. An account
  moved to Google's servers keeps its app's own sign-in for this, and a backup never uses the
  AI-agent one.

Everything a model drives goes through Google's servers: agents' tool calls, approved changes
(the arguments a model wrote), recipes, and routines' Gmail triggers. A Gmail trigger has no
model itself, but what it finds goes into an agent's prompt, so it reads through Google's
servers too: it searches recent mail every 10 minutes (each search counts as 10 of the
5,000) and keeps what it has seen, since Google's Gmail server has no "what's new since".

## Not settled yet

- Mail over IMAP (Mail connections on Gmail or Workspace) is also a way into Gmail; agents
  on it will need the same move.
- Google's Gmail server has no attachment tool and no way to delete a draft (so a draft
  made there can't be undone here), and Docs has no create.
- Chat isn't offered yet: its writes need a Chat app set up in the project.
