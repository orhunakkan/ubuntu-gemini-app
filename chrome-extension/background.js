/**
 * Ubuntu Gemini Browser Bridge — Manifest V3 background service worker.
 *
 * Maintains a local Chrome Native Messaging connection to the
 * `io.github.orhunakkan.ubuntu_gemini_bridge` host shim, which forwards
 * JSON-lines over a 0600 Unix domain socket to the running ubuntu-gemini-app daemon.
 */

const HOST_NAME = "io.github.orhunakkan.ubuntu_gemini_bridge";
const KEEPALIVE_ALARM = "ubuntu-gemini-bridge-keepalive";
const RECONNECT_ALARM = "ubuntu-gemini-bridge-reconnect";
const EXTENSION_VERSION = chrome.runtime.getManifest().version || "1.0.0";

let nativePort = null;
let daemonConnected = false;
let lastError = null;
let reconnectDelayMs = 1500;
let reconnectTimer = null;

function updateBadge() {
  if (nativePort && daemonConnected) {
    chrome.action.setBadgeText({ text: "ON" });
    chrome.action.setBadgeBackgroundColor({ color: "#10b981" });
  } else if (nativePort) {
    chrome.action.setBadgeText({ text: "..." });
    chrome.action.setBadgeBackgroundColor({ color: "#f59e0b" });
  } else {
    chrome.action.setBadgeText({ text: "OFF" });
    chrome.action.setBadgeBackgroundColor({ color: "#64748b" });
  }
}

function getBridgeStatus() {
  return {
    extension_id: chrome.runtime.id,
    version: EXTENSION_VERSION,
    host_name: HOST_NAME,
    native_connected: Boolean(nativePort),
    daemon_connected: Boolean(nativePort && daemonConnected),
    last_error: lastError,
  };
}

function scheduleReconnect() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
  }
  const delay = reconnectDelayMs;
  reconnectDelayMs = Math.min(reconnectDelayMs * 1.5, 15000);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectNative();
  }, delay);
  // Also ensure an alarm fires if the MV3 service worker goes idle before setTimeout fires.
  chrome.alarms.create(RECONNECT_ALARM, { delayInMinutes: 0.5 });
}

function sendHello() {
  if (!nativePort) return;
  try {
    nativePort.postMessage({
      type: "hello",
      extension_id: chrome.runtime.id,
      version: EXTENSION_VERSION,
      capabilities: [
        "list_tabs",
        "focus_tab",
        "open_url",
        "read_page",
        "click",
        "fill",
        "run_action",
        "close_tab",
        "capture_tab",
      ],
    });
  } catch (err) {
    lastError = String(err);
  }
}

function connectNative() {
  if (nativePort) {
    return;
  }
  try {
    const port = chrome.runtime.connectNative(HOST_NAME);
    nativePort = port;
    lastError = null;
    reconnectDelayMs = 1500;

    port.onMessage.addListener((msg) => {
      handleNativeMessage(msg).catch((err) => {
        console.error("[UbuntuGeminiBridge] message handling error:", err);
      });
    });

    port.onDisconnect.addListener(() => {
      const errMsg = chrome.runtime.lastError?.message || "Native host disconnected";
      lastError = errMsg;
      nativePort = null;
      daemonConnected = false;
      updateBadge();
      scheduleReconnect();
    });

    sendHello();
    updateBadge();
  } catch (err) {
    lastError = String(err);
    nativePort = null;
    daemonConnected = false;
    updateBadge();
    scheduleReconnect();
  }
}

function postToHost(payload) {
  if (!nativePort) return;
  try {
    nativePort.postMessage(payload);
  } catch (err) {
    lastError = String(err);
  }
}

async function handleNativeMessage(msg) {
  if (!msg || typeof msg !== "object") return;

  if (msg.type === "bridge_status") {
    daemonConnected = Boolean(msg.connected);
    if (daemonConnected) {
      lastError = null;
    }
    updateBadge();
    return;
  }

  if (msg.type === "hello_ack") {
    daemonConnected = true;
    lastError = null;
    updateBadge();
    return;
  }

  if (msg.type === "pong") {
    if (typeof msg.bridge_connected === "boolean") {
      daemonConnected = msg.bridge_connected;
      updateBadge();
    }
    return;
  }

  if (msg.type === "request") {
    const reqId = String(msg.id || "");
    const method = String(msg.method || "");
    const params = msg.params && typeof msg.params === "object" ? msg.params : {};
    try {
      const result = await dispatchRpc(method, params);
      postToHost({ type: "response", id: reqId, ok: true, result });
    } catch (err) {
      postToHost({
        type: "response",
        id: reqId,
        ok: false,
        error: err instanceof Error ? err.message : String(err),
      });
    }
  }
}

// ---------------------------------------------------------------------------
// Tab / Window helpers
// ---------------------------------------------------------------------------

async function getWindowTypeMap() {
  const windows = await chrome.windows.getAll({ populate: false });
  const map = new Map();
  for (const w of windows) {
    map.set(w.id, { type: w.type || "normal", focused: Boolean(w.focused) });
  }
  return map;
}

function formatTab(tab, winInfo) {
  return {
    tab_id: tab.id,
    window_id: tab.windowId,
    window_type: winInfo?.type || "normal",
    window_focused: Boolean(winInfo?.focused),
    active: Boolean(tab.active),
    audible: Boolean(tab.audible),
    pinned: Boolean(tab.pinned),
    title: tab.title || "",
    url: tab.url || tab.pendingUrl || "",
  };
}

async function resolveTargetTab(tabId) {
  const winMap = await getWindowTypeMap();
  if (tabId !== null && tabId !== undefined) {
    const tab = await chrome.tabs.get(Number(tabId));
    return { tab, winInfo: winMap.get(tab.windowId) };
  }
  // Prefer active tab in the currently focused window
  const focusedTabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (focusedTabs.length > 0) {
    const tab = focusedTabs[0];
    return { tab, winInfo: winMap.get(tab.windowId) };
  }
  const anyActive = await chrome.tabs.query({ active: true });
  if (anyActive.length > 0) {
    const tab = anyActive[0];
    return { tab, winInfo: winMap.get(tab.windowId) };
  }
  throw new Error("No open Chrome tab found.");
}

function assertScriptableUrl(url) {
  const u = String(url || "");
  if (
    !u ||
    u.startsWith("chrome://") ||
    u.startsWith("chrome-extension://") ||
    u.startsWith("edge://") ||
    u.startsWith("about:") ||
    u.startsWith("view-source:")
  ) {
    throw new Error(
      `Cannot run page scripts on browser internal page '${u || "about:blank"}'. Focus an http/https tab first.`
    );
  }
}

function waitForTabComplete(tabId, timeoutMs = 6000) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = async () => {
      if (settled) return;
      settled = true;
      chrome.tabs.onUpdated.removeListener(onUpdated);
      clearTimeout(timer);
      try {
        resolve(await chrome.tabs.get(tabId));
      } catch {
        resolve(null);
      }
    };
    const onUpdated = (updatedId, changeInfo) => {
      if (updatedId === tabId && changeInfo.status === "complete") {
        finish();
      }
    };
    const timer = setTimeout(finish, timeoutMs);
    chrome.tabs.onUpdated.addListener(onUpdated);
    chrome.tabs.get(tabId).then((t) => {
      if (t && t.status === "complete") {
        finish();
      }
    }).catch(finish);
  });
}

// ---------------------------------------------------------------------------
// RPC Handlers
// ---------------------------------------------------------------------------

async function dispatchRpc(method, params) {
  switch (method) {
    case "list_tabs":
      return await rpcListTabs();
    case "focus_tab":
      return await rpcFocusTab(params.tab_id);
    case "open_url":
      return await rpcOpenUrl(params);
    case "read_page":
      return await rpcReadPage(params);
    case "click":
      return await rpcClick(params);
    case "fill":
      return await rpcFill(params);
    case "run_action":
      return await rpcRunAction(params);
    case "close_tab":
      return await rpcCloseTab(params.tab_id);
    case "capture_tab":
      return await rpcCaptureTab(params);
    default:
      throw new Error(`Unknown Chrome bridge RPC method: ${method}`);
  }
}

async function rpcListTabs() {
  const windows = await chrome.windows.getAll({ populate: true });
  const tabs = [];
  for (const win of windows) {
    const winInfo = { type: win.type || "normal", focused: Boolean(win.focused) };
    for (const tab of win.tabs || []) {
      tabs.push(formatTab(tab, winInfo));
    }
  }
  return { status: "ok", backend: "chrome_extension", count: tabs.length, tabs };
}

async function rpcFocusTab(tabId) {
  if (tabId === null || tabId === undefined) {
    throw new Error("tab_id is required for focus_tab");
  }
  const tab = await chrome.tabs.get(Number(tabId));
  const win = await chrome.windows.get(tab.windowId);
  const winUpdate = { focused: true };
  if (win.state === "minimized") {
    winUpdate.state = "normal";
  }
  await chrome.windows.update(tab.windowId, winUpdate);
  const updatedTab = await chrome.tabs.update(tab.id, { active: true });
  return {
    status: "focused",
    backend: "chrome_extension",
    ...formatTab(updatedTab, { type: win.type || "normal", focused: true }),
  };
}

async function rpcOpenUrl(params) {
  const url = String(params.url || "").trim();
  const newTab = params.new_tab !== false;
  if (!url) {
    throw new Error("url is required");
  }

  let tab;
  if (newTab) {
    // Prefer opening inside an existing normal browser window rather than inside an app window.
    const windows = await chrome.windows.getAll({ populate: false });
    const normalWin =
      windows.find((w) => w.type === "normal" && w.focused) ||
      windows.find((w) => w.type === "normal");
    if (normalWin) {
      tab = await chrome.tabs.create({ windowId: normalWin.id, url, active: true });
      await chrome.windows.update(normalWin.id, { focused: true });
    } else {
      const createdWin = await chrome.windows.create({ url, focused: true });
      tab = (createdWin.tabs && createdWin.tabs[0]) || (await resolveTargetTab(null)).tab;
    }
  } else {
    const target = await resolveTargetTab(params.tab_id ?? null);
    tab = await chrome.tabs.update(target.tab.id, { url, active: true });
    await chrome.windows.update(tab.windowId, { focused: true });
  }

  const loaded = (await waitForTabComplete(tab.id, 6000)) || tab;
  const winMap = await getWindowTypeMap();
  return {
    status: "ok",
    backend: "chrome_extension",
    reused: false,
    ...formatTab(loaded, winMap.get(loaded.windowId)),
  };
}

async function rpcReadPage(params) {
  const { tab, winInfo } = await resolveTargetTab(params.tab_id ?? null);
  assertScriptableUrl(tab.url || tab.pendingUrl);
  const maxChars = Math.max(200, Math.min(Number(params.max_chars || 6000), 30000));

  const results = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: injectedReadPage,
    args: [maxChars],
  });
  const payload = results?.[0]?.result;
  if (!payload) {
    throw new Error("Failed to read page content from tab.");
  }
  return {
    status: "ok",
    backend: "chrome_extension",
    tab_id: tab.id,
    window_id: tab.windowId,
    window_type: winInfo?.type || "normal",
    url: payload.url || tab.url || "",
    title: payload.title || tab.title || "",
    text: payload.text || "",
    truncated: Boolean(payload.truncated),
    interactive_elements: payload.interactive_elements || [],
  };
}

async function rpcClick(params) {
  const selectorOrText = String(params.selector_or_text || "").trim();
  if (!selectorOrText) {
    throw new Error("selector_or_text is required");
  }
  const { tab, winInfo } = await resolveTargetTab(params.tab_id ?? null);
  assertScriptableUrl(tab.url || tab.pendingUrl);

  const results = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: injectedClick,
    args: [selectorOrText],
  });
  const res = results?.[0]?.result;
  if (!res || !res.ok) {
    const candidates = res?.candidates?.length
      ? ` Visible interactive elements include: ${res.candidates.join(", ")}`
      : "";
    throw new Error((res?.error || `Could not find element '${selectorOrText}'`) + candidates);
  }
  const fresh = await chrome.tabs.get(tab.id).catch(() => tab);
  return {
    status: "clicked",
    backend: "chrome_extension",
    tab_id: tab.id,
    window_id: tab.windowId,
    window_type: winInfo?.type || "normal",
    target: selectorOrText,
    matched_tag: res.matched_tag,
    matched_label: res.matched_label,
    url: fresh.url || tab.url || "",
    title: fresh.title || tab.title || "",
  };
}

async function rpcFill(params) {
  const field = String(params.field || "").trim();
  const value = String(params.value ?? "");
  const pressEnter = Boolean(params.press_enter);
  if (!field) {
    throw new Error("field is required");
  }
  const { tab, winInfo } = await resolveTargetTab(params.tab_id ?? null);
  assertScriptableUrl(tab.url || tab.pendingUrl);

  const results = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: injectedFill,
    args: [field, value, pressEnter],
  });
  const res = results?.[0]?.result;
  if (!res || !res.ok) {
    const candidates = res?.candidates?.length
      ? ` Visible inputs include: ${res.candidates.join(", ")}`
      : "";
    throw new Error((res?.error || `Could not find input field '${field}'`) + candidates);
  }
  const fresh = await chrome.tabs.get(tab.id).catch(() => tab);
  return {
    status: "filled",
    backend: "chrome_extension",
    tab_id: tab.id,
    window_id: tab.windowId,
    window_type: winInfo?.type || "normal",
    field,
    matched_field: res.matched_field,
    chars: value.length,
    pressed_enter: pressEnter,
    url: fresh.url || tab.url || "",
    title: fresh.title || tab.title || "",
  };
}

async function rpcRunAction(params) {
  const action = String(params.action || "").trim().toLowerCase();
  const key = params.key ? String(params.key) : null;
  const script = params.script ? String(params.script) : null;
  const { tab, winInfo } = await resolveTargetTab(params.tab_id ?? null);

  if (action === "back") {
    try {
      await chrome.tabs.goBack(tab.id);
    } catch {
      assertScriptableUrl(tab.url || tab.pendingUrl);
      await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: () => window.history.back(),
      });
    }
    const fresh = (await waitForTabComplete(tab.id, 4000)) || tab;
    return { status: "ok", backend: "chrome_extension", action, ...formatTab(fresh, winInfo) };
  }
  if (action === "forward") {
    try {
      await chrome.tabs.goForward(tab.id);
    } catch {
      assertScriptableUrl(tab.url || tab.pendingUrl);
      await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: () => window.history.forward(),
      });
    }
    const fresh = (await waitForTabComplete(tab.id, 4000)) || tab;
    return { status: "ok", backend: "chrome_extension", action, ...formatTab(fresh, winInfo) };
  }
  if (action === "reload") {
    await chrome.tabs.reload(tab.id);
    const fresh = (await waitForTabComplete(tab.id, 6000)) || tab;
    return { status: "ok", backend: "chrome_extension", action, ...formatTab(fresh, winInfo) };
  }

  assertScriptableUrl(tab.url || tab.pendingUrl);

  if (action === "evaluate") {
    if (!script) {
      throw new Error("script is required for evaluate action");
    }
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      world: "MAIN",
      func: injectedEvaluate,
      args: [script],
    });
    const res = results?.[0]?.result;
    if (!res || !res.ok) {
      throw new Error(res?.error || "Page script evaluation failed.");
    }
    return {
      status: "ok",
      backend: "chrome_extension",
      tab_id: tab.id,
      action,
      result: res.result,
    };
  }

  if (["scroll_down", "scroll_up", "press", "submit"].includes(action)) {
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: injectedPageAction,
      args: [action, key || "Enter"],
    });
    const res = results?.[0]?.result;
    if (!res || !res.ok) {
      throw new Error(res?.error || `Browser action '${action}' failed.`);
    }
    const fresh = await chrome.tabs.get(tab.id).catch(() => tab);
    return {
      status: "ok",
      backend: "chrome_extension",
      action,
      detail: res.detail || null,
      ...formatTab(fresh, winInfo),
    };
  }

  throw new Error(
    `Unknown browser action '${action}'. Use: back, forward, reload, scroll_down, scroll_up, press, submit, evaluate.`
  );
}

async function rpcCloseTab(tabId) {
  if (tabId === null || tabId === undefined) {
    throw new Error("tab_id is required for close_tab");
  }
  const winMap = await getWindowTypeMap();
  const tab = await chrome.tabs.get(Number(tabId));
  const winInfo = winMap.get(tab.windowId);
  const info = formatTab(tab, winInfo);
  await chrome.tabs.remove(tab.id);
  return {
    status: "closed",
    backend: "chrome_extension",
    ...info,
  };
}

async function rpcCaptureTab(params) {
  try {
    const rawQuality = params.quality !== undefined && params.quality !== null
      ? Number(params.quality)
      : 75;
    const quality = Number.isFinite(rawQuality)
      ? Math.max(1, Math.min(100, Math.round(rawQuality)))
      : 75;
    const { tab } = await resolveTargetTab(params.tab_id ?? null);
    if (params.tab_id !== null && params.tab_id !== undefined) {
      const win = await chrome.windows.get(tab.windowId);
      if (win.state === "minimized") {
        await chrome.windows.update(tab.windowId, { state: "normal", focused: true });
      }
      if (!tab.active) {
        await chrome.tabs.update(tab.id, { active: true });
      }
    }
    const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, {
      format: "jpeg",
      quality,
    });
    const imageBase64 = String(dataUrl || "").replace(/^data:image\/jpeg;base64,/, "");
    return {
      status: "ok",
      mime_type: "image/jpeg",
      image_base64: imageBase64,
      tab_id: tab.id,
      title: tab.title || "",
      url: tab.url || tab.pendingUrl || "",
    };
  } catch (err) {
    return {
      status: "error",
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

// ---------------------------------------------------------------------------
// Self-contained injected page scripts (MUST NOT reference module globals!)
// Each function traverses both regular DOM and open Shadow DOM roots so SPAs
// like YouTube Music (Polymer/Lit) and Google Keep work reliably.
// ---------------------------------------------------------------------------

function injectedReadPage(maxChars) {
  const clean = (s) => String(s || "").replace(/\s+/g, " ").trim();

  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden || el.getAttribute("aria-hidden") === "true") return false;
    const style = window.getComputedStyle(el);
    if (
      !style ||
      style.display === "none" ||
      style.visibility === "hidden" ||
      Number.parseFloat(style.opacity) === 0
    ) {
      return false;
    }
    const rects = el.getClientRects();
    if (!rects || rects.length === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };

  const getAllElementsDeep = (root) => {
    const out = [];
    const stack = [root];
    while (stack.length > 0) {
      const node = stack.pop();
      if (!node) continue;
      if (node.nodeType === 1) {
        out.push(node);
        if (node.shadowRoot) {
          stack.push(node.shadowRoot);
        }
      }
      const children = node.children;
      if (children) {
        for (let i = children.length - 1; i >= 0; i--) {
          stack.push(children[i]);
        }
      }
    }
    return out;
  };

  const getLabel = (el) => {
    const aria = clean(el.getAttribute("aria-label"));
    if (aria) return aria;
    const labelledBy = el.getAttribute("aria-labelledby");
    if (labelledBy) {
      const root = el.getRootNode();
      const parts = labelledBy
        .split(/\s+/)
        .map((id) => root.getElementById?.(id) || document.getElementById(id))
        .filter(Boolean)
        .map((n) => clean(n.innerText || n.textContent));
      if (parts.length) return clean(parts.join(" "));
    }
    if (el.id) {
      const root = el.getRootNode();
      const lbl =
        root.querySelector?.(`label[for="${CSS.escape(el.id)}"]`) ||
        document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl) {
        const t = clean(lbl.innerText || lbl.textContent);
        if (t) return t;
      }
    }
    const placeholder = clean(el.getAttribute("placeholder") || el.getAttribute("data-placeholder"));
    if (placeholder) return placeholder;
    const title = clean(el.getAttribute("title"));
    if (title) return title;
    const img = el.querySelector?.("img[alt]");
    if (img) {
      const alt = clean(img.getAttribute("alt"));
      if (alt) return alt;
    }
    return clean(el.innerText || el.textContent).slice(0, 100);
  };

  const classifyKind = (el) => {
    const tag = el.tagName.toLowerCase();
    const role = (el.getAttribute("role") || "").toLowerCase();
    const ce = el.getAttribute("contenteditable");
    if (tag === "input") {
      const type = (el.getAttribute("type") || "text").toLowerCase();
      if (type === "hidden") return null;
      if (type === "button" || type === "submit" || type === "reset") return "button";
      if (type === "search") return "search";
      if (type === "checkbox" || type === "radio") return type;
      return "input";
    }
    if (tag === "textarea" || tag === "select") return "input";
    if (ce === "" || ce === "true" || role === "textbox") return "textbox";
    if (role === "searchbox" || role === "combobox") return "search";
    if (
      tag === "button" ||
      role === "button" ||
      tag === "tp-yt-paper-button" ||
      tag === "tp-yt-paper-icon-button" ||
      tag === "yt-icon-button" ||
      tag === "ytmusic-play-button-renderer"
    ) {
      return "button";
    }
    if ((tag === "a" && el.hasAttribute("href")) || role === "link") return "link";
    if (role === "tab" || role === "menuitem" || role === "option") return role;
    return null;
  };

  const buildSelectorHint = (el) => {
    const aria = clean(el.getAttribute("aria-label"));
    if (aria && aria.length <= 60 && !aria.includes('"')) {
      return `[aria-label="${aria}"]`;
    }
    const id = el.getAttribute("id");
    const inShadow = el.getRootNode?.() !== document;
    const genericShadowId = /^(button|item|icon|content|container|input|label)$/i;
    if (
      id &&
      /^[A-Za-z_][A-Za-z0-9_-]{0,40}$/.test(id) &&
      !(inShadow && genericShadowId.test(id)) &&
      document.querySelectorAll(`#${CSS.escape(id)}`).length <= 1
    ) {
      return `#${id}`;
    }
    const name = clean(el.getAttribute("name"));
    if (name && name.length <= 40 && !name.includes('"')) {
      return `[name="${name}"]`;
    }
    const ph = clean(el.getAttribute("placeholder"));
    if (ph && ph.length <= 50 && !ph.includes('"')) {
      return `[placeholder="${ph}"]`;
    }
    return null;
  };

  const rawText = (document.body && document.body.innerText) || "";
  const cleanedText = rawText.replace(/\n{3,}/g, "\n\n").trim();

  const allEls = getAllElementsDeep(document.body || document.documentElement);
  const interactive = [];
  const seenKeys = new Set();

  for (const el of allEls) {
    if (interactive.length >= 70) break;
    const kind = classifyKind(el);
    if (!kind) continue;
    if (!isVisible(el)) continue;

    const label = getLabel(el).slice(0, 100);
    const placeholder = clean(el.getAttribute("placeholder") || "").slice(0, 80);
    if (!label && !placeholder && kind !== "input" && kind !== "textbox" && kind !== "search") {
      continue;
    }

    const rect = el.getBoundingClientRect();
    const dedupeKey = `${kind}|${label.toLowerCase()}|${Math.round(rect.left / 12)},${Math.round(rect.top / 12)}`;
    if (seenKeys.has(dedupeKey)) continue;
    seenKeys.add(dedupeKey);

    const item = { kind };
    if (label) item.label = label;
    if (placeholder && placeholder !== label) item.placeholder = placeholder;

    const inputType = (el.getAttribute("type") || "").toLowerCase();
    if ((kind === "input" || kind === "search") && inputType !== "password") {
      const val = clean(el.value || "");
      if (val) item.value = val.slice(0, 80);
    } else if (kind === "textbox") {
      const val = clean(el.innerText || el.textContent || "");
      if (val && val !== label) item.value = val.slice(0, 80);
    }

    const selector = buildSelectorHint(el);
    if (selector) item.selector = selector;
    if (el.disabled || el.getAttribute("aria-disabled") === "true") item.disabled = true;
    const pressed = el.getAttribute("aria-pressed");
    if (pressed === "true" || pressed === "false") item.pressed = pressed === "true";

    interactive.push(item);
  }

  return {
    title: document.title || "",
    url: window.location.href || "",
    text: cleanedText.slice(0, maxChars),
    truncated: cleanedText.length > maxChars,
    interactive_elements: interactive,
  };
}

function injectedClick(selectorOrText) {
  const clean = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const query = clean(selectorOrText);
  const queryLower = query.toLowerCase();

  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden" || Number.parseFloat(style.opacity) === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };

  const getRootsAndElements = () => {
    const roots = [document];
    const elements = [];
    const stack = [document.body || document.documentElement];
    while (stack.length > 0) {
      const node = stack.pop();
      if (!node) continue;
      if (node.nodeType === 1) {
        elements.push(node);
        if (node.shadowRoot) {
          roots.push(node.shadowRoot);
          stack.push(node.shadowRoot);
        }
      }
      const children = node.children;
      if (children) {
        for (let i = children.length - 1; i >= 0; i--) {
          stack.push(children[i]);
        }
      }
    }
    return { roots, elements };
  };

  const isInteractive = (el) => {
    const tag = el.tagName.toLowerCase();
    const role = (el.getAttribute("role") || "").toLowerCase();
    return (
      tag === "button" ||
      tag === "a" ||
      tag === "input" ||
      tag === "summary" ||
      tag === "tp-yt-paper-button" ||
      tag === "tp-yt-paper-icon-button" ||
      tag === "yt-icon-button" ||
      tag === "yt-button-shape" ||
      tag === "ytmusic-play-button-renderer" ||
      role === "button" ||
      role === "link" ||
      role === "tab" ||
      role === "menuitem" ||
      role === "option" ||
      role === "checkbox" ||
      role === "switch" ||
      el.hasAttribute("onclick")
    );
  };

  const getClickableTarget = (el) => {
    let cur = el;
    for (let depth = 0; depth < 6 && cur; depth++) {
      if (cur.nodeType === 1 && isInteractive(cur)) return cur;
      if (cur.parentElement) {
        cur = cur.parentElement;
      } else {
        const root = cur.getRootNode?.();
        cur = root && root.host ? root.host : null;
      }
    }
    return el;
  };

  const triggerClick = (el) => {
    const target = getClickableTarget(el);
    target.scrollIntoView?.({ block: "center", inline: "nearest" });
    target.focus?.({ preventScroll: true });
    const rect = target.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const common = {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: window,
      clientX: cx,
      clientY: cy,
      button: 0,
    };
    target.dispatchEvent(new PointerEvent("pointerdown", { ...common, isPrimary: true }));
    target.dispatchEvent(new MouseEvent("mousedown", common));
    target.dispatchEvent(new PointerEvent("pointerup", { ...common, isPrimary: true }));
    target.dispatchEvent(new MouseEvent("mouseup", common));
    target.click();
    return {
      ok: true,
      matched_tag: target.tagName.toLowerCase(),
      matched_label: clean(
        target.getAttribute("aria-label") ||
          target.getAttribute("title") ||
          target.innerText ||
          target.textContent ||
          query
      ).slice(0, 120),
    };
  };

  const { roots, elements } = getRootsAndElements();

  // 1. Try CSS selector across document + all open shadow roots
  const looksLikeCss =
    /^[#.\[]/.test(query) ||
    query.includes(">") ||
    /^[a-z][a-z0-9-]*(\[|\.|#)/i.test(query);

  if (looksLikeCss) {
    let firstMatch = null;
    for (const root of roots) {
      try {
        const matches = root.querySelectorAll(query);
        for (const m of matches) {
          if (!firstMatch) firstMatch = m;
          if (isVisible(m)) {
            return triggerClick(m);
          }
        }
      } catch {
        // Not a valid CSS selector; fall through to semantic matching
      }
    }
    if (firstMatch) {
      return triggerClick(firstMatch);
    }
  }

  // 2. Semantic text / aria-label / title matching across DOM + Shadow DOM
  let best = null;
  let bestScore = -1;
  const visibleCandidates = [];

  for (const el of elements) {
    if (!isVisible(el)) continue;
    const interactive = isInteractive(el);
    const aria = clean(el.getAttribute("aria-label"));
    const title = clean(el.getAttribute("title"));
    const alt = clean(el.getAttribute("alt"));
    const rawText = clean(el.innerText || el.textContent);
    const shortText = rawText.length <= 220 ? rawText : "";

    const primaryLabel = aria || title || shortText || alt;
    if (interactive && primaryLabel && visibleCandidates.length < 15) {
      if (!visibleCandidates.includes(primaryLabel.slice(0, 60))) {
        visibleCandidates.push(primaryLabel.slice(0, 60));
      }
    }

    const texts = [aria, title, alt, shortText].filter(Boolean);
    if (texts.length === 0) continue;

    let score = -1;
    for (const t of texts) {
      const tl = t.toLowerCase();
      if (tl === queryLower) {
        score = Math.max(score, 100);
      } else if (tl.startsWith(queryLower)) {
        score = Math.max(score, 82);
      } else if (tl.includes(queryLower)) {
        // Prefer concise matches over huge containers
        const ratio = Math.min(1, queryLower.length / Math.max(tl.length, 1));
        score = Math.max(score, 50 + Math.round(ratio * 25));
      }
    }
    if (score < 0) continue;

    if (interactive) score += 20;
    const r = el.getBoundingClientRect();
    if (r.top >= 0 && r.bottom <= window.innerHeight) score += 8;
    // Prefer leaf/smaller clickable targets over outer wrappers
    if (el.children.length === 0) score += 4;

    if (score > bestScore) {
      bestScore = score;
      best = el;
    }
  }

  if (best) {
    return triggerClick(best);
  }

  return {
    ok: false,
    error: `No clickable element matched '${query}'.`,
    candidates: visibleCandidates.slice(0, 12),
  };
}

async function injectedFill(field, value, pressEnter) {
  const clean = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const query = clean(field);
  const queryLower = query.toLowerCase();

  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden" || Number.parseFloat(style.opacity) === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };

  const isEditable = (el) => {
    const tag = el.tagName.toLowerCase();
    if (tag === "textarea") return true;
    if (tag === "input") {
      const t = (el.getAttribute("type") || "text").toLowerCase();
      return !["hidden", "button", "submit", "reset", "checkbox", "radio", "file", "image"].includes(t);
    }
    const ce = el.getAttribute("contenteditable");
    if (ce === "" || ce === "true") return true;
    const role = (el.getAttribute("role") || "").toLowerCase();
    return role === "textbox" || role === "searchbox" || role === "combobox";
  };

  const scanDeep = () => {
    const roots = [document];
    const editables = [];
    const all = [];
    const stack = [document.body || document.documentElement];
    while (stack.length > 0) {
      const node = stack.pop();
      if (!node) continue;
      if (node.nodeType === 1) {
        all.push(node);
        if (isEditable(node)) editables.push(node);
        if (node.shadowRoot) {
          roots.push(node.shadowRoot);
          stack.push(node.shadowRoot);
        }
      }
      const children = node.children;
      if (children) {
        for (let i = children.length - 1; i >= 0; i--) {
          stack.push(children[i]);
        }
      }
    }
    return { roots, editables, all };
  };

  const getEditableLabels = (el) => {
    const labels = [];
    const push = (v) => {
      const c = clean(v);
      if (c) labels.push(c);
    };
    push(el.getAttribute("aria-label"));
    push(el.getAttribute("placeholder"));
    push(el.getAttribute("data-placeholder"));
    push(el.getAttribute("name"));
    push(el.getAttribute("title"));
    push(el.getAttribute("id"));
    if (el.id) {
      const root = el.getRootNode();
      const lbl =
        root.querySelector?.(`label[for="${CSS.escape(el.id)}"]`) ||
        document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl) push(lbl.innerText || lbl.textContent);
    }
    // Check parent/host aria-label or placeholder (common in Polymer/Web Components like ytmusic-search-box)
    const root = el.getRootNode?.();
    if (root && root.host) {
      push(root.host.getAttribute("aria-label"));
      push(root.host.getAttribute("placeholder"));
      push(root.host.tagName?.toLowerCase());
    }
    return labels;
  };

  const findBestEditable = (requireVisible) => {
    const { roots, editables } = scanDeep();
    const looksLikeCss =
      /^[#.\[]/.test(query) ||
      query.includes(">") ||
      /^[a-z][a-z0-9-]*(\[|\.|#)/i.test(query);

    if (looksLikeCss) {
      for (const root of roots) {
        try {
          const matches = root.querySelectorAll(query);
          for (const m of matches) {
            if (isEditable(m) && (!requireVisible || isVisible(m))) {
              return { target: m, candidates: [] };
            }
          }
        } catch {
          // fall through
        }
      }
    }

    let best = null;
    let bestScore = -1;
    const candidates = [];

    for (const el of editables) {
      const vis = isVisible(el);
      const labels = getEditableLabels(el);
      if (vis && labels[0] && candidates.length < 12) {
        candidates.push(labels[0].slice(0, 60));
      }
      if (requireVisible && !vis) continue;

      let score = -1;
      for (const lbl of labels) {
        const ll = lbl.toLowerCase();
        if (ll === queryLower) score = Math.max(score, 100);
        else if (ll.startsWith(queryLower)) score = Math.max(score, 85);
        else if (ll.includes(queryLower)) score = Math.max(score, 65);
      }

      // Helpful fallback for search queries on SPAs (e.g., YouTube Music search box)
      if (score < 0 && queryLower.includes("search")) {
        const inputType = (el.getAttribute("type") || "").toLowerCase();
        const role = (el.getAttribute("role") || "").toLowerCase();
        const allText = labels.join(" ").toLowerCase();
        if (inputType === "search" || role === "searchbox" || allText.includes("search")) {
          score = 55;
        }
      }

      if (score >= 0) {
        if (vis) score += 20;
        if (score > bestScore) {
          bestScore = score;
          best = el;
        }
      }
    }
    return { target: best, candidates };
  };

  let { target, candidates } = findBestEditable(true);

  // If no visible input matched and user wants a search box (e.g., collapsed ytmusic-search-box)
  // or a collapsed note editor (e.g., Google Keep "Take a note..."), try clicking its trigger first.
  if (!target) {
    const { all } = scanDeep();
    const trigger = all.find((el) => {
      if (!isVisible(el)) return false;
      const aria = clean(el.getAttribute("aria-label") || el.getAttribute("title") || el.innerText).toLowerCase();
      if (!aria || aria.length > 80) return false;
      if (aria === queryLower || aria.includes(queryLower)) return true;
      if (queryLower.includes("search") && (aria.includes("search") || el.tagName.toLowerCase() === "ytmusic-search-box")) {
        return true;
      }
      return false;
    });
    if (trigger) {
      trigger.click();
      await new Promise((r) => setTimeout(r, 150));
      ({ target, candidates } = findBestEditable(true));
    }
  }

  // Last resort: check non-visible editable (e.g. Polymer input inside ytmusic-search-box before focus)
  if (!target) {
    const hiddenRes = findBestEditable(false);
    if (hiddenRes.target) {
      target = hiddenRes.target;
      const host = target.getRootNode?.()?.host;
      if (host) {
        host.click?.();
        await new Promise((r) => setTimeout(r, 120));
      }
    }
  }

  if (!target) {
    return {
      ok: false,
      error: `No input field matched '${query}'.`,
      candidates,
    };
  }

  target.scrollIntoView?.({ block: "center", inline: "nearest" });
  target.click?.();
  await new Promise((r) => setTimeout(r, 80));
  if (!target.isConnected) {
    const active = document.activeElement;
    if (active && isEditable(active)) {
      target = active;
    } else {
      const retry = findBestEditable(true);
      if (retry.target) target = retry.target;
    }
  }
  target.focus?.({ preventScroll: true });

  const tag = target.tagName.toLowerCase();
  if (tag === "input" || tag === "textarea") {
    const proto =
      tag === "textarea"
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) {
      setter.call(target, value);
    } else {
      target.value = value;
    }
    target.dispatchEvent(
      new InputEvent("input", {
        bubbles: true,
        composed: true,
        inputType: "insertText",
        data: value,
      })
    );
    target.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
  } else {
    // ContentEditable / ARIA textbox (e.g., Google Keep, Gmail compose)
    const selection = window.getSelection();
    if (selection) {
      const range = document.createRange();
      range.selectNodeContents(target);
      selection.removeAllRanges();
      selection.addRange(range);
    }
    let inserted = false;
    try {
      inserted = document.execCommand("insertText", false, value);
    } catch {
      inserted = false;
    }
    if (!inserted) {
      target.textContent = value;
      target.dispatchEvent(
        new InputEvent("input", {
          bubbles: true,
          composed: true,
          inputType: "insertText",
          data: value,
        })
      );
    }
  }

  if (pressEnter) {
    const keyOpts = {
      key: "Enter",
      code: "Enter",
      keyCode: 13,
      which: 13,
      bubbles: true,
      cancelable: true,
      composed: true,
    };
    const notCancelled = target.dispatchEvent(new KeyboardEvent("keydown", keyOpts));
    target.dispatchEvent(new KeyboardEvent("keypress", keyOpts));
    target.dispatchEvent(new KeyboardEvent("keyup", keyOpts));
    if (notCancelled && target.form) {
      try {
        if (typeof target.form.requestSubmit === "function") {
          target.form.requestSubmit();
        } else {
          target.form.submit();
        }
      } catch {
        // Ignore form submit errors if SPA already handled Enter
      }
    }
  }

  const matchedLabel = getEditableLabels(target)[0] || tag;
  return {
    ok: true,
    matched_field: matchedLabel,
  };
}

function injectedPageAction(action, key) {
  const getDeepActiveElement = () => {
    let el = document.activeElement;
    while (el && el.shadowRoot && el.shadowRoot.activeElement) {
      el = el.shadowRoot.activeElement;
    }
    return el || document.body || document.documentElement;
  };

  if (action === "scroll_down" || action === "scroll_up") {
    const delta = Math.round(window.innerHeight * 0.8) * (action === "scroll_down" ? 1 : -1);
    const before = window.scrollY;
    window.scrollBy({ top: delta, behavior: "instant" });
    if (window.scrollY !== before) {
      return { ok: true, detail: `window.scrollY=${Math.round(window.scrollY)}` };
    }
    // Fallback for full-viewport SPAs with an inner scrollable container
    let bestScroller = null;
    let bestArea = 0;
    const all = document.querySelectorAll("main, [role='main'], div, section");
    for (const el of all) {
      if (el.scrollHeight <= el.clientHeight + 20) continue;
      const st = window.getComputedStyle(el);
      if (st.overflowY === "auto" || st.overflowY === "scroll") {
        const area = el.clientWidth * el.clientHeight;
        if (area > bestArea) {
          bestArea = area;
          bestScroller = el;
        }
      }
    }
    if (bestScroller) {
      bestScroller.scrollBy({ top: delta, behavior: "instant" });
      return { ok: true, detail: `container.scrollTop=${Math.round(bestScroller.scrollTop)}` };
    }
    return { ok: true, detail: "at_scroll_boundary" };
  }

  if (action === "press" || action === "submit") {
    const target = getDeepActiveElement();
    const k = action === "submit" ? "Enter" : String(key || "Enter");
    const keyCodeMap = {
      Enter: 13,
      Escape: 27,
      Tab: 9,
      Backspace: 8,
      Space: 32,
      " ": 32,
      ArrowDown: 40,
      ArrowUp: 38,
      ArrowLeft: 37,
      ArrowRight: 39,
    };
    const kc = keyCodeMap[k] || (k.length === 1 ? k.toUpperCase().charCodeAt(0) : 0);
    const opts = {
      key: k === "Space" ? " " : k,
      code: k === " " ? "Space" : k,
      keyCode: kc,
      which: kc,
      bubbles: true,
      cancelable: true,
      composed: true,
    };
    const notCancelled = target.dispatchEvent(new KeyboardEvent("keydown", opts));
    target.dispatchEvent(new KeyboardEvent("keypress", opts));
    target.dispatchEvent(new KeyboardEvent("keyup", opts));
    if (action === "submit" && notCancelled && target.form) {
      try {
        if (typeof target.form.requestSubmit === "function") {
          target.form.requestSubmit();
        } else {
          target.form.submit();
        }
      } catch {
        // Ignore if SPA handled submit
      }
    }
    return { ok: true, detail: `pressed ${k}` };
  }

  return { ok: false, error: `Unsupported injected action: ${action}` };
}

function injectedEvaluate(scriptSource) {
  try {
    const trimmed = String(scriptSource || "").trim();
    // Support both arrow/function expressions ("() => document.title") and plain expressions
    const fn = new Function(`"use strict"; const __val = (${trimmed}); return typeof __val === "function" ? __val() : __val;`);
    const out = fn();
    let serialized;
    if (out === undefined) {
      serialized = null;
    } else if (typeof out === "string") {
      serialized = out.slice(0, 8000);
    } else {
      try {
        const jsonStr = JSON.stringify(out);
        serialized = jsonStr && jsonStr.length > 8000 ? jsonStr.slice(0, 8000) : out;
      } catch {
        serialized = String(out).slice(0, 8000);
      }
    }
    return { ok: true, result: serialized };
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    if (msg.toLowerCase().includes("content security policy") || msg.toLowerCase().includes("unsafe-eval")) {
      return {
        ok: false,
        error:
          "This page's Content Security Policy blocks dynamic JavaScript evaluation. " +
          "Use browser_read_page, browser_click, or browser_fill instead.",
      };
    }
    return { ok: false, error: msg };
  }
}

// ---------------------------------------------------------------------------
// Extension lifecycle & popup messaging
// ---------------------------------------------------------------------------

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === "get_status") {
    sendResponse(getBridgeStatus());
    return false;
  }
  if (msg?.type === "reconnect") {
    if (nativePort) {
      try {
        nativePort.disconnect();
      } catch {
        // ignore
      }
      nativePort = null;
      daemonConnected = false;
    }
    reconnectDelayMs = 1500;
    connectNative();
    sendResponse(getBridgeStatus());
    return false;
  }
  return false;
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === RECONNECT_ALARM) {
    if (!nativePort) {
      connectNative();
    }
    return;
  }
  if (alarm.name === KEEPALIVE_ALARM) {
    if (!nativePort) {
      connectNative();
    } else {
      postToHost({ type: "ping" });
    }
  }
});

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
  connectNative();
});

chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
  connectNative();
});

// Connect immediately when the MV3 service worker wakes up
chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
connectNative();
