import { expect, test, type Page } from "@playwright/test";

import { demoSql, python, setupCode } from "./stack";

/*
 * One run through the app on a fresh stack, in order: the wizard, a message,
 * approving held writes (an ordinary one and one that deletes data), a
 * transcript, a voice request through the real speech service, and the
 * phone layout at 375 px.
 */

const PASSWORD = "e2e owner passphrase 1234";
const PROD_DSN = "postgresql://demo:demo-local-only@demo-targets:5432/acme_prod";

function hold(sql: string): string {
  return python(`
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.db import session_scope
from ringkeeper.models import InstanceType
from ringkeeper.services import decisions
call = ToolCall(caller=Caller("acme-web", "e2e-session", "e2e-token"), service=InstanceType.SUPABASE,
                tool="execute", instance="acme-database", args={"sql": ${JSON.stringify(sql)}})
with session_scope() as session:
    print(decisions.hold(session, call, "acme-database").id)
`);
}

/** An email held for approval, asked for by a session with no task. */
function holdEmail(body: string): string {
  return python(`
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.db import session_scope
from ringkeeper.models import InstanceType
from ringkeeper.services import decisions
call = ToolCall(caller=Caller("acme-web", "e2e-session", "e2e-token"), service=InstanceType.MAILBOX,
                tool="send_email", instance="acme-mail",
                args={"to": ["anna@acme.example"], "subject": "Your invoice", "body": ${JSON.stringify(body)}})
with session_scope() as session:
    print(decisions.hold(session, call, "acme-mail").id)
`);
}

function decisionStatus(id: string): string {
  return python(`
from ringkeeper.db import session_scope
from ringkeeper.services import decisions
with session_scope() as session:
    print(decisions.get_decision(session, "${id}").status.value)
`);
}

async function waitFor(check: () => string, expected: string): Promise<void> {
  await expect.poll(check, { timeout: 60_000, intervals: [500, 1000, 2000] }).toBe(expected);
}

test("the whole app on a fresh stack", async ({ page }) => {
  await test.step("the wizard: login, recovery key, Claude, a project and a working connection", async () => {
    await page.goto("/");
    await expect(page).toHaveURL(/\/setup$/);
    await page.getByLabel("Setup code").fill("WRNG-CODE");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByLabel("Password again").fill(PASSWORD);
    await page.getByRole("button", { name: "Create login" }).click();
    await expect(page.getByText("That setup code isn't right")).toBeVisible();

    await page.getByLabel("Setup code").fill(setupCode());
    await page.getByRole("button", { name: "Create login" }).click();
    await expect(page.getByText("If you lose this file, you'll need to re-enter your connection secrets.")).toBeVisible();
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download recovery key" }).click();
    expect((await download).suggestedFilename()).toBe("ringkeeper-recovery-key.txt");
    await page.getByLabel("I saved the recovery key somewhere safe").check();
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel("Anthropic API key").fill("sk-ant-api03-wrong-key-000000000000000000");
    await page.getByRole("button", { name: "Check and save" }).click();
    await expect(page.getByText("didn't accept this key")).toBeVisible();
    await page.getByLabel("Anthropic API key").fill("sk-ant-api03-e2e-0000000000000000000000000");
    await page.getByRole("button", { name: "Check and save" }).click();
    await expect(page.getByText("Anthropic accepted the key.")).toBeVisible();
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByRole("button", { name: "Skip for now" }).click();

    await page.getByLabel("Client", { exact: true }).fill("Acme");
    await page.getByLabel("Project name").fill("Acme web");
    await page.getByLabel("What is it?").fill("Acme's customer website and its plans.");
    await page.getByLabel("Folder").fill("acme-web");
    await page.getByRole("button", { name: "Add project" }).click();

    await page.getByRole("button", { name: /^Database/ }).click();
    await page.getByLabel("Connection string").fill(PROD_DSN);
    await page.getByText("Yes, live client data").click();
    await page.getByLabel("Name", { exact: true }).fill("Acme database");
    await page.getByRole("button", { name: "Add and link to Acme web" }).click();
    await expect(page.getByText(/^Added Acme database\b/)).toBeVisible(); // ", for Acme web" once it has loaded
    await page.getByRole("button", { name: "Test connection" }).click();
    await expect(page.getByText("Connected: read 1 table.")).toBeVisible();
    await page.getByRole("button", { name: "Finish", exact: true }).click();
    await page.getByRole("link", { name: "Ask for something" }).click();
    await expect(page.getByRole("heading", { name: "What do you need?" })).toBeVisible();
    expect(await page.content()).not.toContain("demo-local-only");
    // The first-run tour shows once; skipping it is remembered.
    await page.getByRole("button", { name: "Skip the tour" }).click();
    await expect(page.getByRole("dialog", { name: "Ask here" })).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Get started" })).toBeVisible();
    // Back to Home within the app: it stays skipped.
    await page.getByRole("link", { name: /^Approvals/ }).first().click();
    await expect(page).toHaveURL(/\/approvals$/);
    await page.getByRole("link", { name: "Home", exact: true }).first().click();
    await expect(page.getByRole("heading", { name: "What do you need?" })).toBeVisible();
    await page.waitForTimeout(1000); // the tour would open just after the page does
    await expect(page.getByRole("dialog", { name: "Ask here" })).toHaveCount(0);
  });

  await test.step("sending a message", async () => {
    await page.getByLabel("Request").fill("How many customers does Acme have on the pro plan?");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page).toHaveURL(/\/threads\//);
    await expect(page.getByRole("heading", { name: "How many customers does Acme have on the pro plan?" })).toBeVisible();
    await expect(page.getByText("Routing…")).toBeVisible();
  });

  await test.step("approving a held prod write, then one that deletes data", async () => {
    const update = hold("UPDATE customers SET plan = 'enterprise' WHERE name = 'Coyote LLC'");
    await page.goto("/approvals");
    const card = page.locator(`[id="${update}"]`).locator("..");
    await expect(card.getByText("UPDATE customers SET plan = 'enterprise'")).toBeVisible();
    await card.getByRole("button", { name: "Approve", exact: true }).click();
    await waitFor(() => decisionStatus(update), "executed");
    expect(demoSql("acme_prod", "SELECT plan FROM customers WHERE name = 'Coyote LLC'")).toBe("enterprise");

    const destructive = hold("DELETE FROM customers WHERE name = 'Tunnel Paint Co'");
    await page.reload();
    const risky = page.locator(`[id="${destructive}"]`).locator("..");
    // It deletes rows, so the name must be typed; a plain DELETE can be reverted afterwards.
    await expect(risky.getByText("This change deletes rows. You can revert it for 7 days, but check it first.")).toBeVisible();
    const approve = risky.getByRole("button", { name: "Approve", exact: true });
    await expect(approve).toBeDisabled();
    await risky.getByLabel("Type acme-database to approve").fill("acme-database");
    await approve.click();
    await waitFor(() => decisionStatus(destructive), "executed");
    expect(demoSql("acme_prod", "SELECT count(*) FROM customers WHERE name = 'Tunnel Paint Co'")).toBe("0");
  });

  await test.step("an open edit can't be approved past", async () => {
    const email = holdEmail("The agent's words");
    await page.goto("/approvals");
    const card = page.locator(`[id="${email}"]`).locator("..");
    const approve = card.getByRole("button", { name: "Approve", exact: true });
    const trust = card.getByRole("button", { name: /^Approve, and trust this/ });
    await expect(approve).toBeEnabled();
    await card.getByRole("button", { name: "Edit text" }).click();
    await card.getByLabel("Body").fill("My words, not saved yet");
    await expect(approve).toBeDisabled();
    await expect(trust).toBeDisabled();
    await expect(card.getByText("Save or cancel your edit to approve.")).toBeVisible();
    await card.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(approve).toBeEnabled();
    // Cancel drops what was typed.
    await card.getByRole("button", { name: "Edit text" }).click();
    await expect(card.getByLabel("Body")).toHaveValue("The agent's words");
    await card.getByRole("button", { name: "Cancel", exact: true }).click();
    await card.getByRole("button", { name: "Deny", exact: true }).click();
    await waitFor(() => decisionStatus(email), "denied");
  });

  await test.step("a social post's card shows its words", async () => {
    const ident = python(`
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.db import session_scope
from ringkeeper.models import InstanceType
from ringkeeper.services import decisions
call = ToolCall(caller=Caller("acme-web", "e2e-session", "e2e-token"), service=InstanceType.VENDOR,
                tool="call_operation", instance="acme-social",
                args={"operation": "bluesky.create_post", "body": {"text": "Open late on Friday",
                      "images": [{"url": "https://acme.example/door.jpg", "alt": "Our front door"}]}})
with session_scope() as session:
    print(decisions.hold(session, call, "acme-social").id)
`);
    await page.goto("/approvals");
    const card = page.locator(`[id="${ident}"]`).locator("..");
    const post = card.locator("[data-post]");
    await expect(post.getByText("Open late on Friday")).toBeVisible();
    await expect(post.getByText("https://acme.example/door.jpg")).toBeVisible();
    await expect(post.getByText("Our front door")).toBeVisible();
    await card.getByRole("button", { name: "Deny", exact: true }).click();
    await waitFor(() => decisionStatus(ident), "denied");
  });

  await test.step("opening a transcript", async () => {
    const taskId = python(`
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.models import TaskStatus
from ringkeeper.services import tasks
with session_scope() as session:
    task = tasks.create_task(session, get_settings(), project="acme-web", prompt="Add a notes line")
    task.status = task.sessions[0].status = TaskStatus.SUCCEEDED
    task.summary = "Added the line to NOTES.md."
    first = task.sessions[0]
    tasks.add_event(session, first.id, 1, "sdk.assistant", {"message": {"content": [
        {"_kind": "TextBlock", "text": "I'll add the line now."},
        {"_kind": "ToolUseBlock", "name": "Edit", "input": {"file_path": "NOTES.md", "new_string": "voice works"}}]}})
    tasks.add_event(session, first.id, 2, "sdk.user", {"message": {"content": [
        {"_kind": "ToolResultBlock", "content": "The file NOTES.md has been updated."}]}})
    tasks.add_event(session, first.id, 3, "ringkeeper.diff", {"text": "+voice works"})
    print(task.id)
`);
    // Load more and the counts ride on these headers, through the web server here.
    const listed = await page.request.get("/bff/tasks?limit=1");
    expect(listed.headers()["x-total-count"]).toBeTruthy();
    await page.goto("/tasks");
    await page.getByText("Added the line to NOTES.md.").click();
    await expect(page).toHaveURL(new RegExp(`/tasks/${taskId}$`));
    // The result shows; how it ran is folded until it's asked for.
    await expect(page.getByRole("main").getByText("Added the line to NOTES.md.")).toBeVisible();
    await expect(page.getByText("I'll add the line now.")).toHaveCount(0);
    await expect(page.getByText("Cost (estimate)")).toHaveCount(0);
    await page.getByRole("button", { name: "How it ran: steps, cost and transcript" }).click();
    await expect(page.getByText("Cost (estimate)")).toBeVisible();
    await expect(page.getByText("I'll add the line now.")).toBeVisible();
    await expect(page.getByText("Used Edit")).toBeVisible();
    await page.getByRole("button", { name: "Show arguments" }).click();
    await expect(page.getByText('"new_string": "voice works"')).toBeVisible();
    await page.getByRole("button", { name: /Changes/ }).click();
    await expect(page.getByText("+voice works")).toBeVisible();
    // The task's other actions are behind More.
    await expect(page.getByRole("button", { name: "Run again" })).toHaveCount(0);
    await page.getByRole("button", { name: "More", exact: true }).click();
    await expect(page.getByRole("menuitem", { name: "Run again" })).toBeVisible();
    await expect(page.getByRole("menuitem", { name: "Save this request" })).toBeVisible();
    await page.getByRole("menuitem", { name: "Remember this" }).click();
    await expect(page.getByLabel("Note to keep")).toHaveValue("Added the line to NOTES.md.");
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect(page.getByLabel("Note to keep")).toHaveCount(0);
  });

  await test.step("a conversation shows a task's result and a new reply after a visit to the task", async () => {
    // Real use: a task finished while its page was open; back in the conversation, a second
    // request's reply came 4 seconds later, and the conversation showed neither.
    const [threadId, taskId] = python(`
from datetime import UTC, datetime
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.models import TaskStatus
from ringkeeper.services import tasks, threads
with session_scope() as session:
    asked = threads.post_message(session, "Find the emails from the flour supplier", author="owner", source="web", target_project="acme-web")
    asked.routing, asked.routed_at = {"tasks": []}, datetime.now(UTC)  # placed already: the router leaves it
    threads.add_reply(session, asked.thread_id, "Working on it in Acme web.")
    task = tasks.create_task(session, get_settings(), project="acme-web", prompt="Find the emails from the flour supplier", thread_id=asked.thread_id, message_id=asked.id)
    task.status = task.sessions[0].status = TaskStatus.NEEDS_INPUT  # nothing runs it meanwhile
    print(asked.thread_id, task.id)
`).split(" ");
    await page.goto(`/threads/${threadId}`);
    await expect(page.getByText("Working on it in Acme web.")).toBeVisible();
    await page.locator(`a[href$="/tasks/${taskId}"]`).first().click();
    await expect(page).toHaveURL(new RegExp(`/tasks/${taskId}$`));
    python(`
import uuid
from datetime import UTC, datetime
from ringkeeper.db import session_scope
from ringkeeper.models import Task, TaskStatus
with session_scope() as session:
    task = session.get_one(Task, uuid.UUID("${taskId}"))
    task.status = task.sessions[0].status = TaskStatus.SUCCEEDED
    task.finished_at = datetime.now(UTC)
    task.summary = "Three emails from the flour supplier, the last on Tuesday."
`);
    await page.goBack();
    await expect(page).toHaveURL(new RegExp(`/threads/${threadId}$`));
    await page.getByLabel("Request").fill("And the ones from the egg farm?");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.getByText("And the ones from the egg farm?")).toBeVisible();
    // Ringkeeper's reply to it, written as the router writes one: from another process.
    python(`
import uuid
from ringkeeper.db import session_scope
from ringkeeper.services import threads
with session_scope() as session:
    threads.add_reply(session, uuid.UUID("${threadId}"), "Two emails from the egg farm, both this week.")
`);
    await expect(page.getByText("Three emails from the flour supplier, the last on Tuesday.")).toBeVisible();
    await expect(page.getByText("Two emails from the egg farm, both this week.")).toBeVisible();
  });

  await test.step("Back follows the app's history: a page's tabs are steps in it", async () => {
    await page.goto("/settings");
    const tab = page.getByRole("tab", { name: "Notifications" });
    await tab.click();
    await expect(page).toHaveURL(/#notifications$/);
    await page.goBack();
    await expect(tab).toHaveAttribute("aria-selected", "false");
    await page.goForward();
    await expect(tab).toHaveAttribute("aria-selected", "true");
    // The arrows are the desktop app's: a browser has its own.
    await expect(page.locator("[data-history-arrows]")).toHaveCount(0);
  });

  await test.step("a voice request through the real speech service", async () => {
    await page.goto("/");
    const mic = page.getByRole("button", { name: "Hold to talk" });
    const box = await mic.boundingBox();
    if (!box) throw new Error("no mic button");
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.waitForTimeout(4500); // the fixture says it in 3.3 s
    await page.mouse.up();
    const heard = page.getByText("I heard:").locator("..");
    // Synthetic speech through a fake microphone and the small "base" model: the
    // robotic speech varies by machine ("Moise works", "My swergs", "the nodes"),
    // while "add a line to the ..." comes through every time.
    await expect(heard).toContainText(/add (a )?line to the \w+/i, { timeout: 120_000 });
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page).toHaveURL(/\/threads\//);
    await expect(page.getByText(/Spoken/)).toBeVisible();
  });

  await test.step("a sensitive change asks for the password again after a while", async () => {
    python(`
from sqlalchemy import text
from ringkeeper.db import session_scope
with session_scope() as session:
    session.execute(text("UPDATE owner_sessions SET confirmed_at = now() - interval '11 minutes'"))
`);
    await page.goto("/settings");
    await page.getByRole("tab", { name: "Advanced" }).click();
    await page.getByText("Download it again").click();
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download", exact: true }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText("This change needs your password again.")).toBeVisible();
    await dialog.getByLabel("Password").fill("not my password");
    await dialog.getByRole("button", { name: "Confirm" }).click();
    await expect(dialog.getByText("That password isn't right.")).toBeVisible();
    await dialog.getByLabel("Password").fill(PASSWORD);
    await dialog.getByRole("button", { name: "Confirm" }).click();
    expect((await download).suggestedFilename()).toBe("ringkeeper-recovery-key.txt");
    await expect(dialog).toBeHidden();
  });

  await test.step("the theme: light, dark or the system's, kept on reload", async () => {
    const background = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    await page.emulateMedia({ colorScheme: "light" });
    await page.goto("/settings#appearance");
    const theme = page.getByLabel("Theme");
    await theme.selectOption("dark");
    await expect.poll(background).toBe("rgb(18, 18, 17)");
    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await expect.poll(background).toBe("rgb(18, 18, 17)");

    await page.emulateMedia({ colorScheme: "dark" });
    await theme.selectOption("light");
    await expect.poll(background).toBe("rgb(241, 240, 236)");
    await theme.selectOption("system");
    await expect(page.locator("html")).not.toHaveAttribute("data-theme", /.*/);
    await expect.poll(background).toBe("rgb(18, 18, 17)");
    await page.reload();
    await expect.poll(background).toBe("rgb(18, 18, 17)");
    await page.emulateMedia({ colorScheme: "light" });
  });

  await test.step("other host names and oversized bodies are refused", async () => {
    const rebound = await page.request.get("/login", { headers: { Host: "attacker.example:13000" } });
    expect(rebound.status()).toBe(421);
    const bff = await page.request.get("/bff/setup/status", { headers: { Host: "attacker.example" } });
    expect(bff.status()).toBe(421);
    const sneaky = await page.request.get("/bff/projects/acme-web%2F..%2F..%2Fsettings");
    expect(sneaky.status()).toBe(404);
    const csrf = (await page.context().cookies()).find((c) => c.name === "rk_csrf")?.value ?? "";
    const big = await page.request.post("/bff/messages", {
      headers: { "x-csrf-token": csrf, origin: "http://localhost:13000", "content-type": "application/json" },
      data: JSON.stringify({ text: "x".repeat(1_100_000) }),
    });
    expect(big.status()).toBe(413);
  });

  await test.step("the phone layout at 375 px, and the app installs", async () => {
    await page.setViewportSize({ width: 375, height: 812 });
    for (const path of ["/", "/approvals", "/tasks", "/projects", "/connections", "/activity", "/settings"]) {
      await page.goto(path);
      await page.waitForLoadState("networkidle");
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(overflow, `${path} scrolls sideways`).toBeLessThanOrEqual(0);
      await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
    }
    await page.getByRole("button", { name: "More" }).click();
    await expect(page.getByRole("link", { name: "Connectors" })).toBeVisible();

    const manifest = await (await page.request.get("/manifest.webmanifest")).json();
    expect(manifest.display).toBe("standalone");
    await expect.poll(() => page.evaluate(async () => (await navigator.serviceWorker.getRegistrations()).length)).toBeGreaterThan(0);
  });
});

test.afterEach(async ({ page }: { page: Page }, info) => {
  if (info.status !== info.expectedStatus) {
    await page.screenshot({ path: info.outputPath("failure.png"), fullPage: true });
  }
});
