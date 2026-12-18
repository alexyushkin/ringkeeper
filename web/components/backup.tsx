"use client";

import { useEffect, useState } from "react";

import { Alert, Button, Card, Field, Spinner, Toggle, useNamedHere } from "@/components/ui";
import Link from "@/components/link";
import { GoogleConnect } from "@/components/google";
import { api, useApi } from "@/lib/client/api";
import { canPickFolder, pickFolder } from "@/lib/client/shell";

/** A synced folder (OneDrive, Google Drive, Dropbox, iCloud Drive): its app uploads what's
 * written there. Ringkeeper only writes the file. */
interface Place {
  service: string;
  label: string;
  root: string;
  folder: string;
  note: string | null; // its app isn't running: nothing uploads until it is
}

/** Google Drive (services.backup_drive): the account chosen, and the last upload. */
interface Drive {
  connection: string | null;
  last: string | null;
  link: string | null;
  error: string | null;
  uploading: string | null; // when the upload running now started
  file: string | null; // the last file uploaded
}

/** The newest backup on this computer: what Upload now sends. */
interface Newest {
  name: string;
  at: string;
}

/** One of the owner's own Google accounts (shared, or their own client's): never a client's. */
interface GoogleAccount {
  name: string;
  title: string;
  shared: boolean;
  owner: string;
  ready: boolean; // has "Drive: files Ringkeeper creates"
  access: string[];
}

interface Info {
  default_folder: string;
  auto: { enabled: boolean; folder: string; keep: number; last: string | null; last_error: string | null };
  synced: Place[];
  drive: Drive;
  google: GoogleAccount[];
  newest: Newest | null;
}

/** What a backup folder means for a lost computer (GET desktop/backup/folder). */
interface Checked {
  folder: string;
  synced: string | null;
  service: string | null;
  note: string | null;
  same_disk: boolean;
  backed_up_elsewhere: boolean;
  warning: string | null;
}

const ELSEWHERE = "I back this folder up another way (iDrive, Backblaze, Time Machine...)";
const NO_SYNCED =
  "No synced folder (OneDrive, Google Drive, Dropbox, iCloud Drive) is signed in on this computer. Choose a folder on another drive, or one a backup tool already covers and say so below.";
const MARKED = "rk-backup-elsewhere"; // one card marked a folder: the others check again
const KEEP_PASSWORD = "You need it on the new computer, and it can't be recovered: keep it in a password manager.";

interface Preview {
  created_at: string;
  app_version: string;
  clients: string[];
  projects: { name: string; client: string; folder: string | null; folder_here: boolean }[];
  connections: { name: string; client: string; type: string }[];
  secrets: number;
  agents: number;
  routines: number;
  tasks: number;
  restarting?: boolean;
}

/** "...: ConnectError" ends a sentence before the next one starts. */
function sentence(text: string): string {
  return /[.!?]$/.test(text.trim()) ? text.trim() : `${text.trim()}.`;
}

function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** Settings › Backup (desktop): one password-protected file with everything, restoring
 * it on another computer, and weekly automatic backups. */
export function BackupSettings() {
  const info = useApi<Info>("desktop/backup");
  if (!info.data) return null;
  return (
    <div className="space-y-4">
      <p className="text-sm text-muted">
        A backup is one file with your clients, projects, connections and their keys, agents, routines, settings and history, locked with a password you choose. Project folders aren&apos;t in it: they stay where they are, and a restored project points to the same folder path.
      </p>
      <p className="text-sm text-muted">
        To restore on a new computer after this one is lost, the backup has to be somewhere else too. Choose a synced folder (OneDrive, Google Drive, Dropbox, iCloud Drive) or another drive. The default folder, <span className="font-mono text-xs break-all">{info.data.default_folder}</span>, is in Documents, so most backup tools already include it.
      </p>
      <Export defaultFolder={info.data.default_folder} synced={info.data.synced} drive={info.data.drive} onSaved={info.reload} />
      <Restore />
      <Automatic info={info.data} onSaved={info.reload} />
      <ToDrive info={info.data} onSaved={info.reload} />
    </div>
  );
}

/** The backup folder: typed, Browse, or one click for a synced folder; and under it what
 * that folder means if this computer is lost. */
function FolderField({ value, onChange, placeholder, synced }: { value: string; onChange: (v: string) => void; placeholder: string; synced: Place[] }) {
  const [browse, setBrowse] = useState(false);
  useEffect(() => setBrowse(canPickFolder()), []);
  return (
    <div className="space-y-2">
      <div className="flex items-end gap-2">
        <div className="min-w-0 flex-1">
          <Field label="Folder" value={value} onChange={onChange} placeholder={placeholder} />
        </div>
        {browse ? (
          <Button
            onClick={async () => {
              const picked = await pickFolder("Choose the folder for backups", value || placeholder);
              if (picked) onChange(picked);
            }}
          >
            Browse…
          </Button>
        ) : null}
      </div>
      {synced.length ? (
        <div className="flex flex-wrap items-center gap-2">
          {synced.map((place) => (
            <Button key={place.root} onClick={() => onChange(place.folder)}>
              Use {place.label}
            </Button>
          ))}
        </div>
      ) : (
        <p className="text-xs text-muted">{NO_SYNCED}</p>
      )}
      <FolderCheck folder={value.trim() || placeholder} />
    </div>
  );
}

/** Whether a backup there outlives this computer: the same-disk warning, until the owner
 * says they back that folder up another way. */
function FolderCheck({ folder }: { folder: string }) {
  const [checked, setChecked] = useState<Checked | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [again, setAgain] = useState(0);
  useEffect(() => {
    const recheck = () => setAgain((n) => n + 1);
    window.addEventListener(MARKED, recheck);
    return () => window.removeEventListener(MARKED, recheck);
  }, []);
  useEffect(() => {
    let current = true;
    const timer = setTimeout(() => {
      api<Checked>(`desktop/backup/folder?folder=${encodeURIComponent(folder)}`).then(
        (found) => {
          if (current) setChecked(found);
        },
        () => {
          if (current) setChecked(null); // a half-typed path: nothing to say yet
        },
      );
    }, 400);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [folder, again]);
  if (!checked || checked.folder !== folder) return null;
  if (checked.synced) {
    return (
      <div className="space-y-1 text-xs text-muted">
        <p>
          Backups go to <span className="font-mono break-all">{checked.folder}</span>.
        </p>
        <p>{checked.service} uploads this folder for you.</p>
        {checked.note ? <Alert tone="warn">{checked.note}</Alert> : null}
      </div>
    );
  }
  if (!checked.same_disk) return null; // another drive: it outlives this one
  const mark = (backedUp: boolean) => {
    setChecked({ ...checked, backed_up_elsewhere: backedUp }); // ticked at once; the check follows
    void api("desktop/backup/elsewhere", { method: "PUT", json: { folder, backed_up: backedUp } }).then(
      () => window.dispatchEvent(new Event(MARKED)),
      (err: unknown) => setError(message(err)),
    );
  };
  return (
    <div className="space-y-2">
      {checked.backed_up_elsewhere ? (
        <p className="text-xs text-muted">
          You back up <span className="font-mono break-all">{checked.folder}</span> another way.
        </p>
      ) : checked.warning ? (
        <Alert tone="warn">{checked.warning}</Alert>
      ) : null}
      <label className="flex items-center gap-2 text-sm">
        <input type="checkbox" checked={checked.backed_up_elsewhere} onChange={(e) => mark(e.target.checked)} className="size-4 accent-[var(--color-accent)]" />
        {ELSEWHERE}
      </label>
      {error ? <Alert>{error}</Alert> : null}
    </div>
  );
}

function Export({ defaultFolder, synced, drive, onSaved }: { defaultFolder: string; synced: Place[]; drive: Drive; onSaved: () => void }) {
  const [password, setPassword] = useState("");
  // On while an account is chosen, unless switched off here.
  const [toDriveChoice, setToDrive] = useState<boolean | null>(null);
  const toDrive = toDriveChoice ?? Boolean(drive.connection);
  const [again, setAgain] = useState("");
  const [folder, setFolder] = useState("");
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function save() {
    setError(null);
    setSaved(null);
    if (password !== again) {
      setError("The two passwords don't match.");
      return;
    }
    setBusy(true);
    try {
      const done = await api<{ path: string; drive: Drive | null }>("desktop/backup/export", { json: { password, folder: folder || null, drive: toDrive && Boolean(drive.connection) } });
      setSaved(done.path);
      onSaved(); // Back up to Google Drive shows "Uploading..." and then how it went
      setPassword("");
      setAgain("");
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card anchor="backup-make" className="space-y-3">
      <h2 className="font-semibold">Make a backup</h2>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Password" type="password" value={password} onChange={setPassword} autoComplete="new-password" hint={`At least 8 characters. Without it, the backup can't be opened, by anyone. ${KEEP_PASSWORD}`} />
        <Field label="Password again" type="password" value={again} onChange={setAgain} autoComplete="new-password" />
      </div>
      <FolderField value={folder} onChange={setFolder} placeholder={defaultFolder} synced={synced} />
      {drive.connection ? <Toggle label="Upload it to Google Drive too" checked={toDrive} onChange={setToDrive} /> : null}
      <Button kind="primary" busy={busy} disabled={password.length < 8 || !again} onClick={save}>
        Save the backup
      </Button>
      {saved ? (
        <Alert tone="good">
          Saved to <span className="font-mono text-xs break-all">{saved}</span>. Keep it somewhere safe, and the password apart from it.
        </Alert>
      ) : null}
      {error ? <Alert>{error}</Alert> : null}
    </Card>
  );
}

function Restore() {
  const [file, setFile] = useState<File | null>(null);
  const [password, setPassword] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function send(path: string): Promise<Preview | null> {
    if (!file) return null;
    setError(null);
    setBusy(path);
    try {
      return await api<Preview>(`desktop/backup/${path}`, { method: "POST", body: file, contentType: "application/octet-stream", headers: { "x-backup-password": password } });
    } catch (err) {
      setError(message(err));
      return null;
    } finally {
      setBusy(null);
    }
  }

  const missing = (preview?.projects ?? []).filter((p) => p.folder && !p.folder_here);
  return (
    <Card anchor="backup-restore" className="space-y-3">
      <h2 className="font-semibold">Restore a backup</h2>
      <p className="text-sm text-muted">On a new computer, or to go back: pick the backup file (from your synced folder, or wherever you kept it) and type its password. You&apos;ll see what comes in before anything changes. A backup in Google Drive: download it from Drive in your browser first, then pick it here.</p>
      <label className="block text-sm font-medium">
        Backup file
        <input
          type="file"
          accept=".rkbackup"
          className="mt-1 block w-full text-sm"
          onChange={(event) => {
            setFile(event.target.files?.[0] ?? null);
            setPreview(null);
          }}
        />
      </label>
      <Field label="Its password" type="password" value={password} onChange={setPassword} autoComplete="off" />
      {!preview ? (
        <Button busy={busy === "preview"} disabled={!file || !password} onClick={async () => setPreview(await send("preview"))}>
          Show what&apos;s in it
        </Button>
      ) : null}
      {preview ? (
        <div className="space-y-2 rounded-xl bg-sunken p-3 text-sm">
          <p>
            Made {new Date(preview.created_at).toLocaleString()} by Ringkeeper {preview.app_version}.
          </p>
          <p>
            {preview.clients.length} client(s), {preview.projects.length} project(s), {preview.connections.length} connection(s) with {preview.secrets} saved key(s), {preview.agents} agent(s), {preview.routines} routine(s), {preview.tasks} task(s) of history.
          </p>
          {preview.projects.length ? (
            <ul className="list-disc space-y-1 pl-5">
              {preview.projects.map((p) => (
                <li key={p.name}>
                  {p.client} › {p.name}
                  {p.folder ? (
                    <span className={`ml-1 text-xs ${p.folder_here ? "text-muted" : "text-warn"}`}>
                      {p.folder_here ? `(folder found: ${p.folder})` : `(folder not on this computer: ${p.folder})`}
                    </span>
                  ) : null}
                </li>
              ))}
            </ul>
          ) : null}
          {missing.length ? <Alert tone="warn">Copy the missing project folders to this computer, then set each project&apos;s folder on its page.</Alert> : null}
          <Alert tone="warn">Restoring replaces everything Ringkeeper has on this computer with the backup. What&apos;s here now is kept beside it (ringkeeper.db.before-restore). Ringkeeper restarts to finish.</Alert>
          {done ? (
            <Alert tone="good">Restored. Ringkeeper is restarting; this window comes back in a moment.</Alert>
          ) : (
            <div className="flex flex-wrap gap-2">
              <Button kind="danger" busy={busy === "restore"} onClick={async () => setDone(Boolean(await send("restore")))}>
                Restore and restart
              </Button>
              <Button kind="ghost" onClick={() => setPreview(null)}>
                Cancel
              </Button>
            </div>
          )}
        </div>
      ) : null}
      {error ? <Alert>{error}</Alert> : null}
    </Card>
  );
}

function Automatic({ info, onSaved }: { info: Info; onSaved: () => void }) {
  const auto = info.auto;
  const [enabled, setEnabled] = useState(auto.enabled);
  // Home's "Turn on automatic backups" comes here with /run: the folder choice first.
  const { run } = useNamedHere("backup-auto");
  useEffect(() => {
    if (run) setEnabled(true);
  }, [run]);
  const [folder, setFolder] = useState(auto.folder);
  const [keep, setKeep] = useState(String(auto.keep));
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function save() {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await api("desktop/backup/auto", { method: "PUT", json: { enabled, folder, keep: Number(keep) || 4, password: password || null } });
      setPassword("");
      setNotice(
        enabled
          ? "Saved. The first one is made in a minute or so, then every week. Its password is stored only on this computer: keep it in a password manager, since you need it on a new one."
          : "Automatic backups are off.",
      );
      onSaved();
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card anchor="backup-auto" className="space-y-3">
      <h2 className="font-semibold">Automatic backups</h2>
      <Toggle label="Make a backup every week" checked={enabled} onChange={setEnabled} hint="Into a folder you choose, like one your cloud drive copies. Older ones are deleted, keeping the last few." />
      {enabled ? (
        <>
          <FolderField value={folder} onChange={setFolder} placeholder={info.default_folder} synced={info.synced} />
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Keep the last" type="number" value={keep} onChange={setKeep} hint="Between 1 and 52 backups. With a Google account that reads Gmail, Drive or other Workspace data, 4 at most (Google's rules for AI tools)." />
            <Field label={auto.enabled ? "New password (leave empty to keep it)" : "Password for these backups"} type="password" value={password} onChange={setPassword} autoComplete="new-password" hint={`Kept in Ringkeeper's vault on this computer only, so it can lock each backup. ${KEEP_PASSWORD}`} />
          </div>
        </>
      ) : null}
      <Button kind="primary" busy={busy} onClick={save}>
        Save
      </Button>
      {auto.last ? <p className="text-xs text-muted">Last one: {new Date(auto.last).toLocaleString()}.</p> : null}
      {auto.last_error ? <Alert>{auto.last_error} Check the folder, then save again.</Alert> : null}
      {notice ? <Alert tone="good">{notice}</Alert> : null}
      {error ? <Alert>{error}</Alert> : null}
    </Card>
  );
}

/** Settings › Backup › Google Drive: each backup also uploaded, locked with its password,
 * into a "Ringkeeper backups" folder in one of the owner's own Google accounts. */
function ToDrive({ info, onSaved }: { info: Info; onSaved: () => void }) {
  const drive = info.drive;
  const ready = info.google.filter((a) => a.ready);
  const missing = info.google.filter((a) => !a.ready);
  const [adding, setAdding] = useState<GoogleAccount | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function run(action: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await action();
      onSaved();
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  }
  const choose = (connection: string | null) => run(() => api("desktop/backup/drive", { method: "PUT", json: { connection } }));
  const uploadNow = () => run(() => api("desktop/backup/drive/upload", { method: "POST" }));
  // With weekly backups on, their password and folder; otherwise Make a backup, above.
  const backUpNow = () => {
    if (info.auto.enabled) return run(() => api("desktop/backup/now", { method: "POST" }));
    const card = document.getElementById("section-backup-make");
    card?.scrollIntoView({ behavior: "smooth", block: "start" });
    card?.querySelector<HTMLInputElement>('input[type="password"]')?.focus();
    return Promise.resolve();
  };
  const account = info.google.find((a) => a.name === drive.connection)?.title ?? drive.connection;

  return (
    <Card anchor="backup-drive" className="space-y-3">
      <h2 className="font-semibold">Back up to Google Drive</h2>
      <p className="text-sm text-muted">
        Each backup (the one you make and the weekly ones) is also uploaded, locked with its password, into a &quot;Ringkeeper backups&quot; folder Ringkeeper creates in your Drive. The last {info.auto.keep} are kept there, as here, and the copy on this computer is still saved. Only your own Google account (yours, not a client&apos;s) with &quot;Drive: files Ringkeeper creates&quot; can hold them.
      </p>
      {drive.connection ? (
        <div className="space-y-2 text-sm" data-drive>
          <p>
            Backups go to <b>{account}</b>.
          </p>
          {drive.uploading ? (
            <p className="flex items-center gap-2" role="status">
              <Spinner /> Uploading{info.newest ? ` ${info.newest.name}` : ""}...
            </p>
          ) : drive.last ? (
            <p role="status">
              Last upload {new Date(drive.last).toLocaleString()}
              {drive.file ? <span className="text-muted"> ({drive.file})</span> : null}
              {drive.link ? (
                <>
                  {" "}·{" "}
                  <a href={drive.link} target="_blank" rel="noreferrer" className="text-accent">
                    Open in Drive
                  </a>
                </>
              ) : null}
            </p>
          ) : info.newest ? (
            <p role="status">Nothing uploaded yet.</p>
          ) : (
            <div className="flex flex-wrap items-center gap-3" role="status">
              <span>The next backup will be uploaded.</span>
              <Button busy={busy} onClick={() => void backUpNow()}>
                Back up now
              </Button>
            </div>
          )}
          {drive.error && !drive.uploading ? <Alert>{sentence(drive.error)} The copy on this computer is saved.</Alert> : null}
          <div className="flex flex-wrap items-center gap-2">
            {info.newest ? (
              <Button busy={busy} disabled={Boolean(drive.uploading)} onClick={() => void uploadNow()}>
                Upload now
              </Button>
            ) : null}
            <Button kind="ghost" busy={busy} onClick={() => void choose(null)}>
              Stop uploading
            </Button>
          </div>
          {info.newest ? (
            <p className="text-xs text-muted">
              Upload now sends the newest backup on this computer: {info.newest.name}, made {new Date(info.newest.at).toLocaleString()}.
            </p>
          ) : null}
        </div>
      ) : ready.length ? (
        <div className="flex flex-wrap items-center gap-2">
          {ready.map((account) => (
            <Button key={account.name} busy={busy} onClick={() => void choose(account.name)}>
              Upload to {account.title}
            </Button>
          ))}
        </div>
      ) : null}
      {!drive.connection && !ready.length && missing.length ? (
        <div className="space-y-2 text-sm">
          <p className="text-muted">None of your Google accounts was given &quot;Drive: files Ringkeeper creates&quot;. Add it to one: you sign in on Google&apos;s page again.</p>
          {missing.map((account) => (
            <Button key={account.name} onClick={() => setAdding(account)}>
              Add Drive access to {account.title}
            </Button>
          ))}
        </div>
      ) : null}
      {!info.google.length ? (
        <p className="text-sm text-muted">
          There&apos;s no Google account of your own here yet. <Link href="/connections/new?kind=shared" className="text-accent">Add your Google account</Link> with &quot;Drive: files Ringkeeper creates&quot;, then come back.
        </p>
      ) : null}
      {adding ? (
        <GoogleConnect
          owner={adding.shared ? undefined : adding.owner}
          shared={adding.shared}
          replace={adding.name}
          initial={[...adding.access, "drive_files"]}
          onAdded={() => {
            setAdding(null);
            onSaved();
          }}
        />
      ) : null}
      {error ? <Alert>{error}</Alert> : null}
    </Card>
  );
}
