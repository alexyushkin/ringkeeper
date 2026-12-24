"use client";

import { useState } from "react";

import Link from "@/components/link";
import { Alert, Badge, Button, Card, Select, clock } from "@/components/ui";
import { api, useApi, useLive } from "@/lib/client/api";
import { clientHref, connectionHref, routineHref, taskHref } from "@/lib/client/routes";

/* The morning brief on Home: today across every client, in five sections. Built from what's
 * stored with no model; each line opens where it came from, and Done or Snooze hides it. */

type Where =
  | { kind: "approvals" }
  | { kind: "task"; id: string }
  | { kind: "routine"; id: string }
  | { kind: "client"; name: string }
  | { kind: "connection"; name: string; owner: string; shared: boolean }
  | { kind: "url"; url: string };

interface Line {
  key: string;
  client: string;
  client_name: string;
  title: string;
  why: string;
  project: string;
  at: string | null;
  link: Where;
  source: string;
  confirm: boolean; // a promise an agent found: due only once you confirm it
  guessed: boolean; // its date is the agent's guess
}

interface Brief {
  day: string;
  sections: { key: string; title: string; lines: Line[] }[];
  hidden: { done: number; snoozed: number };
  clients: { client: string; name: string }[];
  quiet: boolean;
}

const EMPTY: Record<string, string> = {
  waiting: "Nothing waits for you.",
  meetings: "No agent added a meeting for today.",
  replies: "No agent added a drafted reply.",
  promises: "No promise is due.",
  wrong: "Nothing went wrong in the last day.",
};

function href(link: Where): string {
  switch (link.kind) {
    case "approvals":
      return "/approvals";
    case "task":
      return taskHref(link.id);
    case "routine":
      return routineHref(link.id);
    case "client":
      return clientHref(link.name);
    case "connection":
      return connectionHref(link);
    case "url":
      return link.url;
  }
}

function Open({ link }: { link: Where }) {
  const className = "inline-flex min-h-11 items-center rounded-xl border border-line px-3 text-sm hover:bg-sunken";
  if (link.kind === "url") {
    return (
      <a href={link.url} target="_blank" rel="noopener noreferrer" className={className} title={link.url}>
        Open
      </a>
    );
  }
  return (
    <Link href={href(link)} className={className}>
      Open
    </Link>
  );
}

/** A day on this computer's calendar, as a date box wants it: 2026-12-24. */
function localDay(at: string): string {
  const day = new Date(at);
  return `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, "0")}-${String(day.getDate()).padStart(2, "0")}`;
}

/** A promise an agent found: you say it's real, and when it's due (the agent's date, or yours). */
function ConfirmPromise({ at, onConfirm }: { at: string | null; onConfirm: (due: string) => void }) {
  const [due, setDue] = useState(at ? localDay(at) : "");
  return (
    <span className="flex items-center gap-1">
      <input type="date" aria-label="Due" value={due} onChange={(event) => setDue(event.target.value)} className="min-h-11 rounded-xl border border-control bg-surface px-2 text-sm" />
      <Button onClick={() => onConfirm(due)} label={`Confirm, due ${due}`}>
        Confirm
      </Button>
    </span>
  );
}

/** When, as the section needs it: a meeting's time, a promise's day, or how long ago. */
function when(section: string, at: string | null): string {
  if (!at) return "";
  const moment = new Date(at);
  if (section === "meetings") return clock(at);
  if (section === "promises") return moment.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" });
  return moment.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

export function BriefCard({ client }: { client?: string }) {
  const [picked, setPicked] = useState("");
  const only = client || picked || undefined;
  const brief = useApi<Brief>("brief", { client: only });
  const [error, setError] = useState<string | null>(null);
  useLive((event) => {
    if (event.type === "task" || event.type === "approval") brief.reload();
  });
  const data = brief.data;
  if (!data || (data.quiet && !data.clients.length)) return null; // no client yet: nothing to brief

  async function confirm(key: string, due: string) {
    setError(null);
    try {
      await api(`brief/promises/${key.replace(/^item:/, "")}/confirm`, { method: "POST", json: due ? { due } : {} });
      brief.reload();
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem));
    }
  }

  async function mark(key: string, state: "done" | "snoozed") {
    setError(null);
    try {
      await api("brief/marks", { method: "POST", json: { key, state } });
      brief.reload();
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem));
    }
  }

  const hidden = data.hidden.done + data.hidden.snoozed;
  const day = new Date(`${data.day}T12:00:00`).toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" });
  return (
    <Card className="mt-4 space-y-4" anchor="brief">
      <div className="flex flex-wrap items-center gap-3">
        <h2 className="font-semibold">Today, {day}</h2>
        {!client && data.clients.length > 1 ? (
          <div className="ml-auto w-56">
            <Select label="Client" value={picked} onChange={setPicked} options={[["", "Every client"], ...data.clients.map((c): [string, string] => [c.client, c.name])]} />
          </div>
        ) : null}
      </div>
      {error ? <Alert>{error}</Alert> : null}
      {data.sections.map((section) => (
        <section key={section.key} aria-label={section.title}>
          <h3 className="mb-1 flex items-center gap-2 text-sm font-semibold text-muted">
            {section.title}
            {section.lines.length ? <Badge tone={section.key === "wrong" ? "bad" : section.key === "waiting" ? "warn" : "neutral"}>{section.lines.length}</Badge> : null}
          </h3>
          {section.lines.length ? (
            <ul className="divide-y divide-line">
              {section.lines.map((line) => (
                <li key={line.key} className="flex flex-wrap items-center gap-2 py-2 text-sm">
                  <div className="min-w-0 flex-1">
                    <p>
                      <span className="font-medium">{line.client_name}</span>
                      {line.project ? <span className="text-muted"> · {line.project}</span> : null}
                      {line.at ? <span className="text-muted"> · {when(section.key, line.at)}</span> : null}
                    </p>
                    <p className="break-words">{line.title}</p>
                    {line.why ? <p className="text-xs text-muted">{line.why}</p> : null}
                    {line.confirm || line.guessed ? (
                      <p className="mt-1 flex gap-1">
                        {line.confirm ? <Badge tone="warn">Needs your OK</Badge> : null}
                        {line.guessed ? <Badge>date guessed</Badge> : null}
                      </p>
                    ) : null}
                  </div>
                  <Open link={line.link} />
                  {line.confirm ? <ConfirmPromise at={line.at} onConfirm={(due) => void confirm(line.key, due)} /> : null}
                  <Button kind="ghost" onClick={() => void mark(line.key, "done")} label={`Done: ${line.title}`}>
                    Done
                  </Button>
                  <Button kind="ghost" onClick={() => void mark(line.key, "snoozed")} label={`Snooze until tomorrow: ${line.title}`}>
                    Snooze
                  </Button>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted">{EMPTY[section.key]}</p>
          )}
        </section>
      ))}
      <p className="text-xs text-muted">
        Meetings, replies and promises come from your clients&apos; own agents, with a link to where each came from.{" "}
        {hidden ? `${data.hidden.done} done and ${data.hidden.snoozed} snoozed today. ` : ""}
        <Link href="/help" className="hover:text-accent">
          Ask Help how the brief works
        </Link>
      </p>
    </Card>
  );
}
