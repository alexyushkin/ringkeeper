# Working faster

Small things that save a trip.

## Quick request

Press **Ctrl+Alt+R** anywhere, and a small box opens over whatever you're doing.
Type or hold the mic, choose a client or project if you like, and send. It says
**Sent**, with a link to the conversation, and closes. Change the key or turn it off
in Settings › Advanced › Quick request. If another app already uses it, Ringkeeper
says so and you can pick another.

## Sending with the keyboard

Every box you type in works the same way: the request box on Home, the quick request,
a conversation, **Continue this task**, answers to questions and plans, and Help.
Under each box a line says which key sends.

Choose in Settings › General › Send with:

- **Ctrl+Enter** (the default): Enter starts a new line. On a Mac it's **Cmd+Enter**.
- **Enter**: Shift+Enter starts a new line.

The choice is kept by Ringkeeper, not the browser, so it's the same in every browser you
open Ringkeeper in. **Esc** leaves the box. While the @ list is open, Enter picks
from it and nothing is sent. In a plan's note, the key sends it as **Ask for changes**; it
never approves a plan or a change.

## What's folded away

Home, the menu and Settings show what most people use, and keep the rest one click away:

- **Home:** saved requests, **Sent for later** and the digest are under **More on Home**, a
  line under the request box that's there only when one of them has something.
- **The menu:** **Agents**, **Routines** and **Activity** are under **More** at the end of
  the sidebar. It stays open while you're on one of them. On a phone they're under the
  **More** tab, as before.
- **Settings:** the sections few people need are under **More settings** at the end of their
  tab: Where Claude runs; Slack and Discord; Quick request, importing your AI apps' tools
  and Self-test; Your name, Notion AI memory and Shared notes. Search (Ctrl K) still finds
  every one, and opens it.

## Send later

Under the request box on Home, **Send later…** picks a day and time (this computer's
time). The request waits until then, in its conversation and in **Sent for later** on
Home (under **More on Home**), each with **Cancel**. At its time it's routed like any request.

If Ringkeeper isn't running then (the computer was asleep, say), it runs when Ringkeeper
starts, unless that's more than 6 hours late: then it doesn't run, and its conversation
says so. A time can be up to 90 days ahead.

## Mentions

Type **@** in any request box to name a client, project, connection or agent. A
mention is a firm choice: the request goes there, whatever else it says. Mention a
client with several projects and Ringkeeper asks which.

## Attach files to a request

Drop files on the request box, or use the clip. They go into an `attachments` folder
in the project its task runs in, and the task is told where they are. Up to 50 MB
each. A task can save an email's attachment or a file from Drive, OneDrive or storage
there too, to work on it, and it's then listed with the task's files.

## Run again and saved requests

A finished task's **More** button has the actions that aren't the result itself:

- **Run again** starts the same request as a new task.
- **Save this request** (on the task's page) keeps it on its project as a shortcut: saved
  requests are on Home under **More on Home**, one click to fill it in.
- **Remember this** keeps the result, edited as you like, in the project's memory.

Under a task's result in a conversation, **More** has **Remember this** and **Run again**.

## Keys already in a project

When a project has a folder, its Overview and Connections tabs look in its `.env` files
and config files for keys they know, like `DATABASE_URL`, `AIRTABLE_API_KEY`, `N8N_API_KEY`,
`VERCEL_TOKEN`, `TWILIO_*` and `GITHUB_TOKEN`. Each shows masked, with **Connect…** or
**Skip**. Nothing is added until you confirm that one, and nothing outside the
project's folder is read.

## Connection health

Every connection is tested once a day, reads only, like the Test button. Its card
shows the result and the reason it failed. If one stops working, or a key is 7 days
from expiring, your channels say so. GitHub tells Ringkeeper when its tokens expire;
for others, write the date on the card (Details › Change). **Test all** on Connectors
runs it now. Turn it off in Settings › Notifications › Connection check.

## Approvals by keyboard

On Approvals: **J** next, **K** previous, **A** approve, **D** deny. A change that
needs the connection's name typed puts you in that box instead.

**Approve all N like this** shows when one task is waiting on the same action, with
the same details, more than once.

## Trust an action for an hour

**Approve, and trust this in the project for 1 hour** lets that tool on that connection
run without asking in that project, for an hour. It's never offered for deletes or
anything else that needs the name typed, and even under a trust such a call still
asks. Approvals lists what's trusted, with **Stop trusting**. Every trust and every
call under one is in Activity.

## Morning brief

Home opens on **Today**: one card for the day, across every client, in five parts:

1. **Waiting for you**: every approval and question still open.
2. **Today's meetings**: who you're meeting and what to know.
3. **Replies drafted**: replies an agent drafted for you. Nothing was sent.
4. **Promises due**: what someone said they'd do, due today or late.
5. **Went wrong**: tasks that failed or weren't done in the last day, connections that stopped
   working, watches that can't look, clients over their monthly cap, and anything an agent
   said it couldn't read. A broken connection is always here, so a bad day never looks quiet.

Pick a client to see only theirs. Each line has **Open** (the email, event or call note it
came from, or the task, routine or connection in Ringkeeper), **Done** (gone from the brief)
and **Snooze** (back at tomorrow's brief). Done on an approval only takes it off the brief: it
still waits in Approvals.

**Where meetings, replies and promises come from.** Each client's own agents add them, from that
client's own connections, while they run: a routine that reads the calendar each morning, say.
An agent can only add to its own client's part, and every line needs a link to where it came
from, on the site of one of that agent's connections; a line without one isn't added. The card
puts the parts together with plain code: building it runs no AI and costs nothing.

Three [recipes](recipes.md) fill it. Each starts paused: try it with **Dry run** first.

- **Call prep:** every weekday at 6:30, today's meetings with people from outside, each with
  what to know before it. Internal meetings and blocks are left out. Its second routine,
  **Before a meeting**, takes a fresh look one to two hours before each one.
- **Reply drafts:** when new email arrives, a draft reply only to mail that needs an answer
  from you, saved in Gmail as a draft. Nothing is sent.
- **Promises from calls:** every weekday at 18:00, what people promised on the day's calls,
  from Fireflies, Granola or Otter.

**Promises wait for your OK.** A promise an agent found shows **Needs your OK**, with its date
(marked **date guessed** when nobody said one). Change the date if you like and press
**Confirm**: only then does it count as due. One you don't confirm drops off after a week.

**What it costs.** Building the card costs nothing. The recipes' runs cost what any run costs:
roughly a few cents each with an API key, about 25 cents per client a morning for all three on
Sonnet, or a cent or two on Haiku. On a Claude plan they count toward the plan's limits instead.

**What the brief never does.** It doesn't send, book or change anything. Approvals, typed
confirmations and never lists stay as they are. Lines are kept 30 days at most, and lines an
agent made from Google Workspace content go when its Google connection does.

**On your phone.** Turn on Settings › Notifications › Morning digest and set the time: Telegram,
Slack and Discord get a short version, with how many lines each part has and what went wrong in
Ringkeeper's own words. No line an agent wrote from a client's email or calendar is sent there.

**The last 24 hours**, under **More on Home**, still counts per client what ran, what wasn't done
(amber), what failed (red) and what waits for you. Each count opens the list of those tasks. Check
my setup's requests and the demo's tasks aren't counted: a line under the card says they ran, with
a link to the report.

## Lists of checkboxes

Every list of projects, clients, connections or tools works the same way: an agent's
connections, Link to…, a channel's clients and projects, what a sign-in may be used for,
the writes that run without asking, adding projects from Claude, and the task and
conversation lists.

- **Select all** and **Clear** are above it, with how many are ticked ("3 of 4 selected").
- **Space** ticks or unticks the box you're on. **Shift-click** ticks or unticks every
  row between that one and the last one you clicked.
- With more than 8 rows there's a filter box, and the rows are grouped by client, each
  group with its own Select all. Select all with a filter typed ticks only what it shows.
- Where a connection is a client's, only one client's projects can be ticked at a time.

## Back and Forward

In the desktop app, the two arrows at the window's top left go back and forward through where
you've been: pages, a page's tabs (Settings, a project), and the conversations and tasks you
opened. They're greyed out when there's nowhere to go. Alt+Left and Alt+Right do the same
(Cmd+[ and Cmd+] on a Mac), and so do a mouse's back and forward buttons. Going back puts the
page where you left it: scrolled to the same place, with the same details open.

A dialog doesn't add a step: Back with one open closes it. A page's own **‹ Back** link goes
back the same way when you came from inside the app, and to the page above it when you opened
the page directly. In a browser the arrows are hidden: the browser has its own.

## Search with Ctrl+K

Ctrl+K (Cmd+K on a Mac) opens a search over pages, clients, projects, connections and
every section of Settings. Type a title or a plain word: "setup" finds Check my setup,
"test" the Self-test, "memory" Notion for every project, "backup" Automatic backups,
"budget" the spending cap. Choosing a section opens Settings on its tab, with the section
open and scrolled into view. **Run Check my setup** and **Run the self-test** open theirs
with the question already asked: nothing starts until you say so.

## Pins and recents

The client and project switcher, and Ctrl+K, list what you pinned and what you used
lately first. The star beside the switcher pins what's chosen.
