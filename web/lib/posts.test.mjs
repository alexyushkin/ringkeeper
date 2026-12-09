// node --test: one post going to several accounts is approved together.
import assert from "node:assert/strict";
import { test } from "node:test";

import { isPost, postGroups, toType } from "./approvals.ts";

const at = (minute) => new Date(Date.UTC(2026, 11, 9, 12, minute)).toISOString();
const post = (id, operation, extra = {}) => ({ id, kind: "approve", client: "acme", task_id: null, instance: `acme-${id}`, args: { operation, body: {} }, created_at: at(0), payload: {}, ...extra });

test("only a post on a social account counts", () => {
  assert.equal(isPost(post("a", "bluesky.create_post")), true);
  assert.equal(isPost(post("b", "instagram.publish_post")), true);
  assert.equal(isPost(post("c", "facebook.delete_post")), false);
  assert.equal(isPost(post("d", "airtable.create_record")), false);
  assert.equal(isPost({ ...post("e", "bluesky.create_post"), kind: "question" }), false);
  // One that needs its name typed is still a post: the group asks for each name.
  const typed = { ...post("f", "bluesky.create_post"), payload: { destructive: "publishes it for everyone to see" } };
  assert.equal(isPost(typed), true);
  assert.deepEqual(toType([typed, post("g", "facebook.create_post")]).map((d) => d.id), ["f"]);
});

test("posts from one task, or asked for together, are one group", () => {
  const groups = postGroups([
    post("bsky", "bluesky.create_post", { created_at: at(0) }),
    post("fb", "facebook.create_post", { created_at: at(1) }),
    post("ig", "instagram.publish_post", { created_at: at(3) }),
    post("later", "threads.publish_post", { created_at: at(20) }), // long after: on its own
    post("other", "bluesky.create_post", { client: "brightside", created_at: at(1) }), // another client
    post("t1", "bluesky.create_post", { task_id: "task-1", created_at: at(30) }),
    post("t2", "facebook.create_post", { task_id: "task-1", created_at: at(50) }), // same task, any time
    post("t3", "threads.publish_post", { task_id: "task-2", created_at: at(31) }),
  ]);
  assert.deepEqual([...groups.entries()].map(([first, g]) => [first, g.map((d) => d.id)]), [
    ["bsky", ["bsky", "fb", "ig"]],
    ["t1", ["t1", "t2"]],
  ]);
});

test("a single post isn't a group", () => {
  assert.equal(postGroups([post("a", "bluesky.create_post")]).size, 0);
});
