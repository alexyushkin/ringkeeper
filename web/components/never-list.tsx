"use client";

import { useState } from "react";

import { Alert, Button, Details, TextArea } from "@/components/ui";
import { api } from "@/lib/client/api";

/** One line under a connection's name when it has a never list. */
export function neverNote(never: string[] | undefined): string | null {
  const list = never ?? [];
  if (!list.length) return null;
  const shown = list.slice(0, 3).join(", ");
  return `Never runs: ${shown}${list.length > 3 ? ` and ${list.length - 3} more` : ""}`;
}

/** Never run these: a connection's tools that never run, whatever a project's link allows,
 * whatever is approved, whatever a task or chat asks. Only changed here. */
export function NeverList({ name, never, onChange }: { name: string; never: string[]; onChange: () => void }) {
  const [text, setText] = useState(never.join("\n"));
  const [saved, setSaved] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const entries = text.split(/[\n,]/).map((e) => e.trim()).filter(Boolean);
  const same = entries.join("\n") === never.join("\n");

  async function save() {
    setError(null);
    setSaved(null);
    try {
      await api(`connections/${name}/never`, { method: "PUT", json: { never: entries } });
      setSaved(entries.length ? "Saved. These never run, whatever is approved." : "Saved. Nothing is on its never list now.");
      onChange();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <Details label={never.length ? `Never run these (${never.length})` : "Never run these"}>
      <div className="space-y-2">
        <p className="text-sm text-muted">
          What&apos;s here never runs, whatever a project&apos;s link allows, whatever is approved, and whatever a task or chat asks. Only you can change this list, here. One per line: a tool&apos;s
          name, or a pattern with one * (delete_* stops every tool whose name starts with delete_).
        </p>
        <TextArea label="Tools that never run" value={text} onChange={setText} rows={4} placeholder={"delete_*\ndrop_table"} />
        <Button disabled={same} onClick={() => void save()}>
          Save the never list
        </Button>
        {saved ? <Alert tone="good">{saved}</Alert> : null}
        {error ? <Alert>{error}</Alert> : null}
      </div>
    </Details>
  );
}
