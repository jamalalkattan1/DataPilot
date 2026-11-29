/* Show / hide password: every password field gets an eye button. "Show password" reveals what was typed, "Hide password" masks it
   again. The value is never copied anywhere; only the input's type changes. Fields are masked again before their form is submitted,
   so a browser never offers to save or autofill a field as plain text. */
(function () {
  const EYE = '<svg class="icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Z"/><circle cx="12" cy="12" r="3"/></svg>';
  const EYE_OFF = '<svg class="icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 3l18 18"/><path d="M10.6 5.6A9.6 9.6 0 0 1 12 5.5c6 0 9.5 6.5 9.5 6.5a17 17 0 0 1-3 3.8M6.2 6.9C3.9 8.6 2.5 12 2.5 12S6 18.5 12 18.5c1.6 0 3-.4 4.2-1"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/></svg>';

  function setVisible(input, button, visible) {
    input.type = visible ? "text" : "password";
    button.setAttribute("aria-pressed", visible ? "true" : "false");
    const label = visible ? "Hide password" : "Show password";
    button.setAttribute("aria-label", label);
    button.title = label;
    button.innerHTML = visible ? EYE_OFF : EYE;
  }

  function enhance(input) {
    if (input.dataset.pwToggle) return;
    input.dataset.pwToggle = "1";
    const wrap = document.createElement("span");
    wrap.className = "pw-field";
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "pw-toggle";
    if (input.id) button.setAttribute("aria-controls", input.id);
    setVisible(input, button, false);
    button.addEventListener("click", () => {
      setVisible(input, button, input.type === "password");
      input.focus({ preventScroll: true });
    });
    wrap.appendChild(button);
    input.form?.addEventListener("submit", () => setVisible(input, button, false), true);
  }

  function run() { document.querySelectorAll('input[type="password"]').forEach(enhance); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", run);
  else run();
  window.DataPilotPasswordToggle = { enhance, run };
})();
