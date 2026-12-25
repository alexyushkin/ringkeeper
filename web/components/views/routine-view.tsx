"use client";

import Link from "@/components/link";
import { BackLink } from "@/components/history-arrows";
import { useRouter } from "next/navigation";
import { useState } from "react";

import type { AgentData } from "@/components/agents";
import { DecisionCard, type Decision } from "@/components/decision-card";
import { Markdown } from "@/components/markdown";
import { RoutineForm, RunStatus, TRIGGER, type RoutineData, type RoutineResults, type Run, type TriggerNumbers } from "@/components/routines";
import { Alert, Badge, Button, Card, Code, ConfirmButton, Details, Empty, Loading, Section, money, timeAgo } from "@/components/ui";
import { LoadMore } from "@/components/tidy";
import { api, useApi, useLive, usePaged } from "@/lib/client/api";
import { projectHref, taskHref } from "@/lib/client/routes";
import { place } from "@/lib/client/scope";

/** One routine: what it does and when, Test run / Run now / turn on or pause, its
 * webhook address, what its runs are waiting for, and every run. */
/** The last 30 days: what became of what it asked you to approve, and what it cost. Below half
 * accepted as is, after at least 10, it suggests a look. It never pauses anything itself. */
function ResultsSection({ results, paused, onEdit, onPause }: { results: RoutineResults; paused: boolean; onEdit: () => void; onPause: () => void }) {
  const share = results.accepted_share === null ? null : Math.round(results.accepted_share * 100);
  return (
    <Section id="results" title={`Last ${results.days} days`} summary={share === null ? "nothing to approve yet" : `${share}% accepted as is`} defaultOpen={results.review}>
      <dl className="grid grid-cols-2 gap-x-4 gap-y-1 text-sm sm:grid-cols-4">
        <dt className="text-muted">Accepted as is</dt>
        <dd>{results.accepted}</dd>
        <dt className="text-muted">Edited</dt>
        <dd>{results.edited}</dd>
        <dt className="text-muted">Denied</dt>
        <dd>{results.denied}</dd>
        <dt className="text-muted">Ignored</dt>
        <dd>{results.ignored}</dd>
        <dt className="text-muted">Runs</dt>
        <dd>{results.runs}</dd>
        <dt className="text-muted">AI cost</dt>
        <dd>{money(results.cost_usd)}</dd>
      </dl>
      <p className="mt-2 text-xs text-muted">What you did with each change it asked you to approve. Ignored ran out with no answer. The cost is the model&apos;s own estimate for all its runs, dry runs included; it isn&apos;t a bill.</p>
      {results.review ? (
        <Alert tone="warn">
          Fewer than half of its last {results.total} were accepted as is. It may be worth changing its instructions{paused ? " before you turn it back on" : ", or pausing it"}. Nothing changes unless you do.
          <span className="mt-2 flex gap-2">
            <Button kind="secondary" onClick={onEdit}>
              Edit
            </Button>
            {paused ? null : (
              <Button kind="ghost" onClick={onPause}>
                Pause
              </Button>
            )}
          </span>
        </Alert>
      ) : null}
    </Section>
  );
}

export function RoutineView({ id }: { id: string }) {
  const router = useRouter();
  const routine = useApi<RoutineData>(`routines/${id}`);
  const runs = usePaged<Run>(`routines/${id}/runs`);
  const pending = useApi<Decision[]>(routine.data ? "decisions" : null, { status: "pending", routine: routine.data?.id, limit: 500 });
  const agents = useApi<AgentData[]>(routine.data ? `projects/${routine.data.project}/agents` : null);
  const [editing, setEditing] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Its results (the last 30 days) come with the routine: a run or an answer changes them.
  useLive((event) => {
    if (event.type === "task") runs.reload();
    if (event.type === "approval") pending.reload();
    if (event.type === "task" || event.type === "approval") routine.reload();
  });

  // A refresh that fails keeps the page (and an edit open on it), with the error on top.
  if (!routine.data) return routine.error ? <Alert>{routine.error}</Alert> : <Loading />;
  const r = routine.data;
  const waiting = pending.data ?? [];

  async function act(path: string, json: unknown, done: string) {
    setError(null);
    setNotice(null);
    try {
      const result = await api<{ skipped?: string | null }>(`routines/${id}/${path}`, { json });
      setNotice(result?.skipped ? `Skipped: ${result.skipped}.` : done);
      routine.reload();
      runs.reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <>
      <BackLink href={projectHref(r.project) + "#routines"}>‹ {place(r.client, r.project)}</BackLink>
      <div className="mt-2 mb-1 flex flex-wrap items-center gap-2">
        <h1 className="text-xl font-semibold">{r.name}</h1>
        {r.paused ? <Badge>paused</Badge> : r.project_paused ? <Badge tone="warn">project paused</Badge> : <Badge tone="good">on</Badge>}
      </div>
      <p className="mb-4 text-sm text-muted">
        {r.when} · runs the {r.agent} agent
        {!r.paused && r.next_run_at ? ` · next ${new Date(r.next_run_at).toLocaleString()}` : ""}
      </p>

      <div className="mb-4 flex flex-wrap gap-2">
        <Button kind={r.paused ? "primary" : "secondary"} onClick={() => act("run", { test: r.paused }, r.paused ? "Test run started: its result shows below." : "Started.")}>
          {r.paused ? "Test run" : "Run now"}
        </Button>
        {r.trigger !== "event" ? (
          <Button kind="ghost" onClick={() => act("dry-run", {}, "Dry run started: it reads only, and its result below lists what it would have done.")}>
            Dry run
          </Button>
        ) : null}
        <Button kind={r.paused ? "secondary" : "ghost"} onClick={() => act("paused", { paused: !r.paused }, r.paused ? "Turned on." : "Paused.")}>
          {r.paused ? "Turn on" : "Pause"}
        </Button>
        <Button kind="ghost" onClick={() => setEditing(!editing)}>
          {editing ? "Close" : "Edit"}
        </Button>
        <ConfirmButton
          kind="secondary"
          question={`Remove ${r.name}? Its run history goes with it; the tasks it ran stay.`}
          confirm={`Remove ${r.name}`}
          onConfirm={async () => {
            await api(`routines/${id}`, { method: "DELETE" });
            router.push(projectHref(r.project) + "#routines");
          }}
        >
          Remove
        </ConfirmButton>
      </div>
      {notice ? <Alert tone="good">{notice}</Alert> : null}
      {(error ?? routine.error) ? <Alert>{error ?? routine.error}</Alert> : null}
      {r.paused ? <p className="mb-4 text-sm text-muted">Paused: it runs only when you press Test run. Turn it on when the result looks right.</p> : null}

      {editing && agents.data ? (
        <Card className="mb-4">
          <RoutineForm
            project={r.project}
            agents={agents.data}
            existing={r}
            onSaved={() => {
              setEditing(false);
              routine.reload();
            }}
          />
        </Card>
      ) : null}

      {r.hook_path ? (
        <Section id="webhook" title="Webhook" summary="POST to run it">
          <p className="text-sm text-muted">Each POST runs it once, with the body as {"{{event}}"}. Send an Idempotency-Key header to make a repeated call count once.</p>
          <Code>{r.hook_url ?? r.hook_path}</Code>
          <p className="text-xs text-muted">It answers only on this computer. Keep the address private: anyone who has it can start the routine.</p>
        </Section>
      ) : null}

      {r.results ? <ResultsSection results={r.results} paused={r.paused} onEdit={() => setEditing(true)} onPause={() => void act("paused", { paused: true }, "Paused.")} /> : null}
      {r.trigger === "event" ? <TriggerSection id={id} numbers={r.trigger_numbers ?? null} onRan={() => runs.reload()} /> : null}

      {r.pushed_path ? (
        <Section id="stripe-webhook" title="Stripe webhook" summary="Optional, sooner than every 2 minutes">
          <p className="text-sm text-muted">
            Stripe is checked every 2 minutes. To hear sooner, add this as an endpoint in Stripe (Developers, then Webhooks), on this server&apos;s address, and paste its signing secret into the Stripe events connection.
          </p>
          <Code>{r.pushed_path}</Code>
          <p className="text-xs text-muted">Only calls signed with that secret count. An event that comes both ways runs once.</p>
        </Section>
      ) : null}

      {waiting.length ? (
        <div className="mb-4 space-y-3">
          <h2 className="text-sm font-semibold text-muted">Waiting for you</h2>
          {waiting.map((d) => (
            <DecisionCard key={d.id} decision={d} onDone={pending.reload} />
          ))}
        </div>
      ) : null}

      <Section id="runs" title="Runs" summary={runs.total !== undefined ? String(runs.total) : undefined}>
        {runs.items && !runs.items.length ? <Empty>No runs yet. Press Test run to try it once.</Empty> : null}
        <ul className="space-y-2">
          {(runs.items ?? []).map((run) => (
            <li key={run.id} className="rounded-xl border border-line p-3 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <RunStatus run={run} />
                <span>{TRIGGER[run.trigger] ?? run.trigger}</span>
                {run.missed ? <span className="text-xs text-muted">made up for {run.missed} missed</span> : null}
                <span className="ml-auto text-xs text-muted">{timeAgo(run.created_at)}</span>
              </div>
              {run.skipped ? <p className="mt-1 text-xs text-muted">Skipped: {run.skipped}.</p> : null}
              {run.summary ? <Markdown text={run.summary} className="mt-1" /> : null}
              {run.error && run.status !== "succeeded" ? <p className="mt-1 text-xs text-bad">{run.error}</p> : null}
              {run.task_id ? (
                <div className="mt-1 flex flex-wrap gap-3 text-xs text-muted">
                  <span>{run.steps ?? 0} steps</span>
                  <span>{money(run.cost_usd)} (estimate)</span>
                  <Link href={taskHref(run.task_id)} className="text-accent">
                    Open the task ›
                  </Link>
                </div>
              ) : null}
            </li>
          ))}
        </ul>
        <LoadMore list={runs} />
      </Section>

      <Details label="Show the prompt">
        <Code>{r.prompt}</Code>
      </Details>
    </>
  );
}

interface Look {
  found: boolean;
  passes: boolean;
  why: string;
  note: string | null;
  what: string | null;
  type: string | null;
  occurred_at: string | null;
}

interface LoggedEvent {
  id: string;
  at: string;
  type: string;
  what: string | null;
  link: string | null;
  result: "ran" | "skipped" | "waiting" | "held";
  why: string;
  task: string | null;
}

/** An event routine's trigger: its numbers, Check match (free: the latest real event and
 * why it passes or not), an optional dry run on that event, and the event log. */
function TriggerSection({ id, numbers, onRan }: { id: string; numbers: TriggerNumbers | null; onRan: () => void }) {
  const log = useApi<LoggedEvent[]>(`routines/${id}/events`);
  const [look, setLook] = useState<Look | null>(null);
  const [busy, setBusy] = useState<"check" | "dry" | null>(null);
  const [dry, setDry] = useState<{ task_id: string | null; skipped: string | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  useLive((event) => {
    if (event.type === "task") log.reload();
  });

  async function checkMatch() {
    setBusy("check");
    setError(null);
    setDry(null);
    try {
      setLook(await api<Look>(`routines/${id}/check`, { json: {} }));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  }

  async function dryRun() {
    setBusy("dry");
    setError(null);
    try {
      setDry(await api<{ task_id: string | null; skipped: string | null }>(`routines/${id}/dry-run`, { json: {} }));
      onRan();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  }

  const events = log.data ?? [];
  return (
    <Section id="trigger" title="When this happens" summary={numbers?.fired_at ? `last ran ${timeAgo(numbers.fired_at)}` : "hasn't run on an event yet"}>
      {numbers ? (
        <p className="text-sm text-muted">
          {numbers.fired_at ? `Last started a run ${timeAgo(numbers.fired_at)}` : "Hasn't started a run yet"} · {numbers.event_runs} {numbers.event_runs === 1 ? "run" : "runs"} from events
          {numbers.looked_at ? ` · looked ${timeAgo(numbers.looked_at)}` : ""}
          {numbers.hours ? ` · ${numbers.hours}` : ""}
        </p>
      ) : null}
      {numbers?.opens_at ? <Alert tone="neutral">Outside its hours: nothing is checked until {new Date(numbers.opens_at).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" })}.</Alert> : null}
      {numbers?.error ? <Alert>Last look: {numbers.error}</Alert> : null}

      <div className="flex flex-wrap gap-2">
        <Button kind="secondary" disabled={busy !== null} onClick={checkMatch}>
          {busy === "check" ? "Checking…" : "Check match"}
        </Button>
        {look?.found ? (
          <Button kind="ghost" disabled={busy !== null} onClick={dryRun}>
            {busy === "dry" ? "Starting…" : "Dry run on it"}
          </Button>
        ) : null}
      </div>
      <p className="text-xs text-muted">Check match reads the latest real event and says whether it would run, and why. It's free: no AI runs. A dry run then runs the routine on that event, reading only: anything it would change is refused and listed instead. It costs what a run costs.</p>
      {error ? <Alert>{error}</Alert> : null}
      {look ? (
        <div className="rounded-xl bg-sunken p-3 text-sm">
          {look.found ? (
            <>
              <p className="font-medium">{look.what}</p>
              <p className="text-xs text-muted">
                {look.type}
                {look.occurred_at ? ` · ${new Date(look.occurred_at).toLocaleString()}` : ""}
              </p>
              <p className="mt-2">
                {look.passes ? <Badge tone="good">would run</Badge> : <Badge tone="warn">wouldn&apos;t run</Badge>} {look.why}
              </p>
              {look.note ? <p className="mt-1 text-xs text-muted">{look.note}</p> : null}
            </>
          ) : (
            <p>{look.why}</p>
          )}
        </div>
      ) : null}
      {dry ? (
        dry.task_id ? (
          <Alert tone="good">
            Dry run started: <Link href={taskHref(dry.task_id)} className="underline">its task</Link> lists what it would have done.
          </Alert>
        ) : (
          <Alert>Not started: {dry.skipped}</Alert>
        )
      ) : null}

      <Details label={`Event log (${events.length}${events.length === 50 ? "+" : ""})`}>
        {events.length ? (
          <ul className="space-y-2 text-sm">
            {events.map((e) => (
              <li key={e.id} className="rounded-lg border border-line p-2">
                <div className="flex flex-wrap items-center gap-2">
                  {e.result === "ran" ? <Badge tone="good">ran</Badge> : e.result === "waiting" ? <Badge>waiting</Badge> : e.result === "held" ? <Badge tone="accent">later</Badge> : <Badge tone="warn">skipped</Badge>}
                  <span className="font-medium">{e.what ?? e.type}</span>
                  <span className="text-xs text-muted">{timeAgo(e.at)}</span>
                </div>
                <p className="mt-1 text-xs text-muted">
                  {e.why}
                  {e.task ? (
                    <>
                      {" · "}
                      <Link href={taskHref(e.task)} className="underline">the run</Link>
                    </>
                  ) : null}
                  {e.link ? (
                    <>
                      {" · "}
                      <a className="underline" href={e.link} target="_blank" rel="noreferrer">
                        open
                      </a>
                    </>
                  ) : null}
                </p>
              </li>
            ))}
          </ul>
        ) : (
          <Empty>Nothing yet. What happens after the trigger is on shows here, with what this routine did about it and why.</Empty>
        )}
      </Details>
    </Section>
  );
}
