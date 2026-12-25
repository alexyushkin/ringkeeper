"use client";

import { useEffect, useRef, useState } from "react";

import Link from "@/components/link";
import { Alert, Button, Select, TextArea } from "@/components/ui";
import { api, useApi } from "@/lib/client/api";
import { taskHref } from "@/lib/client/routes";

/* Editing an approval's text, and learning from it. The edited version is a new approval: it
 * goes through every check again and waits for Approve like any other. After it, "Remember
 * this for next time?" keeps a rule (only when you save it), and Try it runs the routine on
 * up to 5 past cases as dry runs, with the cost first. */

export interface Editable {
  path: string;
  value: string;
}

/** "arguments.body" as people say it: Body. */
function labelOf(path: string): string {
  const last = path.split(".").pop() ?? path;
  const words = last.replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** `onOpen` hears when the editor opens and closes: while it's open, nothing may approve this
 * one, since that would send the text as it was and drop what's typed here. */
export function EditText({ id, fields, onEdited, onOpen }: { id: string; fields: Editable[]; onEdited: () => void; onOpen: (open: boolean) => void }) {
  const original = () => Object.fromEntries(fields.map((f) => [f.path, f.value]));
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState<Record<string, string>>(original);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const tell = useRef(onOpen);
  tell.current = onOpen;
  useEffect(() => {
    if (!open) return;
    tell.current(true);
    return () => tell.current(false); // closed, or the card went away
  }, [open]);
  if (!fields.length) return null;
  if (!open) {
    return (
      <Button kind="ghost" onClick={() => setOpen(true)}>
        Edit text
      </Button>
    );
  }
  const changed = Object.fromEntries(fields.filter((f) => values[f.path] !== f.value).map((f) => [f.path, values[f.path] ?? ""]));

  function cancel() {
    setValues(original());
    setError(null);
    setOpen(false);
  }

  async function save() {
    setBusy(true);
    setError(null);
    try {
      await api(`decisions/${id}/edit`, { json: { fields: changed } });
      onEdited();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div data-edit className="w-full space-y-2 rounded-md border border-line p-3">
      {fields.map((field) => (
        <TextArea key={field.path} label={labelOf(field.path)} value={values[field.path] ?? ""} onChange={(v) => setValues((all) => ({ ...all, [field.path]: v }))} rows={field.value.length > 200 ? 8 : 3} />
      ))}
      <p className="text-xs text-muted">Only the words change. Who it goes to and what it acts on stay as they are. Saving checks it again, as if the agent had asked, and it waits for your Approve.</p>
      {error ? <Alert>{error}</Alert> : null}
      <div className="flex gap-2">
        <Button kind="primary" busy={busy} disabled={!Object.keys(changed).length} onClick={() => void save()}>
          Save
        </Button>
        <Button kind="ghost" disabled={busy} onClick={cancel}>
          Cancel
        </Button>
      </div>
    </div>
  );
}

interface TryIt {
  available: boolean;
  why?: string;
  routine?: string;
  cases?: { run_id: string; when: string; what: string }[];
  each_usd?: number | null;
  estimate_usd?: number | null;
}

const dollars = (n: number) => `$${n.toFixed(2)}`;

/** On an approval you edited: keep a rule for next time, then try it on past cases. */
export function LearnFromEdit({ id, agent }: { id: string; agent: string | null }) {
  const seen = `ringkeeper.learned.${id}`;
  const [hidden, setHidden] = useState(() => typeof window !== "undefined" && window.sessionStorage.getItem(seen) === "1");
  const [note, setNote] = useState("");
  const [scope, setScope] = useState(agent ? "agent" : "project");
  const [kept, setKept] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [started, setStarted] = useState<{ task_id: string | null; skipped: string | null }[] | null>(null);
  const tryIt = useApi<TryIt>(kept ? `decisions/${id}/try-it` : null);
  if (hidden) return null;

  function dismiss() {
    window.sessionStorage.setItem(seen, "1");
    setHidden(true);
  }

  async function save() {
    setBusy(true);
    setError(null);
    try {
      const saved = await api<{ where: string }>(`decisions/${id}/remember`, { json: { note, scope } });
      setKept(saved.where);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function run(cases: string[]) {
    setBusy(true);
    setError(null);
    try {
      const answer = await api<{ started: { task_id: string | null; skipped: string | null }[] }>(`decisions/${id}/try-it`, { json: { cases } });
      setStarted(answer.started);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  const scopes: [string, string][] = [...(agent ? ([["agent", `The ${agent} agent`]] as [string, string][]) : []), ["project", "This project"], ["mine", "My memory (every client; it can't name one)"]];
  const found = tryIt.data;
  return (
    <div data-learn className="space-y-2 rounded-md border border-line bg-sunken p-3">
      {kept ? (
        <>
          <p className="text-sm">Kept in {kept}. The next run reads it.</p>
          {found && !found.available ? <p className="text-xs text-muted">{found.why}</p> : null}
          {found?.available && found.cases ? (
            started ? (
              <ul className="space-y-1 text-sm">
                {started.map((one, n) => (
                  <li key={n}>{one.task_id ? <Link href={taskHref(one.task_id)} className="text-accent">Dry run {n + 1} ›</Link> : `Skipped: ${one.skipped}`}</li>
                ))}
              </ul>
            ) : (
              <div className="space-y-1 text-sm">
                <p>
                  Try it: run {found.routine} again on its last {found.cases.length} case{found.cases.length === 1 ? "" : "s"}, as dry runs. Nothing is sent or changed.{" "}
                  {found.estimate_usd != null ? `About ${dollars(found.estimate_usd)} in all (${dollars(found.each_usd ?? 0)} each, from what they cost before).` : "No past cost to go by."}
                </p>
                <Button busy={busy} onClick={() => void run(found.cases?.map((c) => c.run_id) ?? [])}>
                  Try it on {found.cases.length}
                </Button>
              </div>
            )
          ) : null}
          {error ? <Alert>{error}</Alert> : null}
          <Button kind="ghost" onClick={dismiss}>
            Close
          </Button>
        </>
      ) : (
        <>
          <TextArea label="Remember this for next time?" value={note} onChange={setNote} rows={2} placeholder="Shorter replies, and sign them Dana" hint="Saved only when you press Save. Leave it empty if this was a one-off." />
          <Select label="For" value={scope} onChange={setScope} options={scopes} />
          {error ? <Alert>{error}</Alert> : null}
          <div className="flex gap-2">
            <Button kind="primary" busy={busy} disabled={!note.trim()} onClick={() => void save()}>
              Save
            </Button>
            <Button kind="ghost" onClick={dismiss}>
              Not now
            </Button>
          </div>
        </>
      )}
    </div>
  );
}
