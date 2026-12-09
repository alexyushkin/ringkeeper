"use client";

import { useEffect, useState } from "react";

import { type LibraryConnection, type RemoteService, serviceName } from "@/components/connection-library";
import { Button } from "@/components/ui";
import { useApi } from "@/lib/client/api";
import { clientName } from "@/lib/client/scope";
import { type Answer, feedbackMailto, remember, shouldAsk } from "@/lib/feedback";

/** The service a connection is: its own server, a business system or a built-in kind. */
function serviceKey(connection: LibraryConnection): string {
  const { remote, vendor } = connection.config as { remote?: unknown; vendor?: unknown };
  if (typeof remote === "string" && remote) return remote;
  if (connection.type === "vendor" && typeof vendor === "string" && vendor) return vendor;
  return connection.type;
}

function how(connection: LibraryConnection): string {
  if (typeof connection.config.remote === "string") return "its own server";
  if (connection.type === "vendor") return "its API, through Ringkeeper";
  return "built into Ringkeeper";
}

function system(): string {
  if (typeof navigator === "undefined") return "unknown";
  const agent = navigator.userAgent;
  return /Windows/.test(agent) ? "Windows" : /Mac OS X/.test(agent) ? "macOS" : /Linux/.test(agent) ? "Linux" : "another system";
}

/**
 * After the first connection to a service: did it work? Either answer opens an email to read and
 * send (nothing is sent by itself, and the client's name is left out); asked once per service.
 */
export function DidItWork({ connection, status }: { connection: LibraryConnection | undefined; status: string }) {
  const services = useApi<RemoteService[]>("remote-services");
  const about = useApi<{ version: string }>("about");
  const key = connection ? serviceKey(connection) : "";
  const [asking, setAsking] = useState(false);
  useEffect(() => {
    setAsking(Boolean(connection) && !connection?.config.demo && shouldAsk(key, typeof window === "undefined" ? undefined : window.localStorage));
  }, [connection, key]);
  if (!asking || !connection) return null;
  const name = serviceName(connection, services.data ?? []);

  function answer(given: Answer) {
    remember(key, given, window.localStorage);
    setAsking(false);
    if (given === "skipped" || !connection) return;
    window.location.href = feedbackMailto({
      worked: given === "worked",
      service: name,
      how: how(connection),
      status,
      clientName: connection.shared ? "" : clientName(connection.owner),
      version: about.data?.version ?? "unknown",
      system: system(),
    });
  }

  return (
    <div className="space-y-2 rounded-xl bg-sunken p-3">
      <p className="text-sm">
        <span className="font-medium">Did connecting {name} work?</span> Either answer opens an email to the maker of Ringkeeper, for you to read and send. It says which service and what the test said, never the client&apos;s name.
      </p>
      <div className="flex flex-wrap gap-2">
        <Button onClick={() => answer("worked")}>Yes, it worked</Button>
        <Button onClick={() => answer("problem")}>No, there&apos;s a problem</Button>
        <Button kind="ghost" onClick={() => answer("skipped")}>
          Don&apos;t ask about {name}
        </Button>
      </div>
    </div>
  );
}
