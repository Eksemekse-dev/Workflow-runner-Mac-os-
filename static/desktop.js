import RFB from "./novnc/core/rfb.js";

const $ = (id) => document.getElementById(id);
const screen = $("screen"), status = $("desktop-status"), login = $("desktop-login");
let rfb = null;

function connected(on) {
  $("desktop-connect").classList.toggle("hidden", on);
  $("desktop-disconnect").classList.toggle("hidden", !on);
  screen.classList.toggle("on", on);
  if (!on) { login.classList.add("hidden"); $("desktop-keys").classList.add("hidden"); }
}

async function connect() {
  const response = await fetch("/api/desktop/ticket", {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"});
  const {ticket} = await response.json();
  const scheme = location.protocol === "https:" ? "wss://" : "ws://";
  status.textContent = "Łączenie…";
  connected(true);
  const session = new RFB(screen, scheme + location.host + "/ws/desktop?ticket=" + encodeURIComponent(ticket));
  rfb = session;
  session.scaleViewport = true;
  session.addEventListener("credentialsrequired", async () => {
    status.textContent = "Zaloguj się na konto Maca.";
    if (!$("vnc-user").value) {
      const info = await (await fetch("/api/connection")).json();
      $("vnc-user").value = info.username || "";
    }
    login.classList.remove("hidden");
  });
  session.addEventListener("connect", () => {
    status.textContent = "Połączono.";
    login.classList.add("hidden");
    $("desktop-keys").classList.remove("hidden");
  });
  session.addEventListener("securityfailure", () => { session.failed = "Błędne dane logowania."; });
  session.addEventListener("disconnect", (event) => {
    if (rfb !== session) return;
    status.textContent = session.failed || (event.detail.clean ? "Rozłączono."
      : "Nie udało się połączyć. Sprawdź, czy na Macu włączone jest Udostępnianie ekranu.");
    rfb = null;
    screen.replaceChildren();
    connected(false);
  });
}

$("desktop-connect").addEventListener("click", () => connect().catch(e => { status.textContent = e.message; connected(false); }));
$("desktop-disconnect").addEventListener("click", () => rfb && rfb.disconnect());
$("desktop-full").addEventListener("click", () => {
  const box = $("screen-box");
  if (box.requestFullscreen) box.requestFullscreen();
  else status.textContent = "Ta przeglądarka nie obsługuje pełnego ekranu.";
});
login.addEventListener("submit", (event) => {
  event.preventDefault();
  if (rfb) rfb.sendCredentials({username: $("vnc-user").value, password: $("vnc-pass").value});
  $("vnc-pass").value = "";
});
$("desktop-keys").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!rfb) return;
  for (const char of $("desktop-text").value) {
    const code = char.codePointAt(0);
    rfb.sendKey(code < 256 ? code : 0x01000000 + code, null);
  }
  $("desktop-text").value = "";
});
document.querySelectorAll("#desktop-keys [data-key]").forEach(button =>
  button.addEventListener("click", () => rfb && rfb.sendKey(Number(button.dataset.key), null)));
