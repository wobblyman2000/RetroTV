let channels = [];
let selectedChannelId = null;
let isCreatingNew = false;
let formFolders = [];
let browserPath = "/run/media/dave/Media";
let playerRunning = false;
let pendingRestoreData = null;
let folderPickerMode = "channel"; // "channel" | "quick-setup"
let qsParentPath = null;
let qsShows = [];

const el = (id) => document.getElementById(id);

function showToast(msg, isError = false) {
  const t = el("toast");
  t.textContent = msg;
  t.classList.toggle("error", isError);
  t.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => t.classList.add("hidden"), 4000);
}

function fmtTime(epochSec) {
  const d = new Date(epochSec * 1000);
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function fmtDur(sec) {
  const m = Math.round(sec / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem ? `${h}h ${rem}m` : `${h}h`;
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

/* ---------- Channels ---------- */

async function loadChannels(preserveSelection = true) {
  try {
    const data = await api("/api/channels");
    channels = data.channels || [];
    renderChannelList();

    // Never hijack the form while the user is adding a new channel!
    if (preserveSelection && isCreatingNew) {
      return;
    }

    if (preserveSelection && selectedChannelId) {
      const stillExists = channels.find((c) => c.id === selectedChannelId);
      if (stillExists) {
        renderGuide(stillExists);
        return;
      }
    }

    if (channels.length > 0) {
      selectChannel(channels[0].id);
    } else {
      startNewChannelForm();
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

function renderChannelList() {
  const list = el("channel-list");
  if (!channels.length) {
    list.innerHTML = `<div class="empty-hint">No channels yet. Click "+ Add Channel" to create your first one!</div>`;
    return;
  }

  list.innerHTML = "";
  channels.forEach((ch) => {
    const item = document.createElement("div");
    item.className = `channel-item ${ch.id === selectedChannelId ? "active" : ""}`;

    const chNum = String(ch.number).padStart(2, "0");
    let nowHtml = "";
    let pct = 0;

    if (ch.has_media && ch.now_playing) {
      nowHtml = `<div class="ch-now">▶ ${escapeHtml(ch.now_playing.title)}</div>`;
      pct = Math.min(100, Math.round((ch.now_playing.offset / ch.now_playing.duration) * 100));
    } else {
      nowHtml = `<div class="ch-now error">⚠ No playable videos found</div>`;
    }

    item.innerHTML = `
      <div class="channel-item-top">
        <span class="ch-badge">CH ${chNum}</span>
        <span class="ch-title">${escapeHtml(ch.name)}</span>
        <button class="btn btn-primary btn-sm btn-quick-watch" title="Watch Now">▶</button>
      </div>
      ${nowHtml}
      <div class="ch-progress"><div class="ch-progress-bar" style="width:${pct}%"></div></div>
    `;

    item.addEventListener("click", (e) => {
      if (e.target.closest(".btn-quick-watch")) return;
      selectChannel(ch.id);
    });

    item.querySelector(".btn-quick-watch").addEventListener("click", async (e) => {
      e.stopPropagation();
      selectChannel(ch.id);
      await watchChannel(ch.id);
    });

    list.appendChild(item);
  });
}

function selectChannel(chId) {
  isCreatingNew = false;
  selectedChannelId = chId;
  const ch = channels.find((c) => c.id === chId);
  if (!ch) return;

  el("editor-heading").textContent = `CH ${String(ch.number).padStart(2, "0")} — ${ch.name}`;
  el("editor-subheading").textContent = `${ch.video_count || 0} videos • Live broadcast clock (never expires)`;
  el("input-ch-number").value = ch.number;
  el("input-ch-name").value = ch.name;
  el("select-aspect").value = ch.aspect || "auto";

  const radio = document.querySelector(`input[name="play-mode"][value="${ch.mode || "sequential"}"]`);
  if (radio) radio.checked = true;

  formFolders = [...(ch.folders || [])];
  renderFolderList();

  el("btn-restart-ep1").classList.remove("hidden");
  el("btn-delete-channel").classList.remove("hidden");

  renderChannelList();
  renderGuide(ch);
}

function startNewChannelForm() {
  isCreatingNew = true;
  selectedChannelId = null;
  const used = new Set(channels.map((c) => Number(c.number)));
  let nextNum = 1;
  while (used.has(nextNum)) nextNum++;

  el("editor-heading").textContent = "Add a New Channel";
  el("editor-subheading").textContent = "Pick a folder, choose how it plays, and click Save & Watch Now.";
  el("input-ch-number").value = nextNum;
  el("input-ch-name").value = "";
  el("select-aspect").value = "auto";
  const radio = document.querySelector(`input[name="play-mode"][value="sequential"]`);
  if (radio) radio.checked = true;

  formFolders = [];
  renderFolderList();

  el("btn-restart-ep1").classList.add("hidden");
  el("btn-delete-channel").classList.add("hidden");
  el("guide-card").classList.add("hidden");
  renderChannelList();
  el("input-ch-name").focus();
}

function renderFolderList() {
  const container = el("folder-list");
  if (!formFolders.length) {
    container.innerHTML = `<div class="empty-hint">No folders added yet. Click "📁 Pick Media Folder" above.</div>`;
    return;
  }

  container.innerHTML = "";
  formFolders.forEach((folder, idx) => {
    const row = document.createElement("div");
    row.className = "folder-chip";
    row.innerHTML = `
      <code>${escapeHtml(folder)}</code>
      <button type="button" class="btn btn-ghost btn-sm" title="Remove folder">✕</button>
    `;
    row.querySelector("button").addEventListener("click", () => {
      formFolders.splice(idx, 1);
      renderFolderList();
    });
    container.appendChild(row);
  });
}

function renderGuide(ch) {
  const card = el("guide-card");
  const list = el("guide-list");
  const meta = el("guide-meta");

  card.classList.remove("hidden");
  if (!ch.has_media || !ch.now_playing) {
    meta.textContent = ch.error || "No playable videos found.";
    list.innerHTML = `<div class="empty-hint">${escapeHtml(ch.error || "Check that your media drive is mounted.")}</div>`;
    return;
  }

  meta.textContent = `${ch.video_count} episodes total (${fmtDur(ch.total_duration)} loop)`;

  const rows = [];
  rows.push(`
    <div class="guide-row on-now">
      <span class="guide-time">ON NOW</span>
      <span class="guide-title"><strong>${escapeHtml(ch.now_playing.title)}</strong></span>
      <span class="guide-dur">${fmtDur(ch.now_playing.remaining)} left</span>
    </div>
  `);

  (ch.upcoming || []).slice(0, 8).forEach((item) => {
    rows.push(`
      <div class="guide-row">
        <span class="guide-time">${fmtTime(item.start_time)}</span>
        <span class="guide-title">${escapeHtml(item.title)}</span>
        <span class="guide-dur">${fmtDur(item.duration)}</span>
      </div>
    `);
  });

  list.innerHTML = rows.join("");
}

async function saveChannel(andWatch = false) {
  const number = parseInt(el("input-ch-number").value, 10) || 1;
  const name = el("input-ch-name").value.trim() || `Channel ${number}`;
  const mode = document.querySelector(`input[name="play-mode"]:checked`)?.value || "sequential";
  const aspect = el("select-aspect").value || "auto";

  if (!formFolders.length) {
    showToast("Please pick at least one media folder first!", true);
    return;
  }

  const btn = el("btn-save-watch");
  const origText = btn.textContent;
  btn.textContent = "⏳ Scanning videos...";
  btn.disabled = true;

  try {
    const res = await api("/api/channels", {
      method: "POST",
      body: JSON.stringify({
        id: isCreatingNew ? null : selectedChannelId,
        number,
        name,
        folders: formFolders,
        mode,
        aspect,
      }),
    });

    isCreatingNew = false;
    selectedChannelId = res.channel.id;
    await loadChannels(true);
    selectChannel(selectedChannelId);

    if (res.warning) {
      showToast(res.warning, true);
    } else if (andWatch) {
      showToast(`Saved ${name} (${res.channel.video_count} videos) — tuning TV...`);
      await watchChannel(selectedChannelId);
    } else {
      showToast(`Saved ${name} (${res.channel.video_count} videos ready!)`);
    }
  } catch (err) {
    showToast(err.message, true);
  } finally {
    btn.textContent = origText;
    btn.disabled = false;
  }
}

async function watchChannel(chId) {
  try {
    await api("/api/player/tune", {
      method: "POST",
      body: JSON.stringify({ channel_id: chId }),
    });
    await pollPlayerStatus();
  } catch (err) {
    showToast(err.message, true);
  }
}

/* ---------- Player Controls ---------- */

async function pollPlayerStatus() {
  try {
    const st = await api("/api/player/status");
    playerRunning = !!st.running;

    const dot = el("player-status-dot");
    const txt = el("player-status-text");
    const powerBtn = el("btn-power");

    if (playerRunning) {
      dot.classList.add("live");
      powerBtn.textContent = "⏹ Stop TV";
      powerBtn.classList.remove("btn-primary");
      powerBtn.classList.add("btn-danger");
      if (st.channel_name && st.now_playing) {
        const chNum = String(st.channel_number).padStart(2, "0");
        txt.textContent = `CH ${chNum} ${st.channel_name} • ${st.now_playing.title}`;
      } else {
        txt.textContent = "TV On (Idle)";
      }
    } else {
      dot.classList.remove("live");
      powerBtn.textContent = "▶ Start TV";
      powerBtn.classList.add("btn-primary");
      powerBtn.classList.remove("btn-danger");
      txt.textContent = "TV Off";
    }
  } catch {
    // Ignore transient poll errors
  }
}

/* ---------- Folder Browser Modal ---------- */

async function openFolderModal(mode = "channel") {
  folderPickerMode = mode;
  if (mode === "quick-setup") {
    el("folder-modal-title").textContent = "📁 Pick Parent Folder (e.g. TV Shows)";
    el("btn-select-current-folder").textContent = "✓ Scan Subfolders Here";
  } else {
    el("folder-modal-title").textContent = "📁 Pick a Media Folder";
    el("btn-select-current-folder").textContent = "✓ Use This Folder";
  }

  el("folder-modal").classList.remove("hidden");
  try {
    const sc = await api("/api/shortcuts");
    const bar = el("shortcuts-bar");
    bar.innerHTML = "";
    (sc.shortcuts || []).forEach((s) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "btn btn-secondary btn-sm";
      b.textContent = `📂 ${s.label}`;
      b.addEventListener("click", () => browseTo(s.path));
      bar.appendChild(b);
    });
  } catch {}
  await browseTo(browserPath);
}

async function browseTo(path) {
  try {
    const data = await api("/api/browse", {
      method: "POST",
      body: JSON.stringify({ path }),
    });
    browserPath = data.current_path;
    el("browser-current-path").textContent = data.current_path;
    if (folderPickerMode === "quick-setup") {
      el("browser-video-count").textContent = `${data.subdirs.length} subfolder${data.subdirs.length === 1 ? "" : "s"}`;
    } else {
      el("browser-video-count").textContent = `${data.total_videos} videos`;
    }
    el("btn-folder-up").onclick = () => browseTo(data.parent_path);

    const list = el("browser-list");
    if (!data.subdirs.length) {
      if (folderPickerMode === "quick-setup") {
        list.innerHTML = `<div class="empty-hint">No subfolders here. Go Up to pick the parent folder containing your shows!</div>`;
      } else {
        list.innerHTML = `<div class="empty-hint">No subfolders here (${data.total_videos} videos in this folder). Click "✓ Use This Folder" below!</div>`;
      }
      return;
    }

    list.innerHTML = "";
    data.subdirs.forEach((d) => {
      const row = document.createElement("div");
      row.className = "browser-entry";
      row.innerHTML = `<span>📁</span> <span>${escapeHtml(d.name)}</span>`;
      row.addEventListener("click", () => browseTo(d.path));
      list.appendChild(row);
    });
  } catch (err) {
    showToast(err.message, true);
  }
}

function closeFolderModal() {
  el("folder-modal").classList.add("hidden");
}

/* ---------- Quick Setup Modal ---------- */

function getQuickSetupDefaultStartNumber() {
  if (!channels.length) return 1;
  const maxNum = channels.reduce((max, c) => Math.max(max, Number(c.number) || 0), 0);
  return maxNum + 1;
}

function openQuickSetupModal() {
  qsParentPath = null;
  qsShows = [];

  const pathEl = el("qs-parent-path");
  pathEl.textContent = "No parent folder selected yet";
  pathEl.classList.add("qs-parent-placeholder");

  el("qs-error").classList.add("hidden");
  el("qs-error").textContent = "";
  el("qs-results").classList.add("hidden");
  el("qs-show-list").innerHTML = "";
  el("qs-start-number").value = getQuickSetupDefaultStartNumber();
  el("qs-mode").value = "sequential";
  el("qs-aspect").value = "auto";
  el("btn-confirm-qs").disabled = true;
  el("btn-confirm-qs").textContent = "⚡ Create Channels";

  el("quick-setup-modal").classList.remove("hidden");
}

function closeQuickSetupModal() {
  el("quick-setup-modal").classList.add("hidden");
}

function showQuickSetupError(msg) {
  el("qs-error").textContent = msg;
  el("qs-error").classList.remove("hidden");
}

async function scanQuickSetupFolder(parentPath) {
  qsParentPath = parentPath;
  const pathEl = el("qs-parent-path");
  pathEl.textContent = parentPath;
  pathEl.classList.remove("qs-parent-placeholder");

  el("qs-error").classList.add("hidden");
  el("qs-results").classList.add("hidden");
  el("btn-confirm-qs").disabled = true;

  const pickBtn = el("btn-qs-pick-folder");
  const origText = pickBtn.textContent;
  pickBtn.textContent = "⏳ Scanning...";
  pickBtn.disabled = true;

  try {
    const res = await api("/api/quick-setup/scan", {
      method: "POST",
      body: JSON.stringify({ path: parentPath }),
    });

    const shows = res.shows || [];
    if (!shows.length) {
      qsShows = [];
      showQuickSetupError("No subfolders found in this folder. Pick a parent folder that contains your TV show or movie folders.");
      return;
    }

    qsShows = shows.map((s) => ({
      ...s,
      customName: s.name,
      selected: s.video_count > 0 && !s.already_exists,
    }));

    el("qs-results").classList.remove("hidden");
    renderQuickSetupList();
  } catch (err) {
    showQuickSetupError(err.message);
  } finally {
    pickBtn.textContent = origText;
    pickBtn.disabled = false;
  }
}

function computeQuickSetupNumbers() {
  const used = new Set(channels.map((c) => Number(c.number)));
  let nextNum = Math.max(1, parseInt(el("qs-start-number").value, 10) || 1);
  const assigned = new Map();

  qsShows.forEach((s, idx) => {
    if (!s.selected) return;
    while (used.has(nextNum)) nextNum++;
    assigned.set(idx, nextNum);
    used.add(nextNum);
    nextNum++;
  });

  return assigned;
}

function updateQuickSetupSummary() {
  const assigned = computeQuickSetupNumbers();
  const selectedCount = assigned.size;
  const playableCount = qsShows.filter((s) => s.video_count > 0).length;

  el("qs-summary").textContent = `${selectedCount} of ${playableCount} playable subfolder${playableCount === 1 ? "" : "s"} selected`;

  const confirmBtn = el("btn-confirm-qs");
  confirmBtn.disabled = selectedCount === 0;
  confirmBtn.textContent =
    selectedCount > 0
      ? `⚡ Create ${selectedCount} Channel${selectedCount === 1 ? "" : "s"}`
      : "⚡ Create Channels";

  // Update channel number badges in place without rebuilding inputs
  const list = el("qs-show-list");
  qsShows.forEach((_, idx) => {
    const badge = list.querySelector(`[data-qs-badge="${idx}"]`);
    if (!badge) return;
    if (assigned.has(idx)) {
      badge.textContent = `CH ${String(assigned.get(idx)).padStart(2, "0")}`;
      badge.classList.remove("unassigned");
    } else {
      badge.textContent = "—";
      badge.classList.add("unassigned");
    }
  });
}

function renderQuickSetupList() {
  const list = el("qs-show-list");
  list.innerHTML = "";
  const assigned = computeQuickSetupNumbers();

  qsShows.forEach((show, idx) => {
    const isEmpty = show.video_count === 0;
    const row = document.createElement("div");
    row.className = `qs-show-row ${isEmpty ? "disabled" : ""}`;

    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !!show.selected;
    cb.disabled = isEmpty;
    cb.addEventListener("change", () => {
      show.selected = cb.checked;
      updateQuickSetupSummary();
    });

    const badge = document.createElement("span");
    badge.className = `ch-badge qs-ch-badge ${assigned.has(idx) ? "" : "unassigned"}`;
    badge.setAttribute("data-qs-badge", String(idx));
    badge.textContent = assigned.has(idx) ? `CH ${String(assigned.get(idx)).padStart(2, "0")}` : "—";

    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.className = "qs-name-input";
    nameInput.value = show.customName;
    nameInput.disabled = isEmpty;
    nameInput.title = show.path;
    nameInput.addEventListener("input", () => {
      show.customName = nameInput.value;
    });

    const meta = document.createElement("div");
    meta.className = "qs-meta";

    if (isEmpty) {
      meta.innerHTML = `<span class="qs-pill qs-pill-empty">0 videos</span>`;
    } else {
      const subTxt =
        show.subfolder_count > 0
          ? `${show.subfolder_count} folder${show.subfolder_count === 1 ? "" : "s"} • `
          : "";
      const vidTxt = `${show.video_count} video${show.video_count === 1 ? "" : "s"}`;
      meta.innerHTML =
        (show.already_exists ? `<span class="qs-pill qs-pill-exists">Already exists</span>` : "") +
        `<span>${subTxt}${vidTxt}</span>`;
    }

    row.appendChild(cb);
    row.appendChild(badge);
    row.appendChild(nameInput);
    row.appendChild(meta);
    list.appendChild(row);
  });

  updateQuickSetupSummary();
}

async function confirmQuickSetup() {
  const assigned = computeQuickSetupNumbers();
  const payloadShows = [];

  qsShows.forEach((show, idx) => {
    if (!show.selected || show.video_count === 0) return;
    payloadShows.push({
      name: (show.customName || show.name).trim() || show.name,
      path: show.path,
      number: assigned.get(idx),
    });
  });

  if (!payloadShows.length) {
    showQuickSetupError("Please select at least one subfolder with videos.");
    return;
  }

  const mode = el("qs-mode").value || "sequential";
  const aspect = el("qs-aspect").value || "auto";
  const startNumber = Math.max(1, parseInt(el("qs-start-number").value, 10) || 1);

  const btn = el("btn-confirm-qs");
  const origText = btn.textContent;
  btn.textContent = "⏳ Creating & scanning videos...";
  btn.disabled = true;

  try {
    const res = await api("/api/channels/quick-setup", {
      method: "POST",
      body: JSON.stringify({
        shows: payloadShows,
        mode,
        aspect,
        start_number: startNumber,
      }),
    });

    closeQuickSetupModal();
    isCreatingNew = false;
    const firstCreated = res.channels && res.channels[0];
    if (firstCreated) {
      selectedChannelId = firstCreated.id;
    }
    await loadChannels(true);
    if (firstCreated) {
      selectChannel(firstCreated.id);
    }

    showToast(`⚡ Quick Setup created ${res.created_count} channel${res.created_count === 1 ? "" : "s"}!`);
  } catch (err) {
    showQuickSetupError(err.message);
    btn.textContent = origText;
    btn.disabled = false;
  }
}

/* ---------- Backup & Restore ---------- */

async function backupChannels() {
  if (!channels.length) {
    showToast("No channels to back up yet.", true);
    return;
  }
  try {
    const res = await fetch("/api/channels/backup");
    if (!res.ok) {
      throw new Error(`Backup failed (${res.status})`);
    }
    const blob = await res.blob();
    const disp = res.headers.get("Content-Disposition") || "";
    const match = disp.match(/filename="([^"]+)"/);
    const today = new Date().toISOString().slice(0, 10);
    const filename = match ? match[1] : `retrotv-channels-${today}.json`;

    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);

    showToast(`Backed up ${channels.length} channel(s) to ${filename}`);
  } catch (err) {
    showToast(err.message, true);
  }
}

function openRestoreModal() {
  pendingRestoreData = null;
  el("input-restore-file").value = "";
  el("restore-error").classList.add("hidden");
  el("restore-error").textContent = "";
  el("restore-preview").classList.add("hidden");
  el("restore-channel-list").innerHTML = "";
  el("btn-confirm-restore").disabled = true;

  const replaceRadio = document.querySelector(`input[name="restore-mode"][value="replace"]`);
  if (replaceRadio) replaceRadio.checked = true;

  el("restore-modal").classList.remove("hidden");
}

function closeRestoreModal() {
  el("restore-modal").classList.add("hidden");
  pendingRestoreData = null;
}

function showRestoreError(msg) {
  pendingRestoreData = null;
  el("restore-preview").classList.add("hidden");
  el("btn-confirm-restore").disabled = true;
  el("restore-error").textContent = msg;
  el("restore-error").classList.remove("hidden");
}

async function handleBackupFile(file) {
  if (!file) return;
  try {
    const text = await file.text();
    const parsed = JSON.parse(text);
    const list = Array.isArray(parsed)
      ? parsed
      : parsed && Array.isArray(parsed.channels)
      ? parsed.channels
      : null;

    if (!list) {
      showRestoreError("This file doesn't look like a RetroTV channels backup.");
      return;
    }

    const valid = list.filter(
      (c) => c && typeof c === "object" && Array.isArray(c.folders) && c.folders.some((f) => String(f).trim())
    );
    if (!valid.length) {
      showRestoreError("No valid channels were found in this backup file.");
      return;
    }

    pendingRestoreData = parsed;
    el("restore-error").classList.add("hidden");

    const exportedAt = parsed && parsed.exported_at ? ` • Saved ${parsed.exported_at.replace("T", " ")}` : "";
    el("restore-summary").textContent = `${file.name} • ${valid.length} channel${valid.length === 1 ? "" : "s"}${exportedAt}`;

    const previewList = el("restore-channel-list");
    previewList.innerHTML = "";
    valid
      .slice()
      .sort((a, b) => (Number(a.number) || 999) - (Number(b.number) || 999))
      .forEach((ch, idx) => {
        const chNum = String(Number(ch.number) || idx + 1).padStart(2, "0");
        const folderCount = ch.folders.filter((f) => String(f).trim()).length;
        const row = document.createElement("div");
        row.className = "restore-ch-row";
        row.innerHTML = `
          <span class="ch-badge">CH ${chNum}</span>
          <span class="restore-ch-name">${escapeHtml(ch.name || `Channel ${chNum}`)}</span>
          <span class="restore-ch-folders">${folderCount} folder${folderCount === 1 ? "" : "s"}</span>
        `;
        previewList.appendChild(row);
      });

    el("restore-preview").classList.remove("hidden");
    el("btn-confirm-restore").disabled = false;
  } catch (err) {
    showRestoreError(`Could not read backup file: ${err.message}`);
  }
}

async function confirmRestore() {
  if (!pendingRestoreData) return;
  const mode = document.querySelector(`input[name="restore-mode"]:checked`)?.value || "replace";
  const btn = el("btn-confirm-restore");
  const origText = btn.textContent;
  btn.textContent = "⏳ Restoring...";
  btn.disabled = true;

  try {
    const res = await api("/api/channels/restore", {
      method: "POST",
      body: JSON.stringify({ backup: pendingRestoreData, mode }),
    });

    closeRestoreModal();
    isCreatingNew = false;
    selectedChannelId = null;
    await loadChannels(false);
    await pollPlayerStatus();

    let msg =
      mode === "merge"
        ? `Added ${res.restored_count} channel(s)` +
          (res.skipped_count ? ` (${res.skipped_count} duplicate(s) skipped)` : "")
        : `Restored ${res.restored_count} channel(s)!`;

    if (res.missing_folder_channels > 0) {
      msg += ` — ${res.missing_folder_channels} channel(s) have folder paths not currently found on disk.`;
    }
    showToast(msg);
  } catch (err) {
    showRestoreError(err.message);
  } finally {
    btn.textContent = origText;
    if (pendingRestoreData) btn.disabled = false;
  }
}

/* ---------- Clean Missing & Start Over ---------- */

async function cleanMissingChannels() {
  if (!channels.length) {
    showToast("No channels configured yet.");
    return;
  }

  const btn = el("btn-clean-missing");
  const origText = btn.textContent;
  btn.textContent = "⏳ Checking...";
  btn.disabled = true;

  try {
    const preview = await api("/api/channels/clean-missing", {
      method: "POST",
      body: JSON.stringify({ dry_run: true }),
    });

    const removed = preview.removed_channels || [];
    const pruned = preview.pruned_channels || [];

    if (!removed.length && !pruned.length) {
      showToast("All channel folders exist on disk — nothing to clean!");
      return;
    }

    const lines = [];
    if (removed.length) {
      lines.push(`Remove ${removed.length} channel${removed.length === 1 ? "" : "s"} whose folder(s) no longer exist:`);
      removed.slice(0, 10).forEach((ch) => {
        const chNum = String(ch.number).padStart(2, "0");
        lines.push(`  • CH ${chNum} — ${ch.name}`);
      });
      if (removed.length > 10) {
        lines.push(`  ...and ${removed.length - 10} more`);
      }
    }
    if (pruned.length) {
      if (lines.length) lines.push("");
      lines.push(`Remove missing folder path(s) from ${pruned.length} multi-folder channel${pruned.length === 1 ? "" : "s"}.`);
    }
    lines.push("");
    lines.push("Your video files on disk are never touched, and a backup is saved to channels.json.bak.");

    if (!confirm(lines.join("\n"))) return;

    const res = await api("/api/channels/clean-missing", {
      method: "POST",
      body: JSON.stringify({ dry_run: false }),
    });

    if (selectedChannelId && (res.removed_channels || []).some((c) => c.id === selectedChannelId)) {
      selectedChannelId = null;
    }
    await loadChannels(true);
    await pollPlayerStatus();

    const parts = [];
    if (res.removed_count) {
      parts.push(`removed ${res.removed_count} missing channel${res.removed_count === 1 ? "" : "s"}`);
    }
    if (res.pruned_count) {
      parts.push(`cleaned dead folders from ${res.pruned_count} channel${res.pruned_count === 1 ? "" : "s"}`);
    }
    showToast(`🧹 Done — ${parts.join(" and ")}.`);
  } catch (err) {
    showToast(err.message, true);
  } finally {
    btn.textContent = origText;
    btn.disabled = false;
  }
}

async function clearAllChannels() {
  if (!channels.length) {
    showToast("Channel list is already empty.");
    return;
  }

  const msg =
    `Start over and clear ALL ${channels.length} channel${channels.length === 1 ? "" : "s"}?\n\n` +
    `Your video files on disk are never touched, and a safety copy will be saved to channels.json.bak.`;
  if (!confirm(msg)) return;

  try {
    const res = await api("/api/channels/clear", { method: "POST" });
    isCreatingNew = false;
    selectedChannelId = null;
    await loadChannels(false);
    await pollPlayerStatus();
    showToast(`🗑 Cleared ${res.cleared_count} channel${res.cleared_count === 1 ? "" : "s"}. Ready to start fresh!`);
  } catch (err) {
    showToast(err.message, true);
  }
}

function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

/* ---------- Event Listeners ---------- */

el("btn-new-channel").addEventListener("click", startNewChannelForm);
el("btn-quick-setup").addEventListener("click", openQuickSetupModal);
el("btn-close-qs-modal").addEventListener("click", closeQuickSetupModal);
el("btn-cancel-qs-modal").addEventListener("click", closeQuickSetupModal);
el("btn-qs-pick-folder").addEventListener("click", () => openFolderModal("quick-setup"));
el("btn-qs-select-all").addEventListener("click", () => {
  qsShows.forEach((s) => {
    if (s.video_count > 0) s.selected = true;
  });
  renderQuickSetupList();
});
el("btn-qs-select-none").addEventListener("click", () => {
  qsShows.forEach((s) => {
    s.selected = false;
  });
  renderQuickSetupList();
});
el("qs-start-number").addEventListener("input", updateQuickSetupSummary);
el("btn-confirm-qs").addEventListener("click", confirmQuickSetup);

el("btn-backup-channels").addEventListener("click", backupChannels);
el("btn-restore-channels").addEventListener("click", openRestoreModal);
el("btn-clean-missing").addEventListener("click", cleanMissingChannels);
el("btn-clear-all").addEventListener("click", clearAllChannels);
el("btn-close-restore-modal").addEventListener("click", closeRestoreModal);
el("btn-cancel-restore-modal").addEventListener("click", closeRestoreModal);
el("btn-pick-backup-file").addEventListener("click", () => el("input-restore-file").click());
el("input-restore-file").addEventListener("change", (e) => {
  if (e.target.files && e.target.files[0]) {
    handleBackupFile(e.target.files[0]);
  }
});
el("btn-confirm-restore").addEventListener("click", confirmRestore);

const dropzone = el("restore-dropzone");
dropzone.addEventListener("dragover", (e) => {
  e.preventDefault();
  dropzone.classList.add("dragover");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  if (e.dataTransfer.files && e.dataTransfer.files[0]) {
    handleBackupFile(e.dataTransfer.files[0]);
  }
});

el("btn-add-folder").addEventListener("click", () => openFolderModal("channel"));
el("btn-close-modal").addEventListener("click", closeFolderModal);
el("btn-cancel-modal").addEventListener("click", closeFolderModal);

el("btn-select-current-folder").addEventListener("click", () => {
  if (folderPickerMode === "quick-setup") {
    closeFolderModal();
    scanQuickSetupFolder(browserPath);
    return;
  }

  if (!formFolders.includes(browserPath)) {
    formFolders.push(browserPath);
    renderFolderList();
    // Auto-fill channel name from folder name if empty
    if (!el("input-ch-name").value.trim()) {
      const parts = browserPath.split("/").filter(Boolean);
      el("input-ch-name").value = parts[parts.length - 1] || "My Channel";
    }
  }
  closeFolderModal();
});

el("channel-form").addEventListener("submit", (e) => {
  e.preventDefault();
  saveChannel(true);
});

el("btn-save-only").addEventListener("click", () => saveChannel(false));

el("btn-watch-this").addEventListener("click", () => {
  if (selectedChannelId) watchChannel(selectedChannelId);
});

el("btn-restart-ep1").addEventListener("click", async () => {
  if (!selectedChannelId) return;
  try {
    await api(`/api/channels/${selectedChannelId}/restart`, { method: "POST" });
    await loadChannels(true);
    showToast("Channel restarted — Episode 1 is starting right now!");
  } catch (err) {
    showToast(err.message, true);
  }
});

el("btn-delete-channel").addEventListener("click", async () => {
  if (!selectedChannelId) return;
  if (!confirm("Delete this channel? (Your video files on disk are never touched.)")) return;
  try {
    await api(`/api/channels/${selectedChannelId}`, { method: "DELETE" });
    selectedChannelId = null;
    await loadChannels(false);
    showToast("Channel deleted.");
  } catch (err) {
    showToast(err.message, true);
  }
});

el("btn-power").addEventListener("click", async () => {
  try {
    if (playerRunning) {
      await api("/api/player/stop", { method: "POST" });
    } else {
      await api("/api/player/start", {
        method: "POST",
        body: JSON.stringify({ channel_id: selectedChannelId }),
      });
    }
    await pollPlayerStatus();
  } catch (err) {
    showToast(err.message, true);
  }
});

el("btn-ch-next").addEventListener("click", async () => {
  try {
    await api("/api/player/next", { method: "POST" });
    await pollPlayerStatus();
  } catch (err) {
    showToast(err.message, true);
  }
});

el("btn-ch-prev").addEventListener("click", async () => {
  try {
    await api("/api/player/prev", { method: "POST" });
    await pollPlayerStatus();
  } catch (err) {
    showToast(err.message, true);
  }
});

el("btn-vol-up").addEventListener("click", () =>
  api("/api/player/volume", { method: "POST", body: JSON.stringify({ action: "up" }) }).catch(() => {})
);
el("btn-vol-down").addEventListener("click", () =>
  api("/api/player/volume", { method: "POST", body: JSON.stringify({ action: "down" }) }).catch(() => {})
);
el("btn-mute").addEventListener("click", () =>
  api("/api/player/volume", { method: "POST", body: JSON.stringify({ action: "mute" }) }).catch(() => {})
);
el("btn-fullscreen").addEventListener("click", () =>
  api("/api/player/fullscreen", { method: "POST" }).catch(() => {})
);

/* ---------- Init ---------- */
loadChannels(false);
pollPlayerStatus();
setInterval(() => {
  pollPlayerStatus();
  loadChannels(true);
}, 15000);
