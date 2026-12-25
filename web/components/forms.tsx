"use client";

import { useEffect, useState } from "react";

import { Alert, Button, Details, Field, Select, TextArea } from "@/components/ui";
import { api, useApi } from "@/lib/client/api";
import { DESKTOP } from "@/lib/client/routes";
import { canPickFolder, pickFolder } from "@/lib/client/shell";
import { clientName, useScope } from "@/lib/client/scope";
import { AUTONOMY, slugify } from "@/lib/client/words";

export interface ProjectData {
  title: string;
  name: string;
  owner: string;
  description: string;
  aliases: string[];
  repo_url: string | null;
  workspace_path: string | null;
  autonomy: string;
  web?: boolean | null; // its tasks can use the web; null: the default
  web_allowed?: boolean; // what it is now
  checks: string[];
  models: Record<string, string>;
}

/** Web access, apart from autonomy: unset, on for your own projects and off for a client's. */
const WEB: [string, string][] = [
  ["", "Default: on for your own projects, off for a client's"],
  ["on", "On: tasks can look things up on the web"],
  ["off", "Off: tasks can't use the web"],
];

/** What adding a project answers. On the desktop: the folder it got. */
export interface ProjectSaved {
  name: string;
  folder?: string;
  created?: boolean;
  git?: boolean;
}

const lines = (text: string) => text.split("\n").map((l) => l.trim()).filter(Boolean);

/** Create (no `existing`) or edit a project. */
export function ProjectForm({ existing, client: forClient, onSaved }: { existing?: ProjectData; client?: string; onSaved: (name: string, saved?: ProjectSaved) => void }) {
  const [client, setClient] = useState(clientName(existing?.owner ?? forClient ?? ""));
  const [title, setTitle] = useState(existing?.title ?? "");
  const [description, setDescription] = useState(existing?.description ?? "");
  const [aliases, setAliases] = useState((existing?.aliases ?? []).join(", "));
  const [folder, setFolder] = useState(existing?.workspace_path ?? "");
  const [repo, setRepo] = useState(existing?.repo_url ?? "");
  const [autonomy, setAutonomy] = useState(existing?.autonomy ?? "standard");
  const [web, setWeb] = useState(existing?.web == null ? "" : existing.web ? "on" : "off");
  const [checks, setChecks] = useState((existing?.checks ?? []).join("\n"));
  const [models, setModels] = useState(
    Object.entries(existing?.models ?? {})
      .map(([k, v]) => `${k}=${v}`)
      .join("\n"),
  );
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const scope = useScope();
  const name = existing ? existing.name : slugify(title);
  // Desktop: any folder on this computer; left empty, a new one in the workspaces folder.
  const root = useApi<{ workspaces_root?: string | null }>(DESKTOP && !existing ? "setup/status" : null).data?.workspaces_root;
  const newFolder = root && name ? `${root}${root.includes("\\") ? "\\" : "/"}${name}` : "";
  const [browse, setBrowse] = useState(false);
  useEffect(() => setBrowse(canPickFolder()), []);

  async function chooseFolder() {
    setError(null);
    try {
      const picked = await pickFolder("Choose the project's folder", folder.trim() || root || undefined);
      if (picked) setFolder(picked);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function save(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    const body = {
      title: title.trim(),
      owner: client.trim(), // the client's name (or slug); a new one is created as typed
      description,
      aliases: aliases.split(",").map((a) => a.trim()).filter(Boolean),
      workspace_path: folder.trim() || null,
      repo_url: repo.trim() || null,
      autonomy,
      web: web === "" ? null : web === "on",
      checks: lines(checks),
      models: Object.fromEntries(lines(models).map((l) => l.split("=").map((p) => p.trim()) as [string, string])),
    };
    try {
      if (existing) {
        await api(`projects/${existing.name}`, { method: "PATCH", json: body });
        scope.reloadClients(); // its name may be new
        onSaved(name);
      } else {
        const saved = await api<ProjectSaved>("projects", { json: { name, ...body } });
        scope.reloadClients(); // a new client is one now
        onSaved(name, saved);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={save} className="space-y-4">
      <div className="grid gap-4 md:grid-cols-2">
      <Field label="Client" value={client} onChange={setClient} placeholder="Granite Inkworks LLC" hint="Who this work is for. Projects of different clients never share a task." required />
      <Field
        label="Project name"
        value={title}
        onChange={setTitle}
        placeholder="graniteink.example website"
        hint={name ? "As it shows everywhere in Ringkeeper." : "Use at least one letter or number."}
        required
      />
      <Field label="Other names people use" value={aliases} onChange={setAliases} placeholder="graniteink site, the company site" hint="Separate with commas." />
      </div>
      <TextArea label="What is it?" value={description} onChange={setDescription} rows={2} hint="One or two sentences. This helps Ringkeeper send requests to the right project." />
      <div className="grid gap-4 md:grid-cols-2">
      {DESKTOP ? (
        <div className="space-y-1">
          <div className="flex items-end gap-2">
            <div className="flex-1">
              <Field label="Folder" value={folder} onChange={setFolder} placeholder={newFolder} />
            </div>
            {browse ? <Button onClick={chooseFolder}>Browse…</Button> : null}
          </div>
          <p className="text-xs text-muted">
            {existing ? "Any folder on this computer. Ringkeeper makes it if it's missing." : "Any folder on this computer. Leave it empty for a new folder named after the project."}
          </p>
        </div>
      ) : (
        <Field label="Folder" value={folder} onChange={setFolder} placeholder="graniteink-web" hint="Where the project's files are, inside Ringkeeper's workspaces folder." />
      )}
      <Select
        label="How independently it works"
        value={autonomy}
        onChange={setAutonomy}
        options={Object.entries(AUTONOMY).map(([k, [label, help]]) => [k, `${label}: ${help}`])}
      />
      <Select label="Web access" value={web} onChange={setWeb} options={WEB} />
      </div>
      <Details>
        <div className="space-y-4">
          <Field label="Repository (optional)" value={repo} onChange={setRepo} placeholder="https://github.com/graniteink/website" />
          <TextArea label="Checks to run after each change" value={checks} onChange={setChecks} hint="For code projects: a command that checks the work, one per line, like python -m pytest -q" />
          <TextArea label="Model overrides" value={models} onChange={setModels} hint="One per line: architect=…, worker=…, low=…, medium=…, high=…" />
        </div>
      </Details>
      {error ? <Alert>{error}</Alert> : null}
      <Button type="submit" kind="primary" busy={busy} disabled={!client || !name}>
        {existing ? "Save" : "Add project"}
      </Button>
    </form>
  );
}

export interface ConnectionData {
  name: string;
  type: string;
  env: string;
  owner: string;
  shared?: boolean; // a shared tool: any client's projects can use it
  all_projects?: boolean; // ...and every project gets it, new ones too
  except_clients?: string[]; // ...except these clients' projects
  except_projects?: string[]; // ...and these projects
  never?: string[]; // Never run these: its tools that never run, whatever is approved
  reach?: string; // "All projects except Acme (client), Website", or "All Acme projects"
  base_url: string | null;
  config: { preview?: string; [key: string]: unknown };
  secret_stored: boolean;
  holds_account?: boolean; // it signs in to an account or holds a key
  projects: string[];
  last_test_at: string | null;
  last_test_ok: boolean | null;
  last_test_message: string | null;
}

export { ConnectionForm, SERVICES } from "@/components/connection-form";

export function TestButton({ name, onDone }: { name: string; onDone?: (ok: boolean, message: string) => void }) {
  const [result, setResult] = useState<{ ok: boolean; message: string } | null>(null);
  const [busy, setBusy] = useState(false);
  async function run() {
    setBusy(true);
    try {
      const outcome = await api<{ ok: boolean; message: string }>(`connections/${name}/test`, { method: "POST" });
      setResult(outcome);
      onDone?.(outcome.ok, outcome.message);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setResult({ ok: false, message });
      onDone?.(false, message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="space-y-2">
      <Button onClick={run} busy={busy}>
        Test connection
      </Button>
      {result ? <Alert tone={result.ok ? "good" : "bad"}>{result.message}</Alert> : null}
    </div>
  );
}
