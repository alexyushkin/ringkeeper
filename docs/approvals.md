# Approvals and safety

Ringkeeper lets the AI read freely and makes it ask before it changes anything
that matters.

## What waits for you

- **A change on a production connection**: a database update, a new Airtable
  record, an n8n workflow change, a Vercel deploy.
- **Anything that reaches real people**, on any connection: an email, a text, a
  call, a calendar invite, a shared file.

Reads never wait. Changes on staging and development connections run straight
away and are logged. A Google account can let a single tool run without asking
(per account, in its settings), except sending email.

**Saving an email draft doesn't wait**, on Gmail, a Google account, Outlook or any mailbox:
a draft reaches nobody. It's logged, and the task's result links each draft it saved (or
says which connection's drafts folder it's in), so you can check it and send it yourself.
Sending always waits. To have drafts wait for your OK too, turn on **Hold drafts for my OK
too** in the connection's Details (on a Google account, it's the **create_draft** tool under
Tools and approvals). A saved draft can be undone from the task page: the draft is deleted.

An email to more than 10 people at once needs the connection's name typed, on every email
connection, and can't be approved from Telegram, Slack or Discord.

## Never run these

A connection's never list holds the actions that never run: not in any task, not from any
AI app, not when approved, whatever a project's link allows. Open the connection's Details ›
**Never run these**, put one per line, and click **Save the never list**. An entry is a tool's
name, or a pattern with one \* (`delete_*` stops every tool whose name starts with delete\_,
`*_drop` every one that ends with \_drop); capitals don't matter. For a server that passes its
own tools through, its tool names are matched too.

A blocked call is told plainly that nothing ran and is on the list, and the activity log shows
it as refused. A change already waiting for approval is refused when approved, if its action
went on the list meanwhile. Only you change the list, here: no task, AI app or message can.
Taking anything off asks for your password again. A connection brought over from Ringkeeper
Connect keeps the never list it had there.

## Approving

Held actions are in **Approvals** (with a count in the sidebar), in their
conversation, and in your notification channels. Each shows exactly what would
run, on which connection, for which client and project. **Approve** runs it;
**Deny** (with an optional note) tells the AI not to, and why.

The card shows what's being approved without a click. For an email or a draft, that's To,
Subject and the body (a long body shows its first 12 lines, with **Show all** for the rest);
for a social post, its words, pictures (their address and description), links and when it goes
out; for other changes, the values that matter, like the SQL or the amount. **Show details** is
only for the raw arguments.

On a task or conversation page, what's waiting for you (approvals, questions, plans) is
under the latest result, in the order it came, where you're reading. One that arrives while
the page is open scrolls into view. If one is off-screen, a bar at the bottom says so
("1 approval waiting"); click it to jump there.

Before it runs, an approved action is checked again against today's setup: if
the connection was unlinked or narrowed since, it's refused. Where it can,
Ringkeeper also checks the target hasn't changed since the action was held, and
asks the AI to redo it if it has.

**Destructive changes need the connection's name typed**: deleting rows,
dropping or altering tables, anything the check can't read for certain. These
can't be approved from Telegram, Slack or Discord: those say *Open in
Ringkeeper*.

The same goes for what can't be taken back on the newer connections: sending to many
people at once, deleting a file or an email, a DELETE through an API. These always ask,
even on test data; they can't be trusted for an hour, and no per-tool setting lets them
run by themselves.

**Business systems follow the action, not the vendor.** Reports and lookups run. Edits wait
for approval, even on test data; saving an email draft runs, as above. Anything that sends to real people, publishes,
posts to the books, moves money, deletes, changes who has access or adds ongoing cost needs
the name typed, in the app itself. On these services a per-tool setting can make a tool
stricter, never looser. Nothing on an accounting connection ever runs by itself, even after
you've approved one like it. An approval that moves money shows the amount, currency,
counterparty and account in large text, as written in the call; anything the call doesn't
say shows as not stated.

**Card and bank numbers never go through.** A tool call that carries one is refused
before it's sent, and they're removed from logs, conversations, a task's events and the
audit log. Use the service's own hosted page, or a token it issued.

A held action expires after 24 hours if nobody answers.

## Edit before you approve

When the words are nearly right, fix them on the card instead of denying it. **Edit text** opens
the words the action sends or saves: an email's subject and body, a post's text, a comment.
Who it goes to, what it acts on, and which tool and connection do it can't be edited here: for
those, deny it with a note.

While the editor is open, **Approve** is off, so an edit you haven't saved can't be lost by approving
the agent's version. Save it, or press **Cancel** to drop it. If a check refuses your edit, the card
says why and nothing changes.

**Save** doesn't run anything. The edited version is a new approval in the old one's place, checked
again from the start as if the agent had asked: the connection's link and never list, the
client's Look only setting, card and bank numbers, the service's own checks, and whether it needs
the connection's name typed. It has its own fingerprint, so nothing can change it between your Save
and your Approve, and it always waits for **Approve**: it can't be trusted for an hour. The agent
hears that you edited it, and which part.

### Remember this for next time?

After an edit, the card asks what to remember, so the same fix isn't needed again. Write it in
your own words ("Sign replies Dana, and keep them under five lines") and choose who it's for:

- **The agent** that made it: only that agent reads it, at the start of each run.
- **This project:** every agent and task in the project reads it.
- **My memory:** across every client, so it can't name one (see [My memory](services/notion.md#my-memory)).

Nothing is kept until you press **Save**. **Not now** keeps nothing. A rule made from a Google
Workspace email or document follows the 30-day rule for Workspace content.

**Try it** then runs the same routine again on up to 5 of its past cases, as dry runs: reading
works, and anything it would send or change is listed instead. The card shows what it's likely to
cost first, from what those runs cost before, and nothing starts until you press it. It works on
a routine's runs; an edit to a request you typed has no past cases to try.

## One post for several accounts

When a task or an AI app posts the same thing to several of a client's accounts (Bluesky,
Facebook Pages, Instagram, Threads), each account's post waits on its own card, showing exactly
what goes out there, and Approvals puts them together under **Post to all**. Posts count as one
when they're for the same client and from the same task, or asked for within five minutes of
each other. A post that needs its connection's name typed still does: the group has a box for
each. Any card can still be approved or denied by itself.

Instagram and Threads publish in two steps: preparing the post, then publishing it. Both cards
show the post. If Ringkeeper no longer has it (the activity log clears what calls contained after
30 days), the second card says so and gives the post's ID, so you can check it first.

## A tool that asks you something

Some services' tools stop partway through a call to ask: which account, a code they sent you,
"delete all 40 products?". The question shows in Approvals (and wherever your questions go, such
as Telegram) as a short form, one box per thing it asks, naming the connection that asks. The
call waits: **Answer** sends your answer to the tool and it carries on; **Decline** tells it no.
If it isn't answered within about four minutes, the tool is told you didn't answer, and the
question closes. A question that asks you to open a page shows the page's address; open it
yourself, then click **Done**. On Telegram, answer with one line per box, like `Account: Outlet`.
What a tool asks is its own words: check it as you would any request to approve.

## Snooze

**Not now?** under an approval snoozes it for an hour, three hours, or until tomorrow at 9
(only the times before it expires are offered). Until then it isn't in Approvals or its count,
and nothing notifies you about it. Then it's back, with a fresh notification in the desktop app
and your channels. Snoozed approvals are listed at the bottom of Approvals; **Wake it now**
brings one back early. Snoozing is in Activity. The task that's waiting goes on waiting: a snooze
doesn't approve or deny anything.

J, K, A and D work on the Approvals page, and one action can be trusted for an hour:
see [Working faster](working-faster.md#approvals-by-keyboard). On a business system or an
add-on tool, that covers that one action on that connection, not everything it can do.

## The record

Every change attempt and every refusal is in **Activity** with the time,
project, connection, what was asked, and what happened. Nothing in that log can
be edited or deleted, by you or by Ringkeeper.

## Stop everything

**Settings › Stop everything** stops every running task and pauses new work.
Approvals wait where they are until you resume.
