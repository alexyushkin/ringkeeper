# Ringkeeper recipes

Each file here is a [Ringkeeper](https://github.com/alexyushkin/ringkeeper) recipe: an agent
and its routines, with no keys and no client's names. Ringkeeper ships these as its starters:
the same files are in its own `recipes/` folder, and a test there keeps them the same.

To use one, in Ringkeeper open a project's Routines, click **New routine**, and pick it under
recipes, or choose **Import a recipe from a file or a link** and paste the file's GitHub link, like
`https://github.com/alexyushkin/ringkeeper-recipes/blob/main/daily-digest.json`.
You see everything in it before it's added, and its routines start paused.

| Recipe | What it does | Needs |
|---|---|---|
| `fix-failed-automation` | When an n8n run fails, finds out why and proposes a fix | n8n |
| `website-down` | When the site stops answering, takes a first look | - |
| `vercel-deploy-failed` | Explains a failed Vercel deploy and the likely fix | Vercel |
| `github-check-failed` | Finds the failing step of a GitHub check | GitHub |
| `github-issue-triage` | Sums up a new issue and drafts a reply | GitHub |
| `daily-digest` | A weekday-morning digest of what changed | - |
| `weekly-client-report` | Drafts the week's report for the client on Fridays | - |
| `lead-follow-up` | Drafts a reply to a new lead sent to its webhook | - |
| `data-sync-check` | Checks every morning that connected systems agree | - |
| `inbox-triage` | Sorts new Gmail and drafts replies to urgent mail | Google |
| `call-prep` | Today's meetings with people from outside, with what to know, in the morning brief | Google |
| `reply-drafts` | A draft reply to new mail that needs an answer, in the morning brief | Google |
| `promises-from-calls` | What people promised on the day's calls, for you to confirm, in the morning brief | Fireflies, Granola or Otter |
| `forward-an-email` | Does what your note says on an email you forward to yourself | Google |
| `airtable-new-record` | Checks a new Airtable record for missing or odd fields | Airtable |
| `monthly-housekeeping` | Lists stale records, idle automations and expiring keys | - |
| `weekly-speed-check` | Checks the site's main pages' speed every Monday and compares | PageSpeed Insights |
| `monthly-search-and-speed` | Search clicks next to each page's speed, as a monthly draft | Google, PageSpeed Insights |

Changes to production, sent messages and charges wait for your approval in Ringkeeper, whatever
a recipe says. The format is described in [Recipes](https://github.com/alexyushkin/ringkeeper/blob/main/docs/recipes.md).
