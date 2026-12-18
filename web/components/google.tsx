"use client";

import Link from "@/components/link";
import { useEffect, useState } from "react";

import { CheckList } from "@/components/check-list";
import { SIGNIN_WAIT_MS, SignInWaiting, ThroughApp, useTimedOut, type Trouble } from "@/components/signin-help";
import { Alert, Badge, Button, Card, ConfirmButton, Details, Field, LinkButton, Select, Toggle } from "@/components/ui";
import { api, useApi } from "@/lib/client/api";
import { connectionHref } from "@/lib/client/routes";
import { clientName, projectName } from "@/lib/client/scope";

interface Access {
  key: string;
  label: string;
  scope: string;
  note: string;
}

interface AppInfo {
  id: string;
  name: string;
  client_id: string;
  agent_client_id: string | null;
  made_for_ai: boolean;
  accounts: number;
}

interface AccountInfo {
  name: string;
  email: string | null;
  owner: string;
  shared: boolean;
  app: string | null;
}

interface AdsBudget {
  app: string;
  name: string;
  accounts: number;
  level: string;
  used: number;
  limit: number | null;
}

interface GoogleApp {
  ads: AdsBudget[];
  ads_levels: { key: string; label: string; limit: number | null }[];
  configured: boolean;
  client_id: string | null;
  apps: AppInfo[];
  accounts: AccountInfo[];
  desktop: boolean;
  access: Access[];
  agent_redirect: string;
}

/** Google's MCP services an AI-agent client's project has to turn on (with each product's own API). */
const MCP_SERVICES: [string, string][] = [
  ["Gmail", "gmailmcp.googleapis.com"],
  ["Drive", "drivemcp.googleapis.com"],
  ["Calendar", "calendarmcp.googleapis.com"],
  ["Sheets", "sheetsmcp.googleapis.com"],
  ["Docs", "docsmcp.googleapis.com"],
  ["Slides", "slidesmcp.googleapis.com"],
  ["Tasks", "tasksmcp.googleapis.com"],
];

/** The app's AI-agent client: what Google's own servers need, from Feb 1, 2027 for any AI agent. */
function AgentClient({ app, redirect, onChange }: { app: AppInfo; redirect: string; onChange: (text: string) => void }) {
  const [adding, setAdding] = useState(false);
  if (app.made_for_ai) {
    return (
      <p className="flex flex-wrap items-center gap-2 text-sm">
        <Badge tone="good">Made for AI tools</Badge>
        <span className="text-xs text-muted">Its accounts sign in for Google&apos;s own servers. Keep its redirect address: {redirect}</span>
      </p>
    );
  }
  if (app.agent_client_id && !adding) {
    return (
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Badge tone="good">AI-agent client</Badge>
        <span className="min-w-0 truncate text-xs text-muted">{app.agent_client_id}</span>
        <Button kind="ghost" onClick={() => setAdding(true)}>
          Replace
        </Button>
        <ConfirmButton kind="secondary" question={`Remove ${app.name}'s AI-agent client? Accounts on Google's own servers stop working until it's added again.`} confirm="Remove it" onConfirm={() => api(`google/apps/${app.id}/agent`, { method: "DELETE" }).then(() => onChange("Removed."))}>
          Remove
        </ConfirmButton>
      </div>
    );
  }
  return (
    <Details label={app.agent_client_id ? "Replace the AI-agent client" : "Add its AI-agent client (needed by Feb 1, 2027)"} defaultOpen={adding}>
      <div className="space-y-2 text-sm">
        <p className="text-muted">From Feb 1, 2027, Google&apos;s rules send AI agents to Google&apos;s own servers, which only take a sign-in through a client marked for AI agents. Google wants it separate from this app&apos;s own client, in the same project:</p>
        <ol className="list-decimal space-y-1 pl-5">
          <li>
            In <Outside href="https://console.cloud.google.com/auth/clients">Google Cloud › Clients</Outside>, in the same project, choose <b>Create client</b>, type <b>Desktop app</b>, and tick <b>Use this client for an AI-powered agent</b>.
          </li>
          <li>
            A <b>Web application</b> client works too: then add exactly this under Authorized redirect URIs: <Copyable text={redirect} />
          </li>
          <li>
            In <Outside href="https://console.cloud.google.com/apis/library">APIs &amp; Services › Library</Outside>, turn on each Google MCP service you&apos;ll use, with its product&apos;s own API: {MCP_SERVICES.map(([label, id]) => `${label} (${id})`).join(", ")}.
          </li>
          <li>Paste the new client&apos;s ID and secret here.</li>
        </ol>
        <AppCredentials
          saveLabel="Save the AI-agent client"
          onCancel={adding ? () => setAdding(false) : undefined}
          onSave={(json) => api(`google/apps/${app.id}/agent`, { method: "PUT", json: { client_id: json.client_id, client_secret: json.client_secret } }).then(() => {
            setAdding(false);
            onChange("Saved. Each Google account can now switch to Google's own servers.");
          })}
        />
      </div>
    </Details>
  );
}

interface Credentials {
  name?: string;
  client_id: string;
  client_secret: string;
  made_for_ai?: boolean;
}

interface GoogleTool {
  name: string;
  kind: "read" | "write";
  description: string;
  allowed: boolean;
  rule: "ask" | "run" | null;
  fixed: boolean;
  why?: string;
}

const errorText = (err: unknown) => (err instanceof Error ? err.message : String(err));

const CONSOLE = "https://console.cloud.google.com";
const GOOGLE_CONSOLE = `${CONSOLE}/apis/credentials`; // where the OAuth clients are
const APIS: [string, string][] = [
  ["Gmail API", "gmail.googleapis.com"],
  ["Google Drive API", "drive.googleapis.com"],
  ["Google Calendar API", "calendar-json.googleapis.com"],
  ["Google Sheets API", "sheets.googleapis.com"],
  ["Google Docs API", "docs.googleapis.com"],
  ["Search Console API", "searchconsole.googleapis.com"],
  ["Analytics Data API", "analyticsdata.googleapis.com"],
  ["Analytics Admin API", "analyticsadmin.googleapis.com"],
  ["YouTube Data API v3", "youtube.googleapis.com"],
  ["YouTube Analytics API", "youtubeanalytics.googleapis.com"],
  ["Google Ads API", "googleads.googleapis.com"],
];
export const DEFAULT_ACCESS = ["mail_read", "mail_send", "mail_drafts"];
// Ringkeeper's pages, for the Branding page of your Google app.
const HOMEPAGE = "https://yushkin.us/ringkeeper";
const PRIVACY = "https://yushkin.us/ringkeeper/privacy";
// Google's limit for an unverified app, over its whole life.
const ACCOUNT_CAP = 100;

/** Text to paste into Google's form, in a monospace box. */
function Copyable({ text }: { text: string }) {
  return <code className="rounded bg-sunken px-1 py-0.5 text-xs select-all">{text}</code>;
}

function Outside({ href, children }: { href: string; children: React.ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="text-accent underline">
      {children}
    </a>
  );
}

/** How to create a Google app in a Google Cloud project, and what to expect of it. */
function SetupSteps({ access }: { access: Access[] }) {
  return (
    <>
      <ol className="list-decimal space-y-3 pl-5 text-sm">
        <li>
          Open the <Outside href={`${CONSOLE}/projectcreate`}>Google Cloud console</Outside> signed in with your own Google account, and create a project (any name, say “Ringkeeper”). No billing is needed.
        </li>
        <li>
          Turn on these APIs (each link opens it; click <strong>Enable</strong>):{" "}
          {APIS.map(([label, id], i) => (
            <span key={id}>
              {i ? ", " : ""}
              <Outside href={`${CONSOLE}/apis/library/${id}`}>{label}</Outside>
            </span>
          ))}
          .
        </li>
        <li>
          Open <Outside href={`${CONSOLE}/auth/branding`}>Google Auth Platform › Branding</Outside> and click <strong>Get started</strong>: app name “Ringkeeper”, your email as support email, <strong>Audience: External</strong>, your email as contact, agree, <strong>Create</strong>.
        </li>
        <li>
          Back in <Outside href={`${CONSOLE}/auth/branding`}>Branding</Outside>, fill in what Google needs before it publishes the app, then <strong>Save</strong>:
          <ul className="mt-1 list-disc space-y-1 pl-5">
            <li>App name: <Copyable text="Ringkeeper" />; User support email: yours</li>
            <li>
              Application home page: <Copyable text={HOMEPAGE} />
            </li>
            <li>
              Application privacy policy link: <Copyable text={PRIVACY} />
            </li>
            <li>
              Authorized domains: <strong>Add domain</strong>, <Copyable text="yushkin.us" />
            </li>
            <li>Developer contact information: your email</li>
          </ul>
        </li>
        <li>
          Open <Outside href={`${CONSOLE}/auth/audience`}>Audience</Outside> and click <strong>Publish app</strong>, then <strong>Confirm</strong>. Left in “Testing”, Google signs every account out after 7 days.
        </li>
        <li>
          Open <Outside href={`${CONSOLE}/auth/scopes`}>Data Access</Outside> › <strong>Add or remove scopes</strong>, paste these into “Manually add scopes”, <strong>Add to table</strong>, <strong>Update</strong>, <strong>Save</strong>:
          <pre className="mt-1 overflow-x-auto rounded-lg bg-sunken p-2 text-xs">{access.map((a) => a.scope).join("\n")}</pre>
        </li>
        <li>
          Open <Outside href={`${CONSOLE}/auth/clients`}>Clients</Outside> › <strong>Create client</strong>: Application type <strong>Desktop app</strong>, name “Ringkeeper desktop”, <strong>Create</strong>. Copy the Client ID and the Client secret now: Google shows the secret only once.
        </li>
        <li>Paste both here. They&apos;re stored encrypted on this computer.</li>
      </ol>
      <div className="mt-3 space-y-1 rounded-xl bg-sunken p-3 text-xs text-muted">
        <p>
          <strong>What to expect:</strong> the app stays “unverified”. Each account you sign in sees “Google hasn&apos;t verified this app”: click <strong>Advanced</strong>, then <strong>Go to Ringkeeper (unsafe)</strong>. It&apos;s your own app, so that&apos;s expected.
        </p>
        <p>Google allows an unverified app up to {ACCOUNT_CAP} accounts over its whole life (Gmail, Drive, Calendar and Sheets access all count). For more, Google&apos;s app verification is the way, on the same app.</p>
        <p>A Google account stops working here if its password changes (for mail), if it&apos;s unused for six months, or if its owner removes Ringkeeper; sign in again then. A client&apos;s Workspace admin may need to trust your app&apos;s client ID, or have you use an app in their own Google Cloud project.</p>
      </div>
    </>
  );
}

/** A Google app's client ID and secret (and, for another app, its name). */
function AppCredentials({ named = false, aiChoice = false, saveLabel, onSave, onCancel }: { named?: boolean; aiChoice?: boolean; saveLabel: string; onSave: (json: Credentials) => Promise<unknown>; onCancel?: () => void }) {
  const [name, setName] = useState("");
  const [forAi, setForAi] = useState(false);
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save() {
    setBusy(true);
    setError(null);
    try {
      await onSave({ name: named ? name.trim() : undefined, client_id: clientId.trim(), client_secret: secret, ...(aiChoice ? { made_for_ai: forAi } : {}) });
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3">
      {named ? <Field label="Name" value={name} onChange={setName} placeholder="Acme's Google Cloud" hint="Whose Google Cloud project it's in, say." /> : null}
      <Field label="Client ID" value={clientId} onChange={setClientId} placeholder="…apps.googleusercontent.com" />
      <Field label="Client secret" type="password" value={secret} onChange={setSecret} />
      {aiChoice ? <Toggle label="Made for AI tools" checked={forAi} onChange={setForAi} hint={'"Use this client for an AI-powered agent" was ticked when it was made: then it signs in for Google\'s own servers by itself. Google can\'t add that to a client later.'} /> : null}
      <div className="flex flex-wrap gap-2">
        <Button kind="primary" busy={busy} disabled={!clientId.trim() || !secret || (named && !name.trim())} onClick={save}>
          {saveLabel}
        </Button>
        {onCancel ? (
          <Button kind="ghost" onClick={onCancel}>
            Cancel
          </Button>
        ) : null}
      </div>
      {error ? <Alert>{error}</Alert> : null}
    </div>
  );
}

/** Settings › Google app: the owner's own Google app, set up once in their own Google
 * Cloud project; every Google account (a client's or yours) signs in through it. There
 * can be more than one, for a client's own reasons (their admin trusts only their own app,
 * their name on sign-in, their data in their own project). */
/** Google's daily allowance belongs to the Cloud project, so every client's calls share it. */
function AdsBudgets({ data, onChange }: { data: GoogleApp; onChange: () => void }) {
  const [error, setError] = useState<string | null>(null);
  if (!data.ads.length) return null;
  async function choose(app: string, level: string) {
    setError(null);
    try {
      await api(`google/apps/${app}/ads-level`, { method: "PUT", json: { level } });
      onChange();
    } catch (err) {
      setError(errorText(err));
    }
  }
  return (
    <div className="space-y-2">
      <h3 className="text-sm font-medium">Google Ads operations</h3>
      <p className="text-xs text-muted">Google gives each Cloud project one daily allowance, shared by every client. This counts what this install sent in the last 24 hours, so Google&apos;s own count can differ. A report is one operation, each change is one, and more pages of a report are free.</p>
      {data.ads.map((a) => {
        const full = a.limit !== null && a.used >= a.limit * 0.8;
        return (
          <div key={a.app} className="space-y-2 rounded-xl border border-line p-3 text-sm">
            <p>
              <strong>{a.name}</strong>{" "}
              <span className={full ? "text-bad" : "text-muted"}>
                · {a.used.toLocaleString()} {a.limit === null ? "used, no daily limit" : `of ${a.limit.toLocaleString()} used`}
              </span>
              <span className="text-muted"> · {a.accounts === 1 ? "1 ad connection" : `${a.accounts} ad connections`}</span>
            </p>
            <Select label="Access level" value={a.level} onChange={(level) => choose(a.app, level)} options={data.ads_levels.map((l): [string, string] => [l.key, l.limit === null ? `${l.label} (no daily limit)` : `${l.label} (${l.limit.toLocaleString()} a day)`])} hint="What Google gave this project, on the Google Ads API page of your Cloud console." />
          </div>
        );
      })}
      {error ? <Alert>{error}</Alert> : null}
    </div>
  );
}

export function GoogleSettings() {
  const app = useApi<GoogleApp>("google/app");
  const connections = useApi<{ name: string; title?: string | null; projects: string[]; last_test_ok: boolean | null; last_test_message: string | null }[]>("connections");
  const [replacing, setReplacing] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const data = app.data;
  if (!data) return null;
  const several = data.apps.length > 1;
  const appName = (id: string | null) => data.apps.find((a) => a.id === id)?.name ?? id ?? "";

  async function saved(text: string) {
    setReplacing(null);
    setError(null);
    setNotice(text);
    app.reload();
  }
  async function remove(id: string) {
    setNotice(null);
    try {
      await api(`google/apps/${id}`, { method: "DELETE" });
      await saved("Removed.");
    } catch (err) {
      setError(errorText(err));
    }
  }

  return (
    <Card className="mb-4 space-y-3">
      <h2 className="font-semibold">Google app (one-time setup)</h2>
      <p className="text-sm">This connects Ringkeeper to Google once. Then add each Google account, as many as you need: one per client, or your own.</p>
      <p className="text-sm text-muted">
        Gmail, Drive, Calendar, Sheets, Docs, YouTube and Google Ads, for your clients&apos; Google accounts and your own. They sign in through a Google app you create in your own Google Cloud project: free, and no one else&apos;s app sees the accounts.
      </p>
      {data.configured ? (
        <>
          <ul className="space-y-2">
            {data.apps.map((a) => (
              <li key={a.id} className="space-y-2 rounded-xl border border-line p-3">
                <div className="flex flex-wrap items-center gap-x-2 text-sm">
                  <span className="font-medium">{a.name}</span>
                  {several && a.id === data.apps[0]?.id ? <Badge tone="accent">default</Badge> : null}
                  <span className="min-w-0 truncate text-xs text-muted">{a.client_id}</span>
                  <span className="ml-auto text-xs text-muted">
                    {a.accounts} of {ACCOUNT_CAP} accounts
                  </span>
                </div>
                <AgentClient app={a} redirect={data.agent_redirect} onChange={saved} />
                {replacing === a.id ? (
                  <AppCredentials saveLabel="Replace" onCancel={() => setReplacing(null)} onSave={(json) => api(`google/apps/${a.id}`, { method: "PUT", json }).then(() => saved("Saved."))} />
                ) : (
                  <div className="flex flex-wrap gap-2">
                    <Button kind="ghost" onClick={() => setReplacing(a.id)}>
                      Replace its client ID and secret
                    </Button>
                    <ConfirmButton
                      kind="secondary"
                      question={
                        a.accounts
                          ? `Remove ${a.name}? ${a.accounts === 1 ? "The account" : `The ${a.accounts} accounts`} that signed in through it stop working when their access next renews (within the hour); sign ${a.accounts === 1 ? "it" : "them"} in again through another app.`
                          : `Remove ${a.name}?`
                      }
                      confirm={`Remove ${a.name}`}
                      onConfirm={() => remove(a.id)}
                    >
                      Remove
                    </ConfirmButton>
                  </div>
                )}
              </li>
            ))}
          </ul>
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-sm font-medium">Google accounts ({data.accounts.length})</h3>
              <span className="ml-auto" />
              <LinkButton kind="primary" href="/connections/new?google=1">
                Add a Google account
              </LinkButton>
            </div>
            {data.accounts.length ? (
              <ul className="space-y-2">
                {data.accounts.map((a) => {
                  const found = connections.data?.find((c) => c.name === a.name);
                  return (
                    <li key={a.name} className="rounded-xl border border-line p-3 text-sm">
                      <Link href={connectionHref(a)} className="font-medium text-accent">
                        {a.email ?? found?.title ?? a.name}
                      </Link>
                      <span className="text-muted">
                        {" "}
                        · {a.shared ? "your own" : clientName(a.owner)}
                        {several ? ` · through ${appName(a.app)}` : ""}
                      </span>
                      <span className="block text-xs text-muted">
                        {found?.projects.length ? `Used by ${found.projects.map(projectName).join(", ")}` : "Not linked to a project yet"}
                      </span>
                      {found?.last_test_ok === false && found.last_test_message ? <span className="block text-xs text-bad">Last test failed: {found.last_test_message}</span> : null}
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className="text-sm text-muted">No Google accounts yet. Add the first with Add a Google account.</p>
            )}
          </div>
          <AdsBudgets data={data} onChange={app.reload} />
          <Details label="Add another Google app">
            <div className="space-y-3">
              <p className="text-sm text-muted">
                Only for a client&apos;s own reasons: their Workspace admin trusts only an app in their own Google Cloud project, they want their name on Google&apos;s sign-in page, or their data kept in their own project. Create it the same way (the steps below), in that project. Each Google account then picks the app it signs in through; the first is the default. (More quota is Google&apos;s paid tier on the same project; more than {ACCOUNT_CAP} accounts is Google&apos;s app verification.)
              </p>
              <AppCredentials key={data.apps.length} named aiChoice saveLabel="Add app" onSave={(json) => api("google/apps", { json }).then(() => saved("Added."))} />
            </div>
          </Details>
        </>
      ) : null}
      <Details label={data.configured ? "How a Google app is set up" : "Set it up (about 10 minutes)"}>
        <SetupSteps access={data.access} />
      </Details>
      {data.configured ? null : <AppCredentials aiChoice saveLabel="Save" onSave={(json) => api("google/app", { method: "PUT", json }).then(() => saved("Saved. Now add your Google accounts."))} />}
      {data.configured ? null : <p className="text-xs text-muted">Once it&apos;s saved, Add a Google account shows here.</p>}
      {notice ? <Alert tone="good">{notice}</Alert> : null}
      {error ? <Alert>{error}</Alert> : null}
    </Card>
  );
}

/** Choose what a Google account may be used for, sign in on Google's page, and wait for
 * it to come back. A new account (a client's, or yours) or, with `replace`, the same one
 * again (more access, or Google stopped accepting it). */
export function GoogleConnect({
  owner,
  shared = false,
  project,
  replace,
  initial = DEFAULT_ACCESS,
  initialApp = "",
  agent,
  onAdded,
}: {
  owner?: string;
  shared?: boolean;
  project?: string;
  replace?: string;
  initial?: string[];
  initialApp?: string;
  /** Through the app's AI-agent client, onto Google's own servers. Left out: when the app has one. */
  agent?: boolean;
  onAdded: (name: string) => void;
}) {
  const app = useApi<GoogleApp>("google/app");
  const [access, setAccess] = useState<string[]>(initial);
  const [appId, setAppId] = useState(initialApp);
  const [name, setName] = useState("");
  const [all, setAll] = useState(false);
  const [state, setState] = useState<string | null>(null);
  const [since, setSince] = useState<number | null>(null); // when Google's page opened
  const timedOut = useTimedOut(since);
  const help = useApi<{ providers: { key: string; troubles: Trouble[] }[] }>("developer-apps");
  const troubles = help.data?.providers.find((p) => p.key === "google")?.troubles ?? [];
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!state || timedOut) return; // after 2 minutes: Try again
    const deadline = Date.now() + SIGNIN_WAIT_MS;
    const timer = setInterval(() => {
      api<{ state: string; name: string | null; error: string | null }>(`google/signin/${state}`)
        .then((found) => {
          if (found.state === "done" && found.name) {
            setState(null);
            setSince(null);
            onAdded(found.name);
          } else if (found.state === "failed") {
            setState(null);
            setSince(null);
            setError(found.error ?? "Not connected.");
          } else if (Date.now() > deadline) clearInterval(timer);
        })
        .catch(() => undefined);
    }, 2000);
    return () => clearInterval(timer);
  }, [state, timedOut, onAdded]);

  const data = app.data;
  if (!data) return null;
  if (!data.desktop) return <p className="text-sm text-muted">Google accounts work in the desktop app for now.</p>;
  if (!data.configured) {
    return (
      <p className="text-sm text-muted">
        First set up your Google app: <Link href="/settings#developer-apps" className="text-accent underline">Settings › Developer apps</Link>.
      </p>
    );
  }

  async function signIn() {
    setBusy(true);
    setError(null);
    try {
      const through = appId || undefined; // left out: the first app, or the one it used
      const chosen = data?.apps.find((a) => a.id === appId) ?? data?.apps[0];
      const viaAgent = agent ?? Boolean(chosen?.made_for_ai || chosen?.agent_client_id); // Google's own servers, if it can
      const body = replace
        ? { access, replace, app: through, agent: viaAgent }
        : { access, owner: shared ? undefined : owner, shared, all_projects: shared && all, name: name.trim() || undefined, project, app: through, agent: viaAgent };
      const started = await api<{ url: string; state: string }>("google/signin", { json: body });
      window.open(started.url, "_blank", "noopener");
      setState(started.state);
      setSince(Date.now());
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }
  const through = data.apps.find((a) => a.id === appId) ?? data.apps[0];

  return (
    <div className="space-y-3">
      {data.apps.length > 1 ? (
        <Select
          label="Sign in through"
          value={appId || (replace ? "" : (data.apps[0]?.id ?? ""))}
          onChange={setAppId}
          options={[...(replace && !initialApp ? [["", "The app it signed in through"] as [string, string]] : []), ...data.apps.map((a): [string, string] => [a.id, `${a.name} (${a.accounts} of ${ACCOUNT_CAP} accounts)`])]}
          hint="Which of your Google apps. A client's Workspace admin may trust only the one in their own Google Cloud project."
        />
      ) : null}
      <div className="space-y-1">
        <CheckList
          legend="What may it be used for?"
          align="start"
          items={data.access.map((a) => ({
            key: a.key,
            text: `${a.label} ${a.note ?? ""}`,
            label: (
              <span>
                {a.label}
                {a.note ? <span className="block text-xs text-muted">{a.note}</span> : null}
              </span>
            ),
          }))}
          selected={access}
          onChange={setAccess}
        />
        <p className="text-xs text-muted">Reading runs; every write (sending, sharing, invites, edits, uploads, drafts, the trash) asks you first. You can let a tool run without asking later, per account.</p>
      </div>
      {replace ? null : (
        <>
          {shared ? <Toggle label="Use in all projects" checked={all} onChange={setAll} hint="Every client's projects, new ones too." /> : null}
        </>
      )}
      {state && timedOut ? (
        <SignInWaiting vendor="Google" timedOut busy={busy} onTryAgain={() => void signIn()} />
      ) : state ? (
        <Alert tone="warn">Finish on Google&apos;s page (it opened in your browser). If it says Google hasn&apos;t verified the app: Advanced › Go to Ringkeeper (unsafe).</Alert>
      ) : (
        <Button kind="primary" busy={busy} disabled={!access.length} onClick={signIn}>
          {replace ? "Sign in again" : "Sign in with Google"}
        </Button>
      )}
      {error ? <Alert>{error}</Alert> : null}
      <ThroughApp vendor="Google" app={through ? { ...through, page: GOOGLE_CONSOLE } : undefined} troubles={troubles} open={timedOut} />
    </div>
  );
}

/** A Google account's card: which address, what it was given, and per write tool, ask
 * first (the default) or run without asking. */
export function GoogleAccount({ name, onChange }: { name: string; onChange: () => void }) {
  const account = useApi<{ email: string; access: string[]; app: string | null; tools: GoogleTool[]; route: "mcp" | "rest"; rest_refusal: string | null; rest_until: string }>(`connections/${name}/google`);
  const app = useApi<GoogleApp>("google/app");
  const quota = useApi<{ accounts: { connection: string; today: Record<string, number>; limit: number; warn: boolean; resets_at: string }[] }>("google/quota");
  const [changing, setChanging] = useState(false);
  const [switching, setSwitching] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const data = account.data;
  if (!data) return null;
  const labels = Object.fromEntries((app.data?.access ?? []).map((a) => [a.key, a.label]));

  // Writes that may run without asking: the rest of them ask first.
  const free = data.tools.filter((t) => t.kind === "write" && t.allowed && !t.fixed);
  async function runs(next: string[]) {
    setError(null);
    const others = data!.tools.filter((t) => t.rule === "run" && !free.includes(t)).map((t) => t.name);
    const rules = Object.fromEntries([...others, ...next].map((tool) => [tool, "run"]));
    try {
      await api(`connections/${name}/write-rules`, { method: "PUT", json: { rules } });
      account.reload();
      onChange();
    } catch (err) {
      setError(errorText(err));
    }
  }

  return (
    <div className="space-y-2">
      <p className="text-sm">
        <span className="font-medium">{data.email}</span>
        <span className="text-muted"> · {data.access.map((k) => labels[k] ?? k).join(", ")}</span>
        {(app.data?.apps.length ?? 0) > 1 ? <span className="text-muted"> · through {app.data?.apps.find((a) => a.id === data.app)?.name ?? data.app}</span> : null}
      </p>
      <GoogleRoute name={name} route={data.route} refusal={data.rest_refusal} until={data.rest_until} hasAgent={(() => {
          const own = app.data?.apps.find((a) => a.id === (data.app ?? app.data?.apps[0]?.id));
          return Boolean(own?.made_for_ai || own?.agent_client_id);
        })()} usage={quota.data?.accounts.find((a) => a.connection === name)} onSwitch={() => setSwitching(true)} />
      {switching ? <GoogleConnect replace={name} initial={data.access} initialApp={data.app ?? ""} agent onAdded={() => { setSwitching(false); account.reload(); quota.reload(); onChange(); }} /> : null}
      <Details label="Tools and approvals">
        <div className="space-y-3">
          {free.length ? (
            <CheckList
              legend="Writes that run without asking"
              hint="A ticked one runs and is logged; you're not asked. The rest ask you first."
              align="start"
              items={free.map((t) => ({
                key: t.name,
                text: `${t.name} ${t.description}`,
                label: (
                  <span>
                    <code>{t.name}</code>
                    <span className="block text-xs text-muted">{t.description}</span>
                  </span>
                ),
              }))}
              selected={free.filter((t) => t.rule === "run").map((t) => t.name)}
              onChange={(next) => void runs(next)}
            />
          ) : null}
          <ul className="space-y-2">
            {data.tools
              .filter((t) => !free.includes(t))
              .map((t) => (
                <li key={t.name} className="text-sm">
                  <div className="flex flex-wrap items-center gap-2">
                    <code>{t.name}</code>
                    {t.kind === "read" ? <Badge tone="good">Reads</Badge> : null}
                    {!t.allowed ? <Badge>Not given</Badge> : null}
                  </div>
                  <p className="text-xs text-muted">{t.description}</p>
                  {t.kind === "write" && t.allowed && t.fixed ? <p className="text-xs text-muted">Always asks you first.{t.why ? ` ${t.why}` : ""}</p> : null}
                </li>
              ))}
          </ul>
        </div>
      </Details>
      {changing ? (
        <GoogleConnect replace={name} initial={data.access} initialApp={data.app ?? ""} agent={data.route === "mcp"} onAdded={() => { setChanging(false); account.reload(); onChange(); }} />
      ) : (
        <Button kind="ghost" onClick={() => setChanging(true)}>
          Change access or sign in again
        </Button>
      )}
      {error ? <Alert>{error}</Alert> : null}
    </div>
  );
}

/** Which way an account's agents reach Google: Google's own servers (and today's quota), or
 * the app's own tools, with the date Google's rules close them to agents and the switch. */
function GoogleRoute({
  name,
  route,
  refusal,
  until,
  hasAgent,
  usage,
  onSwitch,
}: {
  name: string;
  route: "mcp" | "rest";
  refusal: string | null;
  until: string;
  hasAgent: boolean;
  usage?: { today: Record<string, number>; limit: number; warn: boolean; resets_at: string };
  onSwitch: () => void;
}) {
  if (route === "mcp") {
    const used = Object.entries(usage?.today ?? {});
    return (
      <div className="space-y-1 text-sm">
        <Badge tone="good">On Google&apos;s own servers</Badge>
        <p className="text-xs text-muted">
          {used.length ? `Today, for this account's Google app: ${used.map(([product, n]) => `${product} ${n.toLocaleString()} of ${(usage?.limit ?? 5000).toLocaleString()}`).join(", ")}. ` : "Nothing sent to Google today. "}
          Google&apos;s free limit is 5,000 requests a day per product, shared by every account on the same Google app; it starts again at midnight Pacific. More than that is Google&apos;s paid tier, on the same Google Cloud project.
        </p>
        {usage?.warn ? <Alert tone="warn">Over 80% of today&apos;s Google limit is used for this account&apos;s Google app.</Alert> : null}
      </div>
    );
  }
  const date = new Date(until).toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
  return (
    <div className="space-y-2 text-sm">
      {refusal ? <Alert tone="warn">AI agents can&apos;t use this account until it&apos;s switched to Google&apos;s own servers (Google&apos;s rules{new Date() < new Date(until) ? "; this computer was set up after they came" : ""}).</Alert> : <p className="text-xs text-muted">Agents use Ringkeeper&apos;s own Google tools on this account until {date}. After that Google&apos;s rules send them to Google&apos;s own servers: switch before then. It keeps the account&apos;s name, client and Google app.</p>}
      {hasAgent ? (
        <Button kind={refusal ? "primary" : "secondary"} onClick={onSwitch}>
          Switch to Google&apos;s servers
        </Button>
      ) : (
        <p className="text-xs text-muted">
          First add the AI-agent client to its Google app: <Link href="/settings#developer-apps" className="text-accent underline">Settings › Developer apps</Link>. Then switch {name} here in one click.
        </p>
      )}
    </div>
  );
}
