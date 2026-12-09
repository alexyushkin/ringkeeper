// node --test: "Did it work?" asks once per service, and the email it opens.
import assert from "node:assert/strict";
import { test } from "node:test";

import { FEEDBACK_EMAIL, feedbackMailto, remember, shouldAsk } from "./feedback.ts";

function memory() {
  const kept = new Map();
  return { getItem: (k) => (kept.has(k) ? kept.get(k) : null), setItem: (k, v) => kept.set(k, v) };
}

function parse(mailto) {
  const u = new URL(mailto);
  return { to: u.pathname, subject: u.searchParams.get("subject"), body: u.searchParams.get("body") };
}

test("asks the first time for a service, and never again once it's answered", () => {
  const store = memory();
  assert.equal(shouldAsk("notion", store), true);
  for (const answer of ["worked", "problem", "skipped"]) {
    const each = memory();
    remember("notion", answer, each);
    assert.equal(shouldAsk("notion", each), false);
    assert.equal(shouldAsk("airtable", each), true); // another service's answer doesn't count
  }
  assert.equal(shouldAsk("", store), false);
  assert.equal(shouldAsk("notion", undefined), false);
  const off = { getItem: () => { throw new Error("off"); }, setItem: () => { throw new Error("off"); } };
  assert.equal(shouldAsk("notion", off), false);
  remember("notion", "worked", off); // doesn't throw
});

const base = {
  service: "Hootsuite",
  how: "signed in through its own server",
  status: "Couldn't reach Hootsuite for Acme Roofing. Sign in again for Acme Roofing.",
  clientName: "Acme Roofing",
  version: "0.1.0-beta.56",
  system: "Windows",
};

test("goes to the address given, says it worked, and leaves the client's name out", () => {
  const m = parse(feedbackMailto({ ...base, worked: true }));
  assert.equal(FEEDBACK_EMAIL, "alexey@yushkin.us");
  assert.equal(m.to, "alexey@yushkin.us");
  assert.equal(m.subject, "Ringkeeper: Hootsuite worked");
  assert.match(m.body, /Tool: Hootsuite\r\n/);
  assert.match(m.body, /Result: Worked/);
  assert.match(m.body, /Ringkeeper 0\.1\.0-beta\.56 on Windows/);
  assert.match(m.body, /Couldn't reach Hootsuite for \[client\]\. Sign in again for \[client\]\./);
  assert.doesNotMatch(m.body, /Acme/);
  assert.match(m.body, /Anything else \(optional\): /);
});

test("a problem report leaves room to say what happened", () => {
  const m = parse(feedbackMailto({ ...base, worked: false, status: "" }));
  assert.equal(m.subject, "Ringkeeper: a problem with Hootsuite");
  assert.match(m.body, /Result: Had a problem/);
  assert.match(m.body, /Test in Ringkeeper: not tested/);
  assert.match(m.body, /What happened: /);
  assert.match(m.body, /What you expected: /);
});
