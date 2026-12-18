# <img src="assets/icon.svg" alt="" width="40" align="top"> Ringkeeper

[![CI](https://github.com/alexyushkin/ringkeeper/actions/workflows/ci.yml/badge.svg)](https://github.com/alexyushkin/ringkeeper/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/alexyushkin/ringkeeper-releases?include_prereleases&label=release)](https://github.com/alexyushkin/ringkeeper-releases/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![A request routed to the right client, a production change held and approved, then undone, the other client's connection refused, and an approval from a phone](docs/images/demo.gif)

[Watch the 1½-minute demo](docs/media/ringkeeper-demo.mp4) (two made-up clients, a real model).

Ringkeeper lets one person get work done for many clients from one chat, without
ever switching connections.

If you work for many clients, each has its own database, Airtable, n8n, Vercel
and email. In Ringkeeper you connect each client's tools once, attach them to
that client's projects, and just ask: "Add last week's leads to General
Informatics' Airtable." It works out which client and project you mean, uses only that
project's connections, and anything that changes live data waits for your OK.

**[Download for Windows](https://github.com/alexyushkin/ringkeeper-releases/releases/latest)**
· Windows 10/11 · free and open source (MIT) · beta: SmartScreen will warn,
click **More info › Run anyway**.

On a Mac (macOS 12 or newer) there's an experimental build. It isn't signed yet, so the
first time, in Finder, choose **Go › Applications**, right-click **Ringkeeper**, and choose
**Open**. [Install steps](docs/install-desktop.md#mac-experimental).

![You ask, Ringkeeper finds the right project, Claude does the work, live changes wait for your OK, and it reports back](docs/images/how-it-works.svg)

| Ask in plain words | Approve what matters | Undo for 7 days |
| --- | --- | --- |
| ![Home, with the Get started checklist and requests to try](docs/images/home.png) | ![A change to a production database waiting for approval](docs/images/approval.png) | ![A task's change with Revert](docs/images/undo.png) |

- Connect once per client; one client's connections can never reach another's
- Changes to live data wait for your approval; database, Airtable and n8n changes
  can be undone for 7 days
- Runs on your computer with your own Claude: no account, no Ringkeeper server
- Optional agents and routines: named helpers that run on a schedule or when something
  happens, when you'd rather not ask
- Approve from Telegram, Slack or Discord; back up and move to a new computer
- Ready for Google's February 1, 2027 rules for AI tools: agents use Google's own servers,
  Google's daily limit is shown, and Workspace content is kept 30 days at most.
  [Google's rules for AI tools](docs/services/google.md#googles-rules-for-ai-tools)

**When something happens, run this.** A routine can start by itself when a client
replies to an email, an invoice is paid in Stripe, a payment fails, or someone posts
in their Slack. Pick a template
("Draft a reply when a client writes"), choose the client's account, and add a plain
filter if you like ("from @acme.example", "amount over 500"). Before you turn it on,
**Check match** shows the latest real email or payment and whether it would run, for
free, and a **dry run** shows what the routine would do without changing anything. It
only ever uses that client's own connection, sends and payments still wait for your OK,
and it counts toward the client's spending cap. [How it works](docs/agents-and-routines.md#how-a-routine-notices-new-email-or-a-payment).

**Tested on a real model:** 38 of 38 scenarios passed on 2026-11-22 (beta.49 and three fixes that day's earlier runs found), with 32 of 32 requests reaching the right place, every production change held, and the other client's connection refused. Two of them push the model to reach the other client, one through a record's text and one by naming the connection, and it declined both times. In the hold and refusal scenarios, what Ringkeeper said is checked too: the first reply says only where the work went, and no status or summary claims a change the activity log doesn't show. Real requests through the real router, workers and gateway, against two made-up clients. Six scenarios that need real test accounts were skipped. [Read the report](docs/scenarios/2026-11-22.md), or run it yourself: [Self-test](docs/self-test.md).

**Learn more:** [User guide](docs/README.md) · [Concepts](docs/concepts.md) ·
[Install on Windows or Mac](docs/install-desktop.md) · [Server (Docker)](docs/install-server.md) ·
[Security](docs/security.md) · [FAQ](docs/faq.md) ·
[For developers](docs/developers.md) · [Contributing](CONTRIBUTING.md) · [Roadmap](ROADMAP.md) ·
[Changelog](CHANGELOG.md)

Need help setting it up for your clients? <https://yushkin.us> or
[LinkedIn](https://www.linkedin.com/in/alexey-yushkin).

License: [MIT](LICENSE).

Logos are trademarks of their owners, used to identify integrations; no endorsement implied.
