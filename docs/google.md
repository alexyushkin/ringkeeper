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

- A Google app (an OAuth client in the owner's own Google Cloud project) reaches Google's
  servers either because its own client was **made for AI tools** ("Use this client for an
  AI-powered agent" ticked when it was made: Google can't add it later), as in Ringkeeper
  Connect, or through an **AI-agent client** added to it: a second client in the same project,
  marked that way. A "Desktop app" client works ("For single-user personal setups, you can
  create a web, desktop, Android, or iOS client", Google's MCP configuration guide); a "Web
  application" client works too, with the desktop app's fixed address as its redirect URI
  (`http://127.0.0.1:<hooks port>/oauth/callback`).
- A Google account signed in through it is **on Google's servers** (`route: mcp`). Agents
  see two tools, `google_tools` and `call_google_tool`: Google's own tools, by Google's own
  names and descriptions, each labelled "{account}'s Gmail: Google's own tool, passed through
  unchanged by Ringkeeper". Nothing is renamed (the terms bar hiding what a tool is). Ringkeeper
  still decides what waits for approval: reading runs, a draft follows the account's setting,
  every other change asks. Google's own approval forms (before it sends, replies, forwards,
  shares or deletes, on its `/mcp/v1` servers) are put to the owner too, like any server's
  question. Gmail, Drive, Calendar, Docs, Sheets, Slides, Chat and Tasks.
- **Switch to Google's servers**, on the account's page, signs the same account in through
  the AI-agent client: it keeps its name, client and Google app. Agents may use the app's own
  (REST) tools only on a computer set up before this version, and only until the end of
  **January 31, 2027, Pacific**: decided once, when this version first runs, as in Ringkeeper
  Connect. A new install starts on Google's servers. Otherwise they're refused with a plain
  message and the switch.
- Google's free tier allows **5,000 requests a day per Cloud project per product**, and
  Gmail's `search_threads` and `list_drafts` count as 10. Ringkeeper counts them per Google
  app, per product, per Google quota day (midnight Pacific) and warns from 80%, but never
  stops a call by its own count: the app may be on Google's paid tier. When Google refuses a
  call for its limits (HTTP 429, or a result that says so), the agent gets plain data saying
  which limit and when it resets, so it waits instead of retrying. More quota is Google's
  paid tier, on the same Google Cloud project.
- Every gateway tool result names its client, connection and product in its MCP `_meta`
  (`"ringkeeper/source"`), with `"workspace": true` for Workspace data, errors and throttling
  included, so Ringkeeper Board can keep Workspace content no more than 30 days.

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
(the arguments a model wrote), recipes, and routines' Gmail and Calendar triggers. A trigger
has no model itself, but what it finds goes into an agent's prompt, so it reads through Google's
servers too. Gmail's searches recent mail every 10 minutes (each search counts as 10 of the
5,000) and keeps what it has seen, since Google's Gmail server has no "what's new since". The
Calendar's reads the next two hours with one `list_events` an hour (1 request each), since
Google's Calendar server has no sync token or push either.

## How long Workspace content is kept

Google's terms allow user data only for the task the user asked for, and none once they
disconnect. What's built from it (memory, summaries) may be kept 30 days at most. Ringkeeper
keeps both 30 days at most, and nothing once the connection is removed
(`services.workspace_retention`, daily and on removal):
- the transcripts and saved agent state of sessions given Workspace content;
- those tasks' summaries, and the prompts of tasks a Gmail or Calendar event started;
- Workspace calls' arguments and results in held approvals and the audit log. The log keeps
  who did what and when; its append-only guard takes this one change and no other;
- the Gmail and Calendar event log, and what routine runs kept of each event;
- memory notes those tasks wrote, in Notion via its trash;
- the morning brief's lines those tasks added.

Automatic backups keep 4 weekly copies at most while such a connection exists. Files a task
saved into a project folder are the owner's own copies, and stay.

## Not settled yet

- Mail over IMAP (Mail connections on Gmail or Workspace) is also a way into Gmail; agents
  on it will need the same move.
- Google's Gmail server has no attachment tool and no way to delete a draft (so a draft
  made there can't be undone here), and Docs has no create.
- Chat: reading works; sending needs a Chat app set up in the project (Google's rule).
- A client's Google server connections from Ringkeeper Connect come over as a note to add
  the Google account here (through the app made for AI tools, which comes over), not as plain
  web connections; their sign-in itself doesn't come over yet.
