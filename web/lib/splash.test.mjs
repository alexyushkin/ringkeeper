// node --test: what the desktop window says while Ringkeeper starts (shell/ui/splash.js).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const code = readFileSync(new URL("../../shell/ui/splash.js", import.meta.url), "utf8");

/** The splash page, with a clock the test moves. */
function open(hash) {
  const made = {};
  const element = (id) => (made[id] ??= { addEventListener: () => undefined });
  const timers = new Map();
  let next = 1;
  let changed = () => undefined;
  const location = { hash };
  vm.runInNewContext(code, {
    document: { getElementById: element },
    location,
    window: { addEventListener: (_, listener) => (changed = listener) },
    setTimeout: (run, after) => (timers.set(next, { run, after }), next++),
    clearTimeout: (id) => timers.delete(id),
  });
  return {
    title: () => made.title.textContent,
    detail: () => made.detail.textContent,
    retry: () => !made.retry.hidden,
    go: (to) => ((location.hash = to), changed()),
    wait: (ms) => [...timers].forEach(([id, t]) => t.after <= ms && (timers.delete(id), t.run())),
  };
}

test("a start that takes a while says so, and doesn't ask to try again", () => {
  const page = open("#starting");
  assert.equal(page.detail(), "This takes a few seconds.");
  page.wait(5_000);
  assert.equal(page.detail(), "This takes a few seconds.");
  page.wait(20_000);
  assert.match(page.detail(), /longer than usual/);
  assert.equal(page.title(), "Starting Ringkeeper…");
  assert.equal(page.retry(), false);
});

test("giving up says why and offers Try again, and a late timer doesn't change it", () => {
  const page = open("#starting");
  page.go("#slow");
  page.wait(60_000);
  assert.match(page.title(), /couldn't start in time/);
  assert.match(page.detail(), /after 10 minutes.*logs\\backend\.log/);
  assert.equal(page.retry(), true);
  page.go("#failed");
  assert.match(page.detail(), /keeps stopping/);
  page.go("#starting"); // Try again: from the beginning
  assert.equal(page.detail(), "This takes a few seconds.");
  assert.equal(page.retry(), false);
});

test("an unknown state is a start", () => {
  assert.equal(open("").title(), "Starting Ringkeeper…");
  assert.equal(open("#toString").title(), "Starting Ringkeeper…");
});
