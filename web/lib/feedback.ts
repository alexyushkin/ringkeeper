// "Did it work?" after the first connection to a service: asked once per service, and either
// answer opens an email the owner reads and chooses to send. Nothing is sent by itself, and the
// client's name never goes in it.

export const FEEDBACK_EMAIL = "alexey@yushkin.us";
const ASKED = "ringkeeper.didItWork."; // + the service's key, in this browser

export type Answer = "worked" | "problem" | "skipped";

export interface Store {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

/** Whether to ask about this service: only until it's answered (or skipped) once. */
export function shouldAsk(service: string, store: Store | undefined): boolean {
  if (!service || !store) return false;
  try {
    return store.getItem(ASKED + service) === null;
  } catch {
    return false; // storage turned off: don't ask every time
  }
}

export function remember(service: string, answer: Answer, store: Store | undefined): void {
  try {
    store?.setItem(ASKED + service, answer);
  } catch {
    // storage turned off: nothing to remember it in
  }
}

/** The email either answer opens: the service, how it connects, the result, the test's words
 * with the client's name taken out, and the app's version. */
export function feedbackMailto(input: { worked: boolean; service: string; how: string; status: string; clientName: string; version: string; system: string }, email = FEEDBACK_EMAIL): string {
  const name = input.clientName.trim();
  const scrub = (text: string) => (name ? text.split(name).join("[client]") : text);
  const subject = input.worked ? `Ringkeeper: ${input.service} worked` : `Ringkeeper: a problem with ${input.service}`;
  const body = [
    `Tool: ${input.service}`,
    `How it connects: ${input.how}`,
    `Result: ${input.worked ? "Worked" : "Had a problem"}`,
    `Test in Ringkeeper: ${scrub(input.status || "not tested").slice(0, 500)}`,
    `Ringkeeper ${input.version} on ${input.system}`,
    "",
    ...(input.worked ? ["Anything else (optional): ", ""] : ["What happened: ", "", "What you expected: ", ""]),
  ].join("\r\n");
  return `mailto:${email}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
}
