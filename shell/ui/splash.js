// What the window shows while Ringkeeper's background service isn't ready.
// The shell sets the state in the address's #fragment.
const STATES = {
  starting: ["Starting Ringkeeper…", "This takes a few seconds.", false],
  restarting: ["Ringkeeper stopped unexpectedly", "Starting it again…", false],
  failed: [
    "Ringkeeper couldn't start",
    "It keeps stopping. Press Try again. If it still fails, report the problem and include logs\\backend.log from Ringkeeper's data folder (%LOCALAPPDATA%\\Ringkeeper).",
    true,
  ],
  slow: [
    "Ringkeeper couldn't start in time",
    "It was still starting after 10 minutes. Close some other apps or restart the computer, then press Try again. If it still fails, report the problem and include logs\\backend.log from Ringkeeper's data folder (%LOCALAPPDATA%\\Ringkeeper).",
    true,
  ],
  stopping: ["Stopping Ringkeeper…", "Finishing up. This window closes when it's done.", false],
  updating: ["Updating Ringkeeper…", "It opens again when the new version is installed. Your data stays as it is.", false],
};

// A start is left to finish, which can take minutes on a busy computer: say so.
const TAKING_LONGER_AFTER = 20_000;
const TAKING_LONGER = "This is taking longer than usual. The computer may be busy or low on memory. Leave Ringkeeper open and it will keep trying.";
let longer;

function show() {
  const asked = location.hash.slice(1);
  const name = Object.hasOwn(STATES, asked) ? asked : "starting";
  const [title, detail, retry] = STATES[name];
  clearTimeout(longer);
  if (name === "starting" || name === "restarting") {
    longer = setTimeout(() => {
      document.getElementById("detail").textContent = TAKING_LONGER;
    }, TAKING_LONGER_AFTER);
  }
  document.getElementById("title").textContent = title;
  document.getElementById("detail").textContent = detail;
  document.getElementById("retry").hidden = !retry;
}

document.getElementById("retry").addEventListener("click", () => {
  location.hash = "starting";
  window.__TAURI__?.core.invoke("retry");
});
window.addEventListener("hashchange", show);
show();
