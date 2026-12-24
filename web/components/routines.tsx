"use client";

import { Recipes } from "@/components/recipes";
import Link from "@/components/link";
import { useState } from "react";

import { AGENTS_AND_ROUTINES, ProjectAgentForm, ProjectPicker, type AgentData } from "@/components/agents";
import { Alert, Badge, Button, ConfirmButton, Empty, Field, Loading, Select, StatusBadge, TextArea, Toggle, timeAgo } from "@/components/ui";
import { api, useApi } from "@/lib/client/api";
import { routineHref } from "@/lib/client/routes";
import { place, projectName, useScope } from "@/lib/client/scope";

export interface RoutineData {
  id: string;
  project: string;
  client: string;
  agent: string;
  name: string;
  prompt: string;
  trigger: "schedule" | "event" | "manual";
  when: string;
  schedule: Schedule | null;
  event: EventSpec | null;
  budget_usd: number | null;
  max_steps: number;
  max_minutes: number;
  max_runs_per_day: number;
  max_runs_per_hour?: number | null;
  notify: "app" | "channels" | "none";
  catch_up: boolean;
  paused: boolean;
  project_paused: boolean;
  next_run_at: string | null;
  hook_path: string | null;
  hook_url: string | null;
  pushed_path?: string | null;
  trigger_numbers?: TriggerNumbers | null;
  last_run_at: string | null;
  last_status: string | null;
  results?: RoutineResults | null;
}

/** The last 30 days: what became of what it asked you to approve, its runs and their cost. */
export interface RoutineResults {
  accepted: number;
  edited: number;
  denied: number;
  ignored: number;
  total: number;
  runs: number;
  cost_usd: number | null;
  days: number;
  review: boolean;
  accepted_share: number | null;
}

interface EventSpec {
  source: string;
  connection?: string;
  base?: string;
  table?: string;
  query?: string;
  workflow?: string; // n8n
  project?: string; // Vercel
  repo?: string; // GitHub
  watch?: "checks" | "issues";
  branch?: string;
  url?: string; // website
  channel?: string; // Slack
  filters?: Filters;
  allow_self?: boolean;
  every_minutes?: number;
  hours?: WorkingHours;
}

/** When a trigger may run on what happens (services.triggers.hours). */
export interface WorkingHours {
  days: string[];
  start: string;
  end: string;
  tz?: string;
  outside: "later" | "skip";
}

const EVERY_MINUTES = [1, 2, 5, 10, 15, 30, 60];

/** A trigger's plain conditions (services.triggers.filters): every one set must pass. */
export interface Filters {
  sender?: string;
  subject?: string;
  keyword?: string;
  amount_over?: number;
  channel?: string;
  event_type?: string;
}

export interface TriggerNumbers {
  fired_at: string | null;
  event_runs: number;
  looked_at: string | null;
  error: string | null;
  hours?: string | null;
  opens_at?: string | null;
}

interface Schedule {
  every: "day" | "weekdays" | "week" | "month" | "hours";
  time?: string;
  days?: string[];
  day?: number;
  hours?: number;
  tz?: string;
}

type Template = Partial<RoutineData> & { name: string; prompt: string; trigger: RoutineData["trigger"] };

/** Sources that are looked at (and so can be filtered); a webhook or a folder runs on each call or file. */
const WATCHED = ["gmail", "calendar", "stripe", "slack", "airtable", "n8n", "vercel", "github"];

const DAYS: [string, string][] = [["mon", "Mon"], ["tue", "Tue"], ["wed", "Wed"], ["thu", "Thu"], ["fri", "Fri"], ["sat", "Sat"], ["sun", "Sun"]];
const TEMPLATE_HELP: Record<string, string> = {
  "fix-it": "When an n8n run, a deploy or a check fails, or a site goes down: why, and a fix to approve.",
  "daily-digest": "Weekday mornings: what changed and what needs you.",
  "lead-follow-up": "When a lead comes in: a follow-up email, as a draft.",
  "client-replied": "When a client emails: a reply, as a draft for you to check.",
  "meeting-soon": "An hour or two before a meeting with someone from outside: what to know, in your brief.",
  "invoice-paid": "When a Stripe invoice is paid: a thank-you, as a draft.",
  "payment-failed": "When a Stripe payment fails: who, how much and what to do, on your phone.",
  "weekly-report": "Friday afternoons: the week, for the client.",
  "data-sync-check": "Every morning: do the connected systems agree?",
};

export function browserZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

/** Routines, one row each: when it runs, its last run, the next one, on or paused,
 * Run now. `project`: only that project's. */
export function RoutineList({ project, client }: { project?: string; client?: string }) {
  const list = useApi<RoutineData[]>("routines", project ? { project } : client ? { client } : undefined);
  if (list.error) return <Alert>{list.error}</Alert>;
  if (!list.data) return null;
  if (!list.data.length) return <Empty>No routines yet. {AGENTS_AND_ROUTINES} Add one with New routine.</Empty>;
  return (
    <ul className="space-y-2">
      {list.data.map((routine) => (
        <li key={routine.id}>
          <RoutineRow routine={routine} showProject={!project} onChange={list.reload} />
        </li>
      ))}
    </ul>
  );
}

function RoutineRow({ routine, showProject, onChange }: { routine: RoutineData; showProject: boolean; onChange: () => void }) {
  const [error, setError] = useState<string | null>(null);
  async function act(path: string, json: unknown) {
    setError(null);
    try {
      await api(`routines/${routine.id}/${path}`, { json });
      onChange();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }
  return (
    <div className="rounded-xl border border-line bg-surface p-3">
      <div className="flex flex-wrap items-center gap-2">
        <Link href={routineHref(routine.id)} className="font-medium text-accent">
          {routine.name}
        </Link>
        {showProject ? <span className="text-xs text-muted">{place(routine.client, routine.project)}</span> : null}
        <span className="text-xs text-muted">· {routine.agent}</span>
        {routine.paused ? <Badge>paused</Badge> : routine.project_paused ? <Badge tone="warn">project paused</Badge> : <Badge tone="good">on</Badge>}
        {routine.results?.review ? <Badge tone="warn">worth a look</Badge> : null}
        <span className="ml-auto text-xs text-muted">{routine.when}</span>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-3 text-xs text-muted">
        <span>
          Last run: {routine.last_run_at ? timeAgo(routine.last_run_at) : "never"}
          {routine.last_status ? ` (${routine.last_status})` : ""}
        </span>
        {!routine.paused && routine.next_run_at ? <span>Next: {new Date(routine.next_run_at).toLocaleString()}</span> : null}
        <span className="ml-auto flex gap-2">
          <Button kind="ghost" onClick={() => act("run", { test: routine.paused })}>
            {routine.paused ? "Test run" : "Run now"}
          </Button>
          <Button kind="ghost" onClick={() => act("paused", { paused: !routine.paused })}>
            {routine.paused ? "Turn on" : "Pause"}
          </Button>
        </span>
      </div>
      {error ? <Alert>{error}</Alert> : null}
    </div>
  );
}

/** A new routine: start from a template (or blank), then the form. */
export function NewRoutine({ project, agents, onCreated }: { project: string; agents: AgentData[]; onCreated: (id: string) => void }) {
  const templates = useApi<Record<string, Template>>("routine-templates");
  const [start, setStart] = useState<Template | null>(null);
  const added = (routine: string | null) => routine && onCreated(routine);
  // No agent yet: make one right here, then the routine; or add a recipe, which brings one.
  if (!agents.length) {
    return (
      <div className="space-y-4">
        <RoutineFor project={project} onCreated={onCreated} />
        <Recipes project={project} onAdded={added} />
      </div>
    );
  }
  if (!start) {
    return (
      <div className="space-y-2">
        <p className="text-sm font-medium">When this happens, run this routine</p>
        <div className="grid gap-2 sm:grid-cols-2">
          {Object.entries(templates.data ?? {})
            .filter(([, template]) => template.trigger === "event")
            .map(([key, template]) => (
              <TemplateTile key={key} template={template} help={TEMPLATE_HELP[key]} onPick={setStart} />
            ))}
        </div>
        <p className="pt-2 text-sm font-medium">On a schedule, or your own</p>
        <div className="grid gap-2 sm:grid-cols-2">
          {Object.entries(templates.data ?? {})
            .filter(([, template]) => template.trigger !== "event")
            .map(([key, template]) => (
              <TemplateTile key={key} template={template} help={TEMPLATE_HELP[key]} onPick={setStart} />
            ))}
          <button type="button" onClick={() => setStart({ name: "", prompt: "", trigger: "manual" })} className="rounded-xl border border-dashed border-line p-3 text-left hover:border-accent">
            <span className="block font-medium">Blank</span>
            <span className="mt-1 block text-sm text-muted">Your own instructions and timing.</span>
          </button>
        </div>
        <div className="pt-2">
          <Recipes project={project} onAdded={added} />
        </div>
      </div>
    );
  }
  return <RoutineForm project={project} agents={agents} start={start} onSaved={onCreated} onCancel={() => setStart(null)} />;
}

/** These hours on many routines at once: the project's, or every one that starts when
 * something happens. Each keeps its place and what's waiting for its hours. */
function HoursForAll({ project, hours }: { project: string; hours: WorkingHours }) {
  const [done, setDone] = useState<string | null>(null);
  async function apply(where: string | null) {
    const result = await api<{ changed: number }>("routine-hours", { method: "PUT", json: { hours, project: where, tz: hours.tz ?? browserZone() } });
    setDone(`Set on ${result.changed} ${result.changed === 1 ? "routine" : "routines"}${where ? ` in ${projectName(where)}` : ""}. This one takes them when you save it.`);
  }
  return (
    <div className="flex flex-wrap items-center gap-2 text-sm">
      <ConfirmButton kind="secondary" question={`Use these hours on every routine in ${projectName(project)} that starts when something happens?`} confirm="Use them" onConfirm={() => apply(project)}>
        Use for {projectName(project)}&apos;s routines
      </ConfirmButton>
      <ConfirmButton kind="secondary" question="Use these hours on every routine, for every client, that starts when something happens?" confirm="Use them everywhere" onConfirm={() => apply(null)}>
        Use for every routine
      </ConfirmButton>
      {done ? <span className="text-muted">{done}</span> : null}
    </div>
  );
}

function TemplateTile({ template, help, onPick }: { template: Template; help?: string; onPick: (t: Template) => void }) {
  return (
    <button type="button" onClick={() => onPick(template)} className="rounded-xl border border-line bg-surface p-3 text-left hover:border-accent">
      <span className="block font-medium">{template.name}</span>
      <span className="mt-1 block text-sm text-muted">{help ?? ""}</span>
    </button>
  );
}

/** New routine from the Routines page: the project, then its agent (making one there
 * if it has none), then the routine. */
export function NewRoutineAnywhere({ onCreated, onCancel }: { onCreated: (id: string) => void; onCancel: () => void }) {
  const scope = useScope();
  const [project, setProject] = useState(scope.project);
  return (
    <div className="space-y-3 rounded-xl border border-line p-3">
      <ProjectPicker value={project} onChange={setProject} hint="A routine runs one of the project's agents." />
      {project ? <RoutineFor key={project} project={project} onCreated={onCreated} /> : null}
      <Button kind="ghost" onClick={onCancel}>
        Cancel
      </Button>
    </div>
  );
}

function RoutineFor({ project, onCreated }: { project: string; onCreated: (id: string) => void }) {
  const agents = useApi<AgentData[]>(`projects/${project}/agents`);
  const [making, setMaking] = useState(false);
  if (agents.error) return <Alert>{agents.error}</Alert>;
  if (!agents.data) return <Loading />;
  if (agents.data.length) return <NewRoutine project={project} agents={agents.data} onCreated={onCreated} />;
  if (making) {
    return (
      <div className="space-y-2">
        <p className="text-sm font-medium">New agent for {projectName(project)}</p>
        <ProjectAgentForm
          project={project}
          onSaved={() => {
            setMaking(false);
            agents.reload();
          }}
          onCancel={() => setMaking(false)}
        />
      </div>
    );
  }
  return (
    <div className="space-y-2">
      <p className="text-sm text-muted">
        {projectName(project)} has no agents yet. {AGENTS_AND_ROUTINES}
      </p>
      <Button kind="primary" onClick={() => setMaking(true)}>
        Create an agent
      </Button>
      <div className="pt-2">
        <Recipes project={project} onAdded={(routine) => routine && onCreated(routine)} />
      </div>
    </div>
  );
}

/** A routine's settings: agent, prompt, when it runs, its limits, how you hear of it. */
export function RoutineForm({ project, agents, start, existing, onSaved, onCancel }: { project: string; agents: AgentData[]; start?: Template; existing?: RoutineData; onSaved: (id: string) => void; onCancel?: () => void }) {
  const base = existing ?? start;
  const [name, setName] = useState(base?.name ?? "");
  const [agent, setAgent] = useState(existing?.agent ?? agents[0]?.name ?? "");
  const [prompt, setPrompt] = useState(base?.prompt ?? "");
  const [trigger, setTrigger] = useState<RoutineData["trigger"]>(base?.trigger ?? "manual");
  const [schedule, setSchedule] = useState<Schedule>(base?.schedule ?? { every: "weekdays", time: "08:00" });
  const [source, setSource] = useState(base?.event?.source ?? "webhook");
  const setHours = (changes: Partial<WorkingHours>) =>
    setWatch((w) => (w.hours ? { ...w, hours: { ...w.hours, ...changes } } : w));
  const setFilter = (key: keyof Filters, value: string | number | undefined) =>
    setWatch((w) => ({ ...w, filters: { ...w.filters, [key]: value === "" ? undefined : value } }));
  const [watch, setWatch] = useState<EventSpec>(base?.event ?? { source: "webhook" });
  const detail = useApi<{ instances: { name: string; type: string; vendor?: string | null }[] }>(`projects/${project}`);
  const ofType = (type: string, vendor?: string) => (detail.data?.instances ?? []).filter((i) => i.type === type && (vendor === undefined || i.vendor === vendor)).map((i): [string, string] => [i.name, i.name]);
  const [steps, setSteps] = useState(String(existing?.max_steps ?? 40));
  const [minutes, setMinutes] = useState(String(existing?.max_minutes ?? 15));
  const [perDay, setPerDay] = useState(String(base?.max_runs_per_day ?? 10));
  const [perHour, setPerHour] = useState(base?.max_runs_per_hour ? String(base.max_runs_per_hour) : "");
  const [budget, setBudget] = useState(existing?.budget_usd ? String(existing.budget_usd) : "");
  const [notify, setNotify] = useState<RoutineData["notify"]>(base?.notify ?? "app");
  const [catchUp, setCatchUp] = useState(existing?.catch_up ?? true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save() {
    setBusy(true);
    setError(null);
    const json = {
      name: name.trim(), agent, prompt, trigger,
      schedule: trigger === "schedule" ? schedule : null,
      event: trigger === "event" ? { ...watch, source, ...(source === "github" ? { watch: watch.watch ?? "checks" } : {}) } : null,
      max_steps: Number(steps), max_minutes: Number(minutes), max_runs_per_day: Number(perDay),
      max_runs_per_hour: trigger === "event" && perHour.trim() ? Number(perHour) : null,
      budget_usd: budget.trim() ? Number(budget) : null, notify, catch_up: catchUp, tz: browserZone(),
    };
    try {
      const saved = await (existing ? api<RoutineData>(`routines/${existing.id}`, { method: "PUT", json }) : api<RoutineData>(`projects/${project}/routines`, { json }));
      onSaved(saved.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }
  const set = (changes: Partial<Schedule>) => setSchedule((now) => ({ ...now, ...changes }));

  return (
    <div className="space-y-3">
      <Field label="Name" value={name} onChange={setName} placeholder="Morning digest" required />
      <Select label="Agent" value={agent} onChange={setAgent} options={agents.map((a): [string, string] => [a.name, a.name])} hint="It works with its own connections and instructions." />
      <TextArea label="What it should do" value={prompt} onChange={setPrompt} rows={4} hint="Fill-ins: {{today}}, {{now}}, {{project}}, and for events {{event}} or one field, like {{event.email}}." />
      <Select
        label="When it runs"
        value={trigger}
        onChange={(v) => setTrigger(v as RoutineData["trigger"])}
        options={[
          ["schedule", "On a schedule"],
          ["event", "When something happens"],
          ["manual", "Only when I run it"],
        ]}
      />
      {trigger === "schedule" ? (
        <div className="space-y-2 rounded-xl bg-sunken p-3">
          <Select
            label="Every"
            value={schedule.every}
            onChange={(v) => set({ every: v as Schedule["every"] })}
            options={[
              ["day", "Day"],
              ["weekdays", "Weekday (Mon–Fri)"],
              ["week", "Week, on chosen days"],
              ["month", "Month, on a day"],
              ["hours", "Few hours"],
            ]}
          />
          {schedule.every === "hours" ? (
            <Select label="How often" value={String(schedule.hours ?? 4)} onChange={(v) => set({ hours: Number(v) })} options={[1, 2, 3, 4, 6, 8, 12].map((h): [string, string] => [String(h), h === 1 ? "Every hour" : `Every ${h} hours`])} />
          ) : (
            <Field label="At" type="time" value={schedule.time ?? "08:00"} onChange={(v) => set({ time: v })} hint={`Your time (${browserZone()}).`} />
          )}
          {schedule.every === "week" ? (
            <fieldset className="flex flex-wrap gap-3">
              <legend className="mb-1 text-sm font-medium">On</legend>
              {DAYS.map(([key, label]) => (
                <label key={key} className="flex items-center gap-1 text-sm">
                  <input type="checkbox" checked={(schedule.days ?? []).includes(key)} onChange={(e) => set({ days: e.target.checked ? [...(schedule.days ?? []), key] : (schedule.days ?? []).filter((d) => d !== key) })} className="size-4 accent-[var(--color-accent)]" />
                  {label}
                </label>
              ))}
            </fieldset>
          ) : null}
          {schedule.every === "month" ? <Field label="Day of the month" type="number" value={String(schedule.day ?? 1)} onChange={(v) => set({ day: Number(v) })} hint="29–31: the month's last day when it's shorter." /> : null}
          <Toggle label="Catch up after sleep" checked={catchUp} onChange={setCatchUp} hint="If the computer was asleep, run once when it wakes (not once per missed time), and say so." />
        </div>
      ) : null}
      {trigger === "event" ? (
        <div className="space-y-2 rounded-xl bg-sunken p-3">
          <Select
            label="What happens"
            value={source}
            onChange={setSource}
            options={[
              ["webhook", "Another app on this computer calls its address (n8n, for example)"],
              ["folder", "A file is added to the project's folder"],
              ["airtable", "A record is added to an Airtable table"],
              ["gmail", "A matching email arrives (Google account)"],
              ["calendar", "A meeting with people from outside is coming up (Google account)"],
              ["stripe", "Something happens in Stripe (an invoice is paid, a payment fails)"],
              ["slack", "Someone posts in a Slack channel"],
              ["n8n", "An n8n workflow run fails"],
              ["vercel", "A Vercel deploy fails"],
              ["github", "A GitHub check fails, or an issue is opened"],
              ["website", "A website stops answering"],
            ]}
          />
          {source === "airtable" ? (
            <>
              <Select label="Airtable connection" value={watch.connection ?? ""} onChange={(v) => setWatch((w) => ({ ...w, connection: v }))} options={[["", "Choose…"], ...ofType("airtable")]} />
              <Field label="Base ID" value={watch.base ?? ""} onChange={(v) => setWatch((w) => ({ ...w, base: v.trim() }))} placeholder="app…" />
              <Field label="Table" value={watch.table ?? ""} onChange={(v) => setWatch((w) => ({ ...w, table: v }))} placeholder="Leads" />
            </>
          ) : null}
          {source === "gmail" ? (
            <>
              <Select label="Google account" value={watch.connection ?? ""} onChange={(v) => setWatch((w) => ({ ...w, connection: v }))} options={[["", "Choose…"], ...ofType("google")]} />
              <Field label="Which emails (Gmail search)" value={watch.query ?? ""} onChange={(v) => setWatch((w) => ({ ...w, query: v }))} placeholder="from:@acme.example subject:quote" />
            </>
          ) : null}
          {source === "calendar" ? (
            <>
              <Select label="Google account" value={watch.connection ?? ""} onChange={(v) => setWatch((w) => ({ ...w, connection: v }))} options={[["", "Choose…"], ...ofType("google")]} />
              <p className="text-xs text-muted">Looks once an hour at the next two hours of the primary calendar, so each meeting starts one run, one to two hours ahead. Internal meetings, blocks, all-day events and declined ones are left out. Each look is one of Google&apos;s daily requests.</p>
            </>
          ) : null}
          {source === "stripe" ? (
            <>
              <Select label="Stripe events connection" value={watch.connection ?? ""} onChange={(v) => setWatch((w) => ({ ...w, connection: v }))} options={[["", "Choose…"], ...ofType("vendor", "stripe_events")]} />
              <Field label="Which events (optional)" value={watch.filters?.event_type ?? ""} onChange={(v) => setWatch((w) => ({ ...w, filters: { ...w.filters, event_type: v.trim() || undefined } }))} placeholder="invoice.paid, charge.*" hint="Stripe's names for them; empty is every event." />
              <p className="text-xs text-muted">
                It reads with a restricted key that can only read events, made in Stripe under Developers, then API keys:{" "}
                <a className="underline" href="https://dashboard.stripe.com/apikeys/create" target="_blank" rel="noreferrer">
                  create a restricted key
                </a>
                , set Events to Read and nothing else, then add it under Connections as Stripe events.
              </p>
            </>
          ) : null}
          {source === "slack" ? (
            <>
              <Select label="Slack connection" value={watch.connection ?? ""} onChange={(v) => setWatch((w) => ({ ...w, connection: v }))} options={[["", "Choose…"], ...ofType("vendor", "slack")]} />
              <Field label="Channel" value={watch.channel ?? ""} onChange={(v) => setWatch((w) => ({ ...w, channel: v.trim() }))} placeholder="#support" />
              <Alert tone="warn">
                Invite the app to the channel first: in Slack, open the channel and type <b>/invite @Ringkeeper</b>. It reads only channels it&apos;s in, and it can&apos;t post.
              </Alert>
            </>
          ) : null}
          {source === "n8n" ? (
            <>
              <Select label="n8n connection" value={watch.connection ?? ""} onChange={(v) => setWatch((w) => ({ ...w, connection: v }))} options={[["", "Choose…"], ...ofType("n8n")]} />
              <Field label="Only this workflow (ID, optional)" value={watch.workflow ?? ""} onChange={(v) => setWatch((w) => ({ ...w, workflow: v.trim() || undefined }))} placeholder="All workflows" />
            </>
          ) : null}
          {source === "vercel" ? (
            <>
              <Select label="Vercel connection" value={watch.connection ?? ""} onChange={(v) => setWatch((w) => ({ ...w, connection: v }))} options={[["", "Choose…"], ...ofType("vercel")]} />
              <Field label="Vercel project (name or ID)" value={watch.project ?? ""} onChange={(v) => setWatch((w) => ({ ...w, project: v.trim() }))} placeholder="acme-site" />
            </>
          ) : null}
          {source === "github" ? (
            <>
              <Select label="GitHub connection" value={watch.connection ?? ""} onChange={(v) => setWatch((w) => ({ ...w, connection: v }))} options={[["", "Choose…"], ...ofType("github")]} />
              <Field label="Repository" value={watch.repo ?? ""} onChange={(v) => setWatch((w) => ({ ...w, repo: v.trim() }))} placeholder="owner/name" />
              <Select
                label="Watch for"
                value={watch.watch ?? "checks"}
                onChange={(v) => setWatch((w) => ({ ...w, watch: v as EventSpec["watch"] }))}
                options={[
                  ["checks", "A check that fails on a branch's latest commit"],
                  ["issues", "A new issue"],
                ]}
              />
              {(watch.watch ?? "checks") === "checks" ? <Field label="Branch (optional)" value={watch.branch ?? ""} onChange={(v) => setWatch((w) => ({ ...w, branch: v.trim() || undefined }))} placeholder="The default branch" /> : null}
            </>
          ) : null}
          {source === "website" ? <Field label="Website address" value={watch.url ?? ""} onChange={(v) => setWatch((w) => ({ ...w, url: v.trim() }))} placeholder="https://acme.example" /> : null}
          <div className="space-y-2 border-t border-line pt-2">
              {WATCHED.includes(source) ? (
                <Select
                  label="Check every"
                  value={String(watch.every_minutes ?? (source === "calendar" ? 60 : 2))}
                  onChange={(v) => setWatch((w) => ({ ...w, every_minutes: Number(v) === (source === "calendar" ? 60 : 2) ? undefined : Number(v) }))}
                  options={EVERY_MINUTES.map((m): [string, string] => [String(m), m === 1 ? "minute" : m === 60 ? "hour" : `${m} minutes`])}
                />
              ) : null}
              <Toggle
                label="Only during working hours"
                checked={Boolean(watch.hours)}
                onChange={(on) => setWatch((w) => ({ ...w, hours: on ? { days: ["mon", "tue", "wed", "thu", "fri"], start: "08:00", end: "18:00", tz: browserZone(), outside: "later" } : undefined }))}
                hint={WATCHED.includes(source) ? "Outside them nothing is checked and no AI runs." : "Outside them no AI runs: what comes in waits for the hours, or is skipped."}
              />
              {watch.hours ? (
                <div className="space-y-2 rounded-lg border border-line p-2">
                  <fieldset className="flex flex-wrap gap-3">
                    <legend className="mb-1 text-sm font-medium">On</legend>
                    {DAYS.map(([key, label]) => (
                      <label key={key} className="flex items-center gap-1 text-sm">
                        <input type="checkbox" checked={watch.hours?.days.includes(key) ?? false} onChange={(e) => setHours({ days: e.target.checked ? [...(watch.hours?.days ?? []), key] : (watch.hours?.days ?? []).filter((d) => d !== key) })} className="size-4 accent-[var(--color-accent)]" />
                        {label}
                      </label>
                    ))}
                  </fieldset>
                  <div className="grid gap-2 sm:grid-cols-2">
                    <Field label="From" type="time" value={watch.hours.start} onChange={(v) => setHours({ start: v })} />
                    <Field label="Until" type="time" value={watch.hours.end} onChange={(v) => setHours({ end: v })} hint={`Your time (${watch.hours.tz ?? browserZone()}).`} />
                  </div>
                  <Select
                    label="What happens outside them"
                    value={watch.hours.outside}
                    onChange={(v) => setHours({ outside: v as WorkingHours["outside"] })}
                    options={[
                      ["later", "Run it when the hours start"],
                      ["skip", "Skip it"],
                    ]}
                  />
                  <HoursForAll project={project} hours={watch.hours} />
                </div>
              ) : null}
          </div>
          {WATCHED.includes(source) ? (
            <fieldset className="space-y-2 border-t border-line pt-2">
              <legend className="text-sm font-medium">Only when (optional, all must match)</legend>
              {source === "gmail" || source === "stripe" || source === "slack" ? (
                <Field label={source === "stripe" ? "The customer's email" : source === "slack" ? "Posted by (email or @domain)" : "From"} value={watch.filters?.sender ?? ""} onChange={(v) => setFilter("sender", v)} placeholder="anna@acme.example, or @acme.example" />
              ) : null}
              {source === "gmail" ? <Field label="The subject contains" value={watch.filters?.subject ?? ""} onChange={(v) => setFilter("subject", v)} placeholder="invoice" /> : null}
              {source === "stripe" ? <Field label="The amount is over" type="number" value={watch.filters?.amount_over === undefined ? "" : String(watch.filters.amount_over)} onChange={(v) => setFilter("amount_over", v.trim() ? Number(v) : undefined)} placeholder="500" /> : null}
              <Field label="It mentions" value={watch.filters?.keyword ?? ""} onChange={(v) => setFilter("keyword", v)} placeholder="urgent" />
              {source === "gmail" ? <Toggle label="Also mail the account sent itself" checked={watch.allow_self ?? false} onChange={(on) => setWatch((w) => ({ ...w, allow_self: on || undefined }))} hint="Off: a routine that sends email can't set itself off." /> : null}
            </fieldset>
          ) : null}
          <p className="text-xs text-muted">
            {source === "webhook"
              ? "The address appears once it's saved. It answers only on this computer; calls from the internet aren't supported yet."
              : source === "folder"
                ? "Files already there don't count; each new file starts one run, with {{event.file}}."
                : source === "website"
                  ? "Checked every 2 minutes from this computer. Going down starts one run, with {{event.what}}; it's one event until the site answers again."
                  : "Checked every 2 minutes, reading only, through Ringkeeper like any task. What's there now doesn't count; each new one starts one run, with {{event.what}}, {{event.link}} and its other fields."}
          </p>
        </div>
      ) : null}
      <div className="grid gap-3 sm:grid-cols-4">
        <Field label="Steps per run" type="number" value={steps} onChange={setSteps} />
        <Field label="Minutes per run" type="number" value={minutes} onChange={setMinutes} />
        <Field label="Runs a day, at most" type="number" value={perDay} onChange={setPerDay} />
        {trigger === "event" ? <Field label="Runs an hour, at most" type="number" value={perHour} onChange={setPerHour} placeholder="No limit" /> : null}
        <Field label="$ cap per run" type="number" value={budget} onChange={setBudget} placeholder="default" hint="Only applies when Claude is connected with an API key (Settings › Claude)." />
      </div>
      <Select
        label="When a run finishes"
        value={notify}
        onChange={(v) => setNotify(v as RoutineData["notify"])}
        options={[
          ["app", "Show it in the run history"],
          ["channels", "Also send a summary to my notification channels"],
          ["none", "Nothing (the history still has it)"],
        ]}
      />
      <div className="flex flex-wrap gap-2">
        <Button kind="primary" busy={busy} disabled={!name.trim() || !prompt.trim() || !agent} onClick={save}>
          {existing ? "Save" : "Create (paused)"}
        </Button>
        {onCancel ? (
          <Button kind="ghost" onClick={onCancel}>
            Cancel
          </Button>
        ) : null}
      </div>
      {!existing ? <p className="text-xs text-muted">New routines start paused: try a test run, then turn it on.</p> : null}
      {error ? <Alert>{error}</Alert> : null}
    </div>
  );
}

export interface Run {
  id: string;
  trigger: string;
  created_at: string;
  missed: number;
  skipped: string | null;
  task_id: string | null;
  status: string | null;
  summary: string | null;
  cost_usd: number | null;
  steps: number | null;
  error: string | null;
}

export const TRIGGER: Record<string, string> = {
  schedule: "On schedule",
  catch_up: "Catch-up after sleep",
  event: "Event",
  manual: "Run now",
  test: "Test run",
  "dry-run": "Dry run",
};

export function RunStatus({ run }: { run: Run }) {
  if (run.skipped) return <Badge tone="warn">skipped</Badge>;
  return run.status ? <StatusBadge status={run.status} /> : null;
}
