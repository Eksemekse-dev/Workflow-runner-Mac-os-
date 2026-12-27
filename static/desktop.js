import RFB from "./novnc/core/rfb.js";

const $ = (id) => document.getElementById(id);
const screen = $("screen"), status = $("desktop-status"), login = $("desktop-login");
let rfb = null;

function connected(on) {
  $("desktop-connect").classList.toggle("hidden", on);
  $("desktop-disconnect").classList.toggle("hidden", !on);
  screen.classList.toggle("on", on);
  if (!on) { login.classList.add("hidden"); $("desktop-controls").classList.add("hidden"); releaseAll(); }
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
    $("desktop-controls").classList.remove("hidden");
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
  status.textContent = "Logowanie…";
  if (rfb) rfb.sendCredentials({username: $("vnc-user").value, password: $("vnc-pass").value});
  $("vnc-pass").value = "";
});
/* klawiatura */
const mods = new Set();
function releaseMods() {
  mods.forEach(code => rfb && rfb.sendKey(code, null, false));
  mods.clear();
  document.querySelectorAll("[data-mod]").forEach(b => b.classList.remove("primary"));
}
function press(code) {
  if (!rfb) return;
  rfb.sendKey(code, null);
  releaseMods();  // ⌘/⌥/Ctrl/⇧ działają na jeden następny klawisz
}
function type(text) {
  for (const char of text) {
    const code = char.codePointAt(0);
    press(char === "\n" ? 65293 : code < 256 ? code : 0x01000000 + code);
  }
}
$("desktop-keys").addEventListener("submit", (event) => {
  event.preventDefault();
  type($("desktop-text").value);
  $("desktop-text").value = "";
});
document.querySelectorAll("[data-key]").forEach(button =>
  button.addEventListener("click", () => press(Number(button.dataset.key))));
document.querySelectorAll("[data-mod]").forEach(button =>
  button.addEventListener("click", () => {
    if (!rfb) return;
    const code = Number(button.dataset.mod), down = !mods.has(code);
    down ? mods.add(code) : mods.delete(code);
    button.classList.toggle("primary", down);
    rfb.sendKey(code, null, down);
  }));
// Pisanie na żywo: pole trzyma spację-wypełniacz, żeby ⌫ też wywoływał zdarzenie na telefonie.
const live = $("live-keyboard");
let composing = false;
function flushLive() {
  if (live.value.length < 1) press(65288);
  else type(live.value.slice(1));
  live.value = " ";
}
live.addEventListener("focus", () => { live.value = " "; });
live.addEventListener("blur", () => { live.value = ""; });
live.addEventListener("compositionstart", () => { composing = true; });
live.addEventListener("compositionend", () => { composing = false; flushLive(); });
live.addEventListener("input", () => { if (!composing) flushLive(); });
live.addEventListener("keydown", (event) => {
  const special = {Enter: 65293, Tab: 65289, Escape: 65307, ArrowLeft: 65361, ArrowUp: 65362, ArrowRight: 65363, ArrowDown: 65364};
  if (special[event.key]) { event.preventDefault(); press(special[event.key]); }
});

/* mysz */
const pad = $("touchpad");
const marker = document.createElement("div");
marker.className = "pointer-marker hidden";
document.body.append(marker);
let pointer = null, held = 0, last = null, travelled = 0;

function send(mask) {
  // noVNC nie ma publicznego API myszy, więc wysyłamy komunikat protokołu bezpośrednio.
  if (rfb && pointer) RFB.messages.pointerEvent(rfb._sock, Math.round(pointer.x), Math.round(pointer.y), mask);
}
function move(dx, dy) {
  const canvas = screen.querySelector("canvas");
  if (!rfb || !canvas) return;
  pointer = pointer || {x: canvas.width / 2, y: canvas.height / 2};
  pointer.x = Math.max(0, Math.min(canvas.width - 1, pointer.x + dx));
  pointer.y = Math.max(0, Math.min(canvas.height - 1, pointer.y + dy));
  send(held);
  const box = canvas.getBoundingClientRect();
  marker.style.left = (box.left + window.scrollX + pointer.x * box.width / canvas.width) + "px";
  marker.style.top = (box.top + window.scrollY + pointer.y * box.height / canvas.height) + "px";
  marker.classList.remove("hidden");
}
function click(mask) {
  move(0, 0);
  send(held | mask);
  send(held);
  releaseMods();
}
function releaseAll() {
  mods.clear();
  document.querySelectorAll("[data-mod], [data-drag]").forEach(b => b.classList.remove("primary"));
  held = 0; pointer = null;
  marker.classList.add("hidden");
}
pad.addEventListener("pointerdown", (event) => {
  pad.setPointerCapture(event.pointerId);
  last = {x: event.clientX, y: event.clientY};
  travelled = 0;
});
pad.addEventListener("pointermove", (event) => {
  if (!last) return;
  const dx = event.clientX - last.x, dy = event.clientY - last.y;
  travelled += Math.abs(dx) + Math.abs(dy);
  const speed = 2 + Math.min(4, Math.hypot(dx, dy) / 6);  // szybki ruch = dalej
  move(dx * speed, dy * speed);
  last = {x: event.clientX, y: event.clientY};
});
pad.addEventListener("pointerup", () => {
  if (last && travelled < 6) click(1);
  last = null;
});
pad.addEventListener("pointercancel", () => { last = null; });
document.querySelectorAll("[data-click]").forEach(button =>
  button.addEventListener("click", () => click(Number(button.dataset.click))));
document.querySelector("[data-double]").addEventListener("click", () => { click(1); click(1); });
document.querySelector("[data-drag]").addEventListener("click", (event) => {
  held = held ? 0 : 1;
  event.currentTarget.classList.toggle("primary", !!held);
  move(0, 0);
});
document.querySelectorAll(".tab").forEach(tab => tab.addEventListener("click", () => marker.classList.add("hidden")));
