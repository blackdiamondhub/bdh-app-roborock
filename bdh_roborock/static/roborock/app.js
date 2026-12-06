(() => {
  "use strict";
  const root = document.querySelector(".starter");
  const button = root.querySelector("#device-control");
  const error = root.querySelector(".starter-error");
  const dialog = root.querySelector("#action-dialog");
  let current = null, busy = false, desired = null, healthy = false;

  function showError(message) {
    error.textContent = message;
    error.hidden = false;
  }
  function draw() {
    button.disabled = busy || !healthy || !current?.can_control;
    if (!current) return;
    root.querySelector("#device-name").textContent = current.name;
    root.querySelector(".starter-state").textContent = current.enabled ? "On" : "Off";
    button.textContent = current.enabled ? "Turn off" : "Turn on";
    root.querySelector(".starter-permission").textContent = current.can_control
      ? "Changes ask for confirmation." : "View only. An admin can allow guest control in hub settings.";
  }
  async function request(url, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch(url, {...options, signal:controller.signal, cache:"no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "The device request failed.");
      return data;
    } finally { clearTimeout(timeout); }
  }
  async function refresh() {
    if (busy) return;
    busy = true;
    draw();
    try {
      current = await request(root.dataset.stateUrl);
      healthy = true;
      error.hidden = true;
    } catch (failure) {
      healthy = false;
      showError("Status unavailable. " + (current ? "Showing last known state. " : "") + failure.message);
    } finally {
      busy = false;
      root.querySelector(".starter-card").setAttribute("aria-busy","false");
      draw();
    }
  }
  button.addEventListener("click", () => {
    if (button.disabled) return;
    desired = !current.enabled;
    root.querySelector(".starter-confirm-detail").textContent =
      `Turn ${desired ? "on" : "off"} ${current.name}? This example changes no real equipment.`;
    dialog.returnValue = "";
    dialog.showModal();
  });
  dialog.addEventListener("close", async () => {
    if (dialog.returnValue !== "confirm" || busy || !healthy || !current?.can_control) return;
    busy = true;
    draw();
    try {
      current = await request(root.dataset.controlUrl, {
        method:"POST",
        headers:{"Content-Type":"application/json","X-CSRFToken":root.querySelector("[name=csrfmiddlewaretoken]").value},
        body:JSON.stringify({enabled:desired})
      });
      error.hidden = true;
    } catch (failure) {
      healthy = false;
      showError("Action result could not be verified. Check the device before trying again. " + failure.message);
    } finally { busy = false; draw(); }
  });
  async function poll() {
    if (!document.hidden) await refresh();
    setTimeout(poll,30000);
  }
  poll();
})();
