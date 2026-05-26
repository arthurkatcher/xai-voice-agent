const TARGET_RATE = 24000;

const statusEl = document.querySelector("#status");
const historyEl = document.querySelector("#history");
const transcriptEl = document.querySelector("#transcript");
const micButton = document.querySelector("#mic");
const newButton = document.querySelector("#new-dialogue");
const tokenTotalEl = document.querySelector("#token-total");
const tokenDetailEl = document.querySelector("#token-detail");

const settingsForm = document.querySelector("#settings-form");
const settingsMetaEl = document.querySelector("#settings-meta");
const settingsStatusEl = document.querySelector("#settings-status");
const settingsVersionsEl = document.querySelector("#settings-versions");
const fieldInstructions = document.querySelector("#setting-instructions");
const fieldVoice = document.querySelector("#setting-voice");
const fieldTemperature = document.querySelector("#setting-temperature");
const fieldMaxTokens = document.querySelector("#setting-max-tokens");
const fieldVadThreshold = document.querySelector("#setting-vad-threshold");
const fieldVadSilence = document.querySelector("#setting-vad-silence");

const TRASH_ICON_SVG = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18"></path><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path><path d="M19 6l-1.2 13a2 2 0 0 1-2 1.8h-7.6a2 2 0 0 1-2-1.8L5 6"></path><path d="M10 11v6"></path><path d="M14 11v6"></path></svg>`;

let conversations = [];
let currentConversation = null;
let messages = [];
let isDraftConversation = false;
let socket = null;
let mediaStream = null;
let inputContext = null;
let outputContext = null;
let processor = null;
let nextPlayTime = 0;
let audioSources = [];
let connected = false;
let assistantActive = false;
let userMessageOpen = false;
let currentAssistantText = "";
let usage = { input_tokens: 0, output_tokens: 0, total_tokens: 0 };
let tokenCountPending = false;

let currentSettings = null;
let expandedMessageId = null;
const messageSettingsCache = new Map();

function setStatus(text) {
  statusEl.textContent = text;
}

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function normalizeMessage(message = {}) {
  return {
    ...message,
    input_tokens: Number(message.input_tokens || 0),
    input_tokens_estimated: Number(message.input_tokens_estimated || 0),
    output_tokens: Number(message.output_tokens || 0),
    total_tokens: Number(message.total_tokens || 0),
    tokens_pending: Boolean(message.tokens_pending),
    settings_version_id: message.settings_version_id || null,
  };
}

function hasFinalTokenCount(message) {
  if (message.role !== "assistant") return false;
  return Number(message.input_tokens || 0) > 0
    || Number(message.output_tokens || 0) > 0
    || Number(message.total_tokens || 0) > 0;
}

function messageTokenMarkup(message) {
  if (message.role !== "assistant") return "";
  if (message.tokens_pending && !hasFinalTokenCount(message)) {
    return '<span class="message-token-meta loading"><span class="token-skeleton message-token-skeleton"></span></span>';
  }
  if (!hasFinalTokenCount(message)) return "";
  const input = Number(message.input_tokens || 0);
  const output = Number(message.output_tokens || 0);
  return `<span class="message-token-meta">In ${input} / Out ${output}</span>`;
}

function settingsToggleMarkup(message) {
  if (message.role !== "assistant") return "";
  if (!message.id || !message.settings_version_id) return "";
  const open = message.id === expandedMessageId;
  return `<button class="message-settings-toggle" data-action="toggle-settings" data-message-id="${escapeHtml(message.id)}">${open ? "Hide settings" : "Settings"}</button>`;
}

function renderMessageSettings(message) {
  if (message.id !== expandedMessageId) return "";
  const snapshot = messageSettingsCache.get(message.id);
  if (snapshot === "loading") {
    return `<div class="message-settings"><span class="token-skeleton" style="width:160px"></span></div>`;
  }
  if (snapshot === "error" || !snapshot) {
    return `<div class="message-settings"><em>No settings snapshot recorded for this message.</em></div>`;
  }
  return `
    <div class="message-settings">
      <div class="version-id">version ${escapeHtml(snapshot.id)} · ${escapeHtml(snapshot.created_at)}${snapshot.is_current ? " · current" : ""}</div>
      <dl>
        <dt>Voice</dt><dd>${escapeHtml(snapshot.voice)}</dd>
        <dt>Temperature</dt><dd>${snapshot.temperature}</dd>
        <dt>Max output tokens</dt><dd>${snapshot.max_response_output_tokens}</dd>
        <dt>VAD threshold</dt><dd>${snapshot.vad_threshold}</dd>
        <dt>VAD silence (ms)</dt><dd>${snapshot.vad_silence_ms}</dd>
        <dt>Instructions</dt><dd>${escapeHtml(snapshot.instructions)}</dd>
      </dl>
    </div>`;
}

function renderMessages() {
  if (!messages.length) {
    transcriptEl.innerHTML = '<div class="empty-state">Start talking.</div>';
    return;
  }

  transcriptEl.innerHTML = messages.map((message) => `
    <article class="message ${message.role}" data-message-id="${escapeHtml(message.id || "")}">
      <div class="message-topline">
        <span class="message-label">${message.role === "user" ? "You" : "Grok"}</span>
        ${messageTokenMarkup(message)}
        ${settingsToggleMarkup(message)}
      </div>
      <div class="message-text">${escapeHtml(message.text)}</div>
      ${renderMessageSettings(message)}
    </article>
  `).join("");
  transcriptEl.scrollTop = transcriptEl.scrollHeight;
}

function renderHistory() {
  const items = [];

  if (currentConversation && isDraftConversation) {
    items.push(`
      <div class="history-row active draft" data-id="${currentConversation.id}">
        <button class="history-main" data-id="${currentConversation.id}">
          <span class="history-title">Draft dialogue</span>
          <span class="history-meta">Not saved yet</span>
        </button>
      </div>
    `);
  }

  items.push(...conversations.map((conversation) => `
    <div class="history-row ${conversation.id === currentConversation?.id ? "active" : ""}" data-id="${conversation.id}">
      <button class="history-main" data-id="${conversation.id}">
        <span class="history-title ${conversation.title_status === "loading" ? "loading-title" : ""}">
          ${conversation.title_status === "loading" ? "Naming dialogue" : escapeHtml(conversation.title || "New dialogue")}
        </span>
        <span class="history-meta">${conversation.total_tokens || 0} tokens</span>
      </button>
      <button class="history-delete" type="button" data-id="${conversation.id}" aria-label="Delete dialogue" title="Delete dialogue">${TRASH_ICON_SVG}</button>
    </div>
  `));

  historyEl.innerHTML = items.join("");
}

function renderUsage(nextUsage = usage) {
  usage = nextUsage || usage;
  const billedTotal = usage.total_tokens ?? 0;
  const input = usage.input_tokens ?? 0;
  const output = usage.output_tokens ?? 0;

  tokenTotalEl.textContent = billedTotal;
  if (tokenCountPending) {
    tokenDetailEl.innerHTML = '<span class="token-skeleton token-detail-skeleton"></span>';
  } else {
    tokenDetailEl.textContent = `In ${input} / Out ${output}`;
  }

  if (currentConversation) {
    currentConversation.total_tokens = billedTotal;
    if (!isDraftConversation) syncCurrentConversationSummary();
    renderHistory();
  }
}

function setTokenCountPending(pending) {
  tokenCountPending = pending;
  renderUsage(usage);
}

async function loadConversations(selectId = null) {
  conversations = await fetch("/api/conversations").then((r) => r.json());
  if (!currentConversation || selectId) {
    const chosen = conversations.find((c) => c.id === selectId) || conversations[0];
    if (chosen) {
      await selectConversation(chosen.id, false);
    } else if (!currentConversation) {
      await createDraftConversation();
    }
  }
  renderHistory();
}

async function createDraftConversation() {
  currentConversation = await fetch("/api/conversations", { method: "POST" }).then((r) => r.json());
  isDraftConversation = true;
  messages = [];
  usage = currentConversation.usage || { input_tokens: 0, output_tokens: 0, total_tokens: 0 };
  tokenCountPending = false;
  userMessageOpen = false;
  currentAssistantText = "";
  assistantActive = false;
  expandedMessageId = null;
  renderMessages();
  renderUsage(usage);
  renderHistory();
}

function syncCurrentConversationSummary() {
  if (!currentConversation) return;
  const total = currentConversation.total_tokens ?? usage.total_tokens ?? 0;
  const summary = {
    id: currentConversation.id,
    title: currentConversation.title || "New dialogue",
    title_status: currentConversation.title_status || "draft",
    total_tokens: total,
    updated_at: new Date().toISOString(),
  };
  const i = conversations.findIndex((c) => c.id === currentConversation.id);
  if (i >= 0) {
    conversations[i] = { ...conversations[i], ...summary };
  } else if (!isDraftConversation) {
    conversations.unshift(summary);
  }
}

async function selectConversation(id, rerenderHistory = true) {
  currentConversation = await fetch(`/api/conversations/${id}`).then((r) => r.json());
  isDraftConversation = false;
  messages = (currentConversation.messages || []).map(normalizeMessage);
  usage = currentConversation.usage || { input_tokens: 0, output_tokens: 0, total_tokens: 0 };
  tokenCountPending = false;
  userMessageOpen = false;
  currentAssistantText = "";
  assistantActive = false;
  expandedMessageId = null;
  renderMessages();
  renderUsage(usage);
  if (rerenderHistory) renderHistory();
}

async function newDialogue() {
  await disconnect();
  await createDraftConversation();
}

async function deleteConversationById(id) {
  if (!id) return;
  if (!confirm("Delete this dialogue permanently?")) return;
  await disconnect();
  await fetch(`/api/conversations/${encodeURIComponent(id)}`, { method: "DELETE" });
  if (currentConversation?.id === id) {
    currentConversation = null;
    messages = [];
    usage = { input_tokens: 0, output_tokens: 0, total_tokens: 0 };
    tokenCountPending = false;
    renderMessages();
    renderUsage(usage);
  }
  await loadConversations();
}

window.deleteConversationById = deleteConversationById;

function upsertUser(text, id) {
  isDraftConversation = false;
  if (currentConversation?.title_status === "draft") {
    currentConversation.title_status = "loading";
  }
  if (userMessageOpen && messages.at(-1)?.role === "user") {
    messages.at(-1).text = text;
    if (id) messages.at(-1).id = id;
    if (currentSettings) messages.at(-1).settings_version_id = currentSettings.id;
  } else {
    messages.push(normalizeMessage({
      id,
      role: "user",
      text,
      settings_version_id: currentSettings?.id || null,
    }));
    userMessageOpen = true;
  }
  syncCurrentConversationSummary();
  renderMessages();
  renderHistory();
}

function applyTitleStatus(message) {
  if (!currentConversation || message.conversation_id !== currentConversation.id) return;
  currentConversation.title_status = message.title_status;
  if (message.title) currentConversation.title = message.title;
  isDraftConversation = false;
  syncCurrentConversationSummary();
  renderHistory();
}

function appendAssistant(delta, id) {
  assistantActive = true;
  userMessageOpen = false;
  currentAssistantText += delta;
  if (messages.at(-1)?.role === "assistant") {
    messages.at(-1).text = currentAssistantText;
    if (id) messages.at(-1).id = id;
    if (currentSettings) messages.at(-1).settings_version_id = currentSettings.id;
    if (!hasFinalTokenCount(messages.at(-1))) messages.at(-1).tokens_pending = true;
  } else {
    messages.push(normalizeMessage({
      id,
      role: "assistant",
      text: currentAssistantText,
      tokens_pending: true,
      settings_version_id: currentSettings?.id || null,
    }));
  }
  renderMessages();
}

function applyMessageUsage(messageUsage = {}) {
  let changed = false;
  for (const [messageId, tokens] of Object.entries(messageUsage || {})) {
    const message = messages.find((item) => item.id === messageId);
    if (!message) continue;
    message.input_tokens = Number(tokens.input_tokens || 0);
    message.input_tokens_estimated = Number(tokens.input_tokens_estimated || 0);
    message.output_tokens = Number(tokens.output_tokens || 0);
    message.total_tokens = Number(tokens.total_tokens || 0);
    message.tokens_pending = false;
    changed = true;
  }
  if (changed) renderMessages();
}

function floatToPcm16(float32) {
  const pcm = new Int16Array(float32.length);
  for (let i = 0; i < float32.length; i += 1) {
    const sample = Math.max(-1, Math.min(1, float32[i]));
    pcm[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
  }
  return pcm;
}

function resample(input, sourceRate, targetRate) {
  if (sourceRate === targetRate) return input;
  const ratio = sourceRate / targetRate;
  const length = Math.floor(input.length / ratio);
  const output = new Float32Array(length);
  for (let i = 0; i < length; i += 1) output[i] = input[Math.floor(i * ratio)];
  return output;
}

function arrayBufferToBase64(buffer) {
  let binary = "";
  const bytes = new Uint8Array(buffer);
  for (let i = 0; i < bytes.byteLength; i += 1) binary += String.fromCharCode(bytes[i]);
  return btoa(binary);
}

function base64ToArrayBuffer(base64) {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes.buffer;
}

async function startMic() {
  mediaStream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  inputContext = new AudioContext();
  outputContext = new AudioContext({ sampleRate: TARGET_RATE });
  const source = inputContext.createMediaStreamSource(mediaStream);
  processor = inputContext.createScriptProcessor(2048, 1, 1);
  processor.onaudioprocess = (event) => {
    if (!socket || socket.readyState !== WebSocket.OPEN) return;
    const input = event.inputBuffer.getChannelData(0);
    const resampled = resample(input, inputContext.sampleRate, TARGET_RATE);
    const pcm = floatToPcm16(resampled);
    socket.send(JSON.stringify({ type: "audio", audio: arrayBufferToBase64(pcm.buffer) }));
  };
  source.connect(processor);
  processor.connect(inputContext.destination);
}

function playPcm(base64) {
  if (!outputContext) return;
  const pcm = new Int16Array(base64ToArrayBuffer(base64));
  const buffer = outputContext.createBuffer(1, pcm.length, TARGET_RATE);
  const channel = buffer.getChannelData(0);
  for (let i = 0; i < pcm.length; i += 1) channel[i] = pcm[i] / 32768;

  const source = outputContext.createBufferSource();
  source.buffer = buffer;
  source.connect(outputContext.destination);
  source.onended = () => { audioSources = audioSources.filter((item) => item !== source); };
  const startAt = Math.max(outputContext.currentTime, nextPlayTime);
  source.start(startAt);
  nextPlayTime = startAt + buffer.duration;
  audioSources.push(source);
}

function stopPlayback() {
  assistantActive = false;
  currentAssistantText = "";
  nextPlayTime = outputContext ? outputContext.currentTime : 0;
  for (const source of audioSources) {
    try { source.stop(); } catch { /* already stopped */ }
  }
  audioSources = [];
}

async function connect() {
  if (!currentConversation) await loadConversations();
  if (!currentConversation) await createDraftConversation();
  try {
    await maybeAutosaveSettings();
  } catch (e) {
    setStatus(e.message);
    return;
  }
  await startMic();
  socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/${currentConversation.id}`);

  socket.onopen = () => {
    connected = true;
    micButton.classList.add("live");
    micButton.textContent = "Stop";
    setStatus("Connecting...");
  };

  socket.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (message.type === "ready") {
      setStatus("Listening");
    } else if (message.type === "speech_started" || message.type === "interrupted") {
      stopPlayback();
      userMessageOpen = false;
      setStatus("Listening to you");
    } else if (message.type === "user_transcript") {
      upsertUser(message.text, message.id);
      setTokenCountPending(true);
    } else if (message.type === "assistant_delta") {
      appendAssistant(message.text, message.id);
      setTokenCountPending(true);
    } else if (message.type === "assistant_done") {
      assistantActive = false;
      currentAssistantText = "";
      if (message.id) {
        const last = messages.at(-1);
        if (last?.role === "assistant") {
          last.id = message.id;
          if (currentSettings) last.settings_version_id = currentSettings.id;
        }
        renderMessages();
      }
    } else if (message.type === "audio") {
      playPcm(message.audio);
    } else if (message.type === "usage_update") {
      tokenCountPending = false;
      renderUsage(message.usage);
      applyMessageUsage(message.message_usage);
    } else if (message.type === "title_loading" || message.type === "title_update") {
      applyTitleStatus(message);
    } else if (message.type === "error") {
      setStatus(message.message);
    }
  };

  socket.onclose = () => {
    connected = false;
    micButton.classList.remove("live");
    micButton.textContent = "Start Talking";
    setStatus("Disconnected");
    stopPlayback();
  };
}

async function disconnect() {
  if (socket) socket.close();
  socket = null;
  connected = false;
  if (processor) processor.disconnect();
  if (inputContext) await inputContext.close();
  if (mediaStream) mediaStream.getTracks().forEach((track) => track.stop());
  processor = null;
  inputContext = null;
  mediaStream = null;
  stopPlayback();
  micButton.classList.remove("live");
  micButton.textContent = "Start Talking";
  setStatus("Disconnected");
}

// ----- settings pane -----
function applySettingsToForm(s) {
  if (!s) return;
  fieldInstructions.value = s.instructions ?? "";
  fieldVoice.value = s.voice ?? "eve";
  fieldTemperature.value = s.temperature ?? 0.8;
  fieldMaxTokens.value = s.max_response_output_tokens ?? 4096;
  fieldVadThreshold.value = s.vad_threshold ?? 0.85;
  fieldVadSilence.value = s.vad_silence_ms ?? 800;
}

function updateSettingsMeta(s) {
  if (!s) {
    settingsMetaEl.textContent = "—";
    return;
  }
  settingsMetaEl.textContent = `Current version · ${s.id} · ${s.created_at}`;
}

function formToSettings() {
  return {
    voice: fieldVoice.value.trim(),
    instructions: fieldInstructions.value,
    temperature: Number(fieldTemperature.value),
    max_response_output_tokens: parseInt(fieldMaxTokens.value, 10),
    vad_threshold: Number(fieldVadThreshold.value),
    vad_silence_ms: parseInt(fieldVadSilence.value, 10),
  };
}

function flashStatus(text, kind = "") {
  settingsStatusEl.textContent = text;
  settingsStatusEl.className = "settings-status" + (kind ? " " + kind : "");
  if (text) {
    setTimeout(() => {
      if (settingsStatusEl.textContent === text) {
        settingsStatusEl.textContent = "";
        settingsStatusEl.className = "settings-status";
      }
    }, 2400);
  }
}

function settingsEqual(a, b) {
  if (!a || !b) return false;
  return (
    a.voice === b.voice
    && a.instructions === b.instructions
    && Number(a.temperature) === Number(b.temperature)
    && Number(a.max_response_output_tokens) === Number(b.max_response_output_tokens)
    && Number(a.vad_threshold) === Number(b.vad_threshold)
    && Number(a.vad_silence_ms) === Number(b.vad_silence_ms)
  );
}

function refreshDirtyState() {
  if (!currentSettings) return;
  const dirty = !settingsEqual(formToSettings(), currentSettings);
  if (dirty) {
    settingsStatusEl.textContent = "Unsaved changes — will auto-save on next Start Talking.";
    settingsStatusEl.className = "settings-status dirty";
  } else {
    settingsStatusEl.textContent = "";
    settingsStatusEl.className = "settings-status";
  }
}

async function loadSettings() {
  try {
    const response = await fetch("/api/settings");
    if (!response.ok) throw new Error("HTTP " + response.status);
    currentSettings = await response.json();
    applySettingsToForm(currentSettings);
    updateSettingsMeta(currentSettings);
    refreshDirtyState();
    await loadSettingsVersions();
  } catch (e) {
    settingsMetaEl.textContent = "Failed to load settings";
  }
}

async function loadSettingsVersions() {
  try {
    const versions = await fetch("/api/settings/versions").then((r) => r.json());
    settingsVersionsEl.innerHTML = versions.map((v) => `
      <button type="button" class="settings-version-row ${v.is_current ? "is-current" : ""}" data-id="${escapeHtml(v.id)}" title="Select this version">
        <span><span class="version-voice">${escapeHtml(v.voice)}</span> · <span class="version-when">${escapeHtml(v.created_at)}</span></span>
        ${v.is_current ? '<span class="version-current">current</span>' : ""}
      </button>
    `).join("");
  } catch {
    settingsVersionsEl.innerHTML = '<p class="version-when">Unavailable</p>';
  }
}

async function selectSettingsVersion(versionId) {
  try {
    const response = await fetch(`/api/settings/${encodeURIComponent(versionId)}/select`, { method: "POST" });
    if (!response.ok) throw new Error("HTTP " + response.status);
    currentSettings = await response.json();
    applySettingsToForm(currentSettings);
    updateSettingsMeta(currentSettings);
    await loadSettingsVersions();
    flashStatus("Switched to selected version.", "success");
  } catch (e) {
    flashStatus("Could not switch: " + e.message, "error");
  }
}

async function maybeAutosaveSettings() {
  if (!currentSettings) return;
  const candidate = formToSettings();
  if (settingsEqual(candidate, currentSettings)) return;
  const response = await fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(candidate),
  });
  if (!response.ok) throw new Error("Settings auto-save failed: HTTP " + response.status);
  currentSettings = await response.json();
  applySettingsToForm(currentSettings);
  updateSettingsMeta(currentSettings);
  refreshDirtyState();
  await loadSettingsVersions();
}

settingsForm.addEventListener("input", refreshDirtyState);
settingsVersionsEl.addEventListener("click", async (event) => {
  const row = event.target.closest(".settings-version-row");
  if (!row) return;
  await selectSettingsVersion(row.dataset.id);
});

// ----- expandable per-message settings -----
async function fetchMessageSettings(messageId) {
  if (messageSettingsCache.has(messageId)
      && messageSettingsCache.get(messageId) !== "loading") {
    return messageSettingsCache.get(messageId);
  }
  messageSettingsCache.set(messageId, "loading");
  renderMessages();
  try {
    const response = await fetch(`/api/messages/${encodeURIComponent(messageId)}/settings`);
    if (!response.ok) throw new Error("HTTP " + response.status);
    const snapshot = await response.json();
    messageSettingsCache.set(messageId, snapshot);
  } catch {
    messageSettingsCache.set(messageId, "error");
  }
  renderMessages();
}

transcriptEl.addEventListener("click", async (event) => {
  const toggle = event.target.closest('[data-action="toggle-settings"]');
  if (!toggle) return;
  const id = toggle.dataset.messageId;
  if (expandedMessageId === id) {
    expandedMessageId = null;
    renderMessages();
    return;
  }
  expandedMessageId = id;
  renderMessages();
  if (!messageSettingsCache.has(id)) await fetchMessageSettings(id);
});

micButton.addEventListener("click", async () => {
  if (connected) await disconnect();
  else await connect();
});

newButton.addEventListener("click", newDialogue);

historyEl.addEventListener("click", async (event) => {
  const deleteButton = event.target.closest(".history-delete");
  if (deleteButton) {
    event.preventDefault();
    event.stopPropagation();
    await deleteConversationById(deleteButton.dataset.id);
    return;
  }

  const button = event.target.closest(".history-main");
  if (!button) return;
  if (isDraftConversation && button.dataset.id === currentConversation?.id) return;
  await disconnect();
  await selectConversation(button.dataset.id);
});

loadConversations();
loadSettings();
