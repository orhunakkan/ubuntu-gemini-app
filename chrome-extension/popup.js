function render(status) {
  const dot = document.getElementById("dot");
  const label = document.getElementById("label");
  const extId = document.getElementById("ext-id");
  const errEl = document.getElementById("err");

  extId.textContent = status.extension_id || chrome.runtime.id;
  dot.className = "dot";

  if (status.daemon_connected) {
    dot.classList.add("ok");
    label.textContent = "Connected to ubuntu-gemini-app";
  } else if (status.native_connected) {
    dot.classList.add("wait");
    label.textContent = "Native host running — waiting for daemon";
  } else {
    label.textContent = "Disconnected";
  }

  if (status.last_error) {
    errEl.style.display = "block";
    errEl.textContent = status.last_error;
  } else {
    errEl.style.display = "none";
    errEl.textContent = "";
  }
}

function refresh() {
  chrome.runtime.sendMessage({ type: "get_status" }, (resp) => {
    if (resp) render(resp);
  });
}

document.getElementById("reconnect").addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "reconnect" }, (resp) => {
    if (resp) render(resp);
    setTimeout(refresh, 700);
  });
});

refresh();
