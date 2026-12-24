# Agents and routines

*An agent is who does the work; a routine is when it runs.*

## Agents

An agent is a named helper in one project (**Agents › New agent**, or a
project's Agents tab):

- **Instructions** it follows every time: tone, what to check, what never to
  touch.
- **Connections** it may use: some of the project's. A shared tool only when
  you tick it. Ringkeeper refuses its calls to anything else.
- Its own **model**, **effort** and **how independently it works**, or the
  project's.

In a request, ask it by name: "ask the follow-up agent to draft replies to
today's leads."

## Routines

A routine runs one agent with a prompt (**Routines › New routine**: the
project, then its agent; you can create the agent right there):

- **On a schedule:** every day, weekdays, chosen days, monthly or every few
  hours, at a time in your time zone. After the computer slept, one run makes
  up for the missed ones.
- **When something happens:** a new email matching a search, a meeting with people from
  outside coming up in the calendar, an event in
  Stripe (an invoice paid, a payment failed), a message in a client's Slack
  channel, a new Airtable record, a file added
  to the project's folder, or its webhook being called (on this computer only). Or something going wrong: see Automation watch below.
- **By hand:** Run now.

A routine's agent can add to the morning brief on Home: a meeting today, a reply it drafted, a
promise someone made, or a connection it couldn't read ([Morning brief](working-faster.md#morning-brief)).
It only adds to its own client's part, and each line links to where it came from.

New routines start paused, with **Test run**. Each run is an ordinary task:
reads run, changes wait for your approval like any other. Limits per run (steps,
minutes, a dollar cap with an API key) and runs per day keep it in check. Pause
one routine, a project's, or all of them (also from the tray).

Templates to start from. When something happens: draft a reply when a client writes,
prepare for a meeting,
thank a client when an invoice is paid, tell me when a payment fails, fix a failed
automation, a new-lead follow-up draft. On a schedule: daily digest, weekly report, data
sync check. Below them are [recipes](recipes.md): an agent with its
routines, from the starters, a file or a link.

### Before a meeting

**A meeting with people from outside is coming up** watches a Google account's primary
calendar. It looks once an hour at the next two hours, so each meeting starts one run, one to
two hours before it begins. Internal meetings (everyone from the account's own domain), blocks
and focus time, all-day events, cancelled ones and meetings the account declined are left out.
What's in the calendar when you turn it on doesn't count; a meeting moved to a new time is a
new one. The run gets `{{event.what}}`, `{{event.start}}`, `{{event.attendees}}` and
`{{event.link}}`.

Each look is one of Google's daily requests: about 24 a day per Google account, or 10 within
working hours of 8:00 to 18:00. With one Google app for every client, that's about 50 a day at
5 clients, 200 at 20 and 500 at 50, of Google's free 5,000 for Calendar.

### Dry runs

A routine on a schedule has **Dry run** next to Test run: one run of its prompt where reading
works and anything it would send, save or change is refused and listed instead. A routine that
starts when something happens has **Dry run on it**, after Check match (below). Either costs
what a run costs, and works while the routine is paused. After you edit one of a routine's
approvals and keep a rule, **Try it** dry-runs it on up to 5 of its past cases
([Edit before you approve](approvals.md#edit-before-you-approve)).

### Is it worth keeping?

A routine's page has **Last 30 days**: what became of each change it asked you to approve, and
what it cost.

- **Accepted as is:** you approved it without a change.
- **Edited:** you changed its words first ([Edit before you approve](approvals.md#edit-before-you-approve)).
- **Denied:** you said no.
- **Ignored:** nobody answered before it ran out.

An approval closed because you stopped its task isn't counted. Next to those: how many times it
ran, and the AI cost of all its runs, dry runs and test runs included, as the model estimates it
(not a bill).

When fewer than half of at least 10 were accepted as is, the page says it may be worth a look and
offers **Edit** and **Pause**, and the routine list marks it **worth a look**. Nothing changes unless
you do: a routine is never paused for this.

### How a routine notices new email or a payment

Ringkeeper looks at the client's own account every 2 minutes, reading only, and
remembers where it left off. So nothing is missed between looks, and nothing that
happened runs a routine twice, even if Ringkeeper restarts. What's already there
when you turn a routine on doesn't count, and neither does what happened while it
was paused.

- **Email:** each new message in the Google account. If the app was off for more
  than about a week, Gmail can't say what's new since; Ringkeeper then looks at the
  last two days once and starts again from there.
- **Mail the account sent itself doesn't count**, so a routine that sends email
  can't set itself off.
- **Stripe:** each new event in the client's Stripe account, read with a
  [restricted key that can only read events](services/stripe-events.md). **Which
  events** takes Stripe's names (`invoice.paid`, or `charge.*`); empty is every one.
- **Slack:** each new message in one channel of the client's workspace, read by a
  [read-only app made there](services/slack-workspace.md). Invite it to the channel
  first: `/invite @Ringkeeper`.
- Several routines can watch the same account: it's looked at once, and each
  routine decides for itself.
- Each routine also has a limit per day, and can have one per hour.

### Only when: filters

A routine that starts on an email or a Stripe event can narrow it, in plain words, and
every one you fill in must match:

- **From** (or **The customer's email** for Stripe): an address, or `@acme.example` for
  anyone there. Several, separated by commas.
- **The subject contains** (email): `invoice`.
- **The amount is over** (Stripe): `500`.
- **Which events** (Stripe): `invoice.paid`, or `charge.*`.
- **It mentions**: a word anywhere in the subject or the text.
- **Runs an hour, at most**: on top of the daily limit, so a burst can't run it 50 times.

### How often, and working hours

- **Check every**: 2 minutes unless you choose otherwise, from every minute to every
  hour. Several routines on one account are checked as often as the most eager of them.
- **Only during working hours**: the days and times a routine may run on what happens,
  in your time zone, such as weekdays 8:00 to 18:00. A window can cross midnight
  (22:00 to 6:00 belongs to the day it starts). Outside the hours nothing is checked
  for that routine and no AI runs. The routine page says when it starts again.
- **What happens outside them**: **Run it when the hours start** (the default). The
  first check of the morning finds what came in overnight, and each event still runs
  only once. Or **Skip it**: the event log says each one came in outside the hours.
  If another routine on the same account is in its hours, the event is noticed then,
  and yours shows **later** in its event log until its hours start.

A routine started by its webhook or by a file in its folder can have working hours too.
Outside them, a call or a file is written down and waits for the hours, or is skipped; no
AI runs meanwhile.

- **Use for this project's routines** or **Use for every routine**, under the hours,
  sets the same hours on every routine that starts when something happens, in one go.
  Each keeps its place, and what's waiting for its hours.
- Changing a routine's filters, hours or how often it checks doesn't start it again
  from now: only changing what it watches does.

### Trying it: Check match, dry run, event log

On a routine's page, under **When this happens**:

- **Check match** reads the latest real event this trigger would see (the newest email,
  the newest Stripe event) and says whether the routine would run on it, and why: "the
  sender (billing@contoso.example) isn't @northwind.example". It only reads, and no AI
  runs, so it's free.
- **Dry run on it** then runs the routine on that event for real, except that nothing
  changes: reading works, and anything it would send, save, pay or delete is refused and
  listed as what it would have done. It costs what a run costs, and counts toward the
  client's monthly cap, but not toward the routine's daily limit. It works while the
  routine is paused.
- **The event log** lists what the trigger saw since it was turned on, newest first, each
  with **ran** (and a link to the run) or **skipped** and why: paused, before it was
  turned on, sent by the account itself, a filter, or a limit.
- The section's first line says when it last started a run, how many runs events started,
  and when it last looked. If the last look failed, it says why.

Server installs can also take webhooks, so a routine hears sooner: see
[Webhooks on a server install](webhooks.md).

## Automation watch

A routine can watch a client's automations and start when one goes wrong:

- **An n8n workflow run fails** (all of a connection's workflows, or one).
- **A Vercel deploy fails** (one Vercel project).
- **A GitHub check fails** on a branch's latest commit, or **an issue is opened**.
- **A website stops answering**: an error, or no answer in 15 seconds.

Each is checked every 2 minutes, reading only. What's already there when you turn
the routine on doesn't count; each new failure starts one run. A website being down
is one event until it answers again.

Ringkeeper reads n8n, Vercel and GitHub through the project's own connection, the same
way a task does: the project's connections only, never another client's, with keys
and secrets kept out of what the routine sees. A website is checked from this
computer with no key; only whether it answered is kept.

The run gets `{{event.what}}` (what went wrong, in a sentence), `{{event.link}}`
where there is one, and the details, like `{{event.execution_id}}` for n8n. The
**Fix a failed automation** template starts from these: the agent finds out why,
says it in plain words, and proposes a fix, which waits for your approval like any
change to production.

Home shows a line for it: how many routines are watching, the last problem they
found, and any watch that can't look (a connection that stopped working, say).
