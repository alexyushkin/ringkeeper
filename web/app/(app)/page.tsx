"use client";

import Link from "@/components/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { Composer } from "@/components/composer";
import { BriefCard } from "@/components/brief";
import { DigestCard, Shortcuts } from "@/components/conveniences";
import { FirstSteps } from "@/components/first-steps";
import { FromConnect } from "@/components/from-connect";
import { InterruptedList } from "@/components/interrupted";
import { WatchLine } from "@/components/watch-line";
import { ScheduledList } from "@/components/scheduled";
import { ScopeNote } from "@/components/scope-switcher";
import { BulkBar, ListTools, ListTotal, LoadMore, SelectBox, SelectRows, useSelection } from "@/components/tidy";
import { Alert, Badge, Empty, Loading, PageHeader, timeAgo } from "@/components/ui";
import { RESYNC, useLive, usePaged } from "@/lib/client/api";
import { useOpenHere } from "@/lib/client/app-history";
import { place, useScope } from "@/lib/client/scope";
import { threadHref } from "@/lib/client/routes";

interface Thread {
  id: string;
  title: string;
  source: string;
  updated_at: string;
  last_message: string | null;
  tasks: Record<string, number>;
  pending_approvals: number;
  archived: boolean;
  places: string[];
}

/** Saved requests, requests sent for later and the digest: one closed line under the box,
 * there only when one of them has something. They load either way, so the line knows. */
function MoreOnHome({ children }: { children: ReactNode }) {
  const [open, setOpen, ref] = useOpenHere(MORE_ON_HOME, false);
  const inside = useRef<HTMLDivElement | null>(null);
  const [has, setHas] = useState(false);
  useEffect(() => {
    const box = inside.current;
    if (!box) return;
    const look = () => setHas(box.childElementCount > 0);
    look();
    const watch = new MutationObserver(look);
    watch.observe(box, { childList: true });
    return () => watch.disconnect();
  }, []);
  return (
    <div ref={ref} data-details={MORE_ON_HOME} className={has ? "mt-4" : ""}>
      {has ? (
        <button type="button" onClick={() => setOpen(!open)} className="text-sm text-accent" aria-expanded={open}>
          {open ? "Less on Home" : MORE_ON_HOME}
        </button>
      ) : null}
      <div ref={inside} hidden={!open}>
        {children}
      </div>
    </div>
  );
}

const MORE_ON_HOME = "More on Home: saved requests, sent for later, digest";

const SOURCE: Record<string, string> = { web: "the app", api: "another app", cli: "the command line", telegram: "Telegram", slack: "Slack", discord: "Discord", pass: "a pass" };

export default function Home() {
  const router = useRouter();
  const [query, setQuery] = useState("");
  const [archived, setArchived] = useState(false);
  const scope = useScope();
  const threads = usePaged<Thread>("threads", { ...scope.query, q: query.trim() || undefined, archived: archived || undefined });
  const pick = useSelection();
  const shownIds = (threads.items ?? []).map((row) => row.id);
  useLive((event) => {
    if (["message", "message_routed", "task", "approval", RESYNC].includes(event.type)) threads.reload();
  });

  return (
    <>
      <PageHeader title="What do you need?" subtitle="Say it in your own words. Ringkeeper sends it to the right client project." />
      <Composer onSent={(thread) => router.push(threadHref(thread))} />
      <FromConnect onBrought={threads.reload} />
      <InterruptedList />
      <div className="mt-4">
        <FirstSteps />
      </div>
      <WatchLine client={scope.client || undefined} project={scope.project || undefined} />
      <BriefCard client={scope.client || undefined} />
      <MoreOnHome>
        <Shortcuts project={scope.project || undefined} client={scope.client || undefined} />
        <ScheduledList />
        <DigestCard client={scope.client || undefined} />
      </MoreOnHome>
      <h2 className="mt-8 mb-3 text-sm font-semibold text-muted">{archived ? "Archived conversations" : "Recent conversations"}</h2>
      <ScopeNote />
      <ListTools query={query} onQuery={setQuery} archived={archived} onArchived={(on) => { setArchived(on); pick.clear(); }} what="conversations" />
      <BulkBar kind="thread" ids={[...pick.selected]} archivedView={archived} onDone={threads.reload} onClear={pick.clear} />
      <SelectRows pick={pick} ids={shownIds} more={threads.more} />
      <ListTotal total={threads.total} what={["conversation", "conversations"]} searching={Boolean(query.trim())} archived={archived} />
      {threads.error ? <Alert>{threads.error}</Alert> : null}
      {threads.loading && !threads.items ? <Loading /> : null}
      {threads.items?.length === 0 ? <Empty>{query || archived ? "Nothing matches. Clear the search, or switch Archived off." : scope.client || scope.project ? `No conversations for ${place(scope.client, scope.project)} yet.` : "Nothing yet. Type or say what you need above, and the conversation shows up here."}</Empty> : null}
      <ul className="space-y-2">
        {threads.items?.map((thread) => {
          const running = (thread.tasks.running ?? 0) + (thread.tasks.queued ?? 0);
          const done = thread.tasks.succeeded ?? 0;
          const failed = (thread.tasks.failed ?? 0) + (thread.tasks.timed_out ?? 0) + (thread.tasks.budget_exceeded ?? 0);
          const notDone = thread.tasks.not_done ?? 0;
          return (
            <li key={thread.id} className="flex items-start gap-3">
              <span className="pt-5">
                <SelectBox checked={pick.has(thread.id)} onChange={(on, shift) => pick.click(thread.id, on, shift, shownIds)} label={`Select ${thread.title}`} />
              </span>
              <Link href={threadHref(thread.id)} className="block min-w-0 flex-1 rounded-2xl border border-line bg-surface p-4 hover:border-accent">
                <div className="flex items-center gap-2">
                  <span className="truncate font-medium">{thread.title}</span>
                  <span className="ml-auto shrink-0 text-xs text-muted">{timeAgo(thread.updated_at)}</span>
                </div>
                {thread.places.length ? <p className="mt-1 text-xs text-muted">{thread.places.join(" · ")}</p> : null}
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {thread.pending_approvals ? <Badge tone="warn">{thread.pending_approvals} waiting for you</Badge> : null}
                  {running ? <Badge tone="accent">{running} working</Badge> : null}
                  {done ? <Badge tone="good">{done} finished</Badge> : null}
                  {failed ? <Badge tone="bad">{failed} failed</Badge> : null}
                  {notDone ? <Badge tone="bad">{notDone} not done</Badge> : null}
                  <Badge>from {SOURCE[thread.source] ?? "another app"}</Badge>
                  {thread.archived ? <Badge>archived</Badge> : null}
                </div>
              </Link>
            </li>
          );
        })}
      </ul>
      <LoadMore list={threads} />
    </>
  );
}
