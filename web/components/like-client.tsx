"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";

import { Alert, Badge, Button, Field } from "@/components/ui";
import { api, useApi } from "@/lib/client/api";
import { clientHref } from "@/lib/client/routes";

type ToAdd = { start: string; title: string; kind: string; added: boolean };
type Like = { like: string; tools: ToAdd[] };

/** New client like this: the same switches, and this client's tools listed to add for it. */
export function NewClientLikeThis({ slug, name, onMade }: { slug: string; name: string; onMade: () => void }) {
  const router = useRouter();
  const [typed, setTyped] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function make() {
    setError(null);
    setBusy(true);
    try {
      const made = await api<{ slug: string }>(`clients/${slug}/like-this`, { method: "POST", json: { name: typed.trim() } });
      onMade();
      router.push(`${clientHref(made.slug)}#connections`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="space-y-2">
      <p className="text-sm text-muted">
        Starts a new client set up the way {name} is: Look only and the AI apps setting are copied, and {name}&apos;s tools are listed to add. Each tool is added with the new client&apos;s own key or sign-in, never {name}&apos;s, and then gets {name}&apos;s settings for it: which actions wait for approval, which are off, whether a mailbox only drafts.
      </p>
      <Field label="The new client's name" value={typed} onChange={setTyped} placeholder="Brightside Bakery" />
      <Button onClick={() => void make()} disabled={busy || !typed.trim()}>
        Start {typed.trim() || "the new client"}
      </Button>
      {error ? <Alert>{error}</Alert> : null}
    </div>
  );
}

/** For a client made like another: that client's tools, each one Add away, until it's put away. */
export function ToolsToAdd({ slug, onAdd }: { slug: string; onAdd: (start: string) => void }) {
  const found = useApi<Like | null>(`clients/${slug}/to-add`);
  const [error, setError] = useState<string | null>(null);
  const like = found.data;
  if (!like) return null;
  const left = like.tools.filter((t) => !t.added).length;
  async function putAway() {
    setError(null);
    try {
      await api(`clients/${slug}/to-add`, { method: "DELETE" });
      found.reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }
  return (
    <div className="space-y-2 rounded-xl border border-line p-3">
      <h3 className="font-medium">Same tools as {like.like}</h3>
      <p className="text-sm text-muted">
        {left ? `${left} to add. Each one asks for this client's own key or sign-in, then gets ${like.like}'s settings for it.` : `All added, with ${like.like}'s settings.`}
      </p>
      <ul className="space-y-1">
        {like.tools.map((tool) => (
          <li key={tool.start} className="flex flex-wrap items-center gap-2">
            <span className="text-sm">{tool.title}</span>
            {tool.added ? (
              <Badge tone="good">Added</Badge>
            ) : (
              <Button kind="secondary" onClick={() => onAdd(tool.start)}>
                Add
              </Button>
            )}
          </li>
        ))}
      </ul>
      <Button kind="ghost" onClick={() => void putAway()}>
        {left ? "Done: I won't add the rest" : "Done"}
      </Button>
      {error ? <Alert>{error}</Alert> : null}
    </div>
  );
}
