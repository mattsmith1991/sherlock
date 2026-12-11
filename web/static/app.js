/* Sherlock Web — client application. */
(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  const STATUS = {
    Claimed: { label: "Found", tone: "claimed" },
    Available: { label: "Available", tone: "available" },
    Unknown: { label: "Error", tone: "unknown" },
    Illegal: { label: "Invalid", tone: "illegal" },
    WAF: { label: "Blocked", tone: "waf" },
  };

  const DETECTIONS = {
    status_code: "Status code",
    message: "Page content",
    response_url: "Redirect URL",
  };

  const state = {
    meta: null,
    sites: [],
    scope: "all",
    selectedSites: new Set(),
    includeNsfw: false,
    jobId: null,
    job: null,
    results: [],
    cursor: 0,
    filter: "all",
    query: "",
    pollTimer: null,
    running: false,
    cancelling: false,
    pollFailures: 0,
    renderKey: "",
    emailSummaryKey: "",
    view: "search",
    pickerSelection: new Set(),
    pickerShowNsfw: false,
    detailCache: new Map(),
    detailName: null,
  };

  /* ------------------------------------------------------------------ */
  /* Helpers                                                            */
  /* ------------------------------------------------------------------ */

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function svgIcon(id, className = "icon") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", className);
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#${id}`);
    svg.append(use);
    return svg;
  }

  function emptyStats() {
    return { claimed: 0, available: 0, unknown: 0, illegal: 0, waf: 0, checked: 0 };
  }

  function statusMeta(status) {
    return STATUS[status] || { label: status || "Unknown", tone: "unknown" };
  }

  function detectionLabel(values) {
    const list = Array.isArray(values) ? values : [values].filter(Boolean);
    if (!list.length) return "Unknown";
    return list.map((value) => DETECTIONS[value] || value).join(" + ");
  }

  function hueFor(text) {
    let hue = 0;
    for (let index = 0; index < text.length; index += 1) {
      hue = (hue * 31 + text.charCodeAt(index)) % 360;
    }
    return hue;
  }

  function applyAvatar(node, siteName) {
    node.style.setProperty("--hue", hueFor(siteName));
    const first = Array.from(siteName.trim())[0] || "?";
    node.textContent = first.toUpperCase();
  }

  function shortUrl(raw) {
    if (!raw) return "—";
    try {
      const url = new URL(raw);
      const path = `${url.pathname}${url.search}`.replace(/\/$/, "");
      return `${url.hostname.replace(/^www\./, "")}${path}`;
    } catch (_error) {
      return raw.replace(/^https?:\/\//, "").replace(/\/$/, "");
    }
  }

  function formatDuration(seconds) {
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (hours > 0) {
      return `${hours}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
    }
    return `${minutes}:${String(secs).padStart(2, "0")}`;
  }

  function isTypingTarget(target) {
    if (!target) return false;
    const tag = target.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable;
  }

  function syncToggleChip(node, on) {
    if (node) node.classList.toggle("is-on", Boolean(on));
  }

  function toast(message, tone = "info") {
    const node = $("#toast");
    if (!node) return;
    node.hidden = false;
    node.textContent = message;
    node.className = `toast is-visible ${tone === "info" ? "" : tone}`.trim();
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => {
      node.className = "toast";
    }, 3800);
  }

  async function api(path, options = {}) {
    const response = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    if (!response.ok) {
      let message = `${response.status} ${response.statusText}`;
      try {
        const body = await response.json();
        if (typeof body.detail === "string") {
          message = body.detail;
        } else if (Array.isArray(body.detail)) {
          message = body.detail.map((item) => item.msg || "Invalid request").join(" ");
        } else if (body.detail) {
          message = JSON.stringify(body.detail);
        }
      } catch (_error) {
        /* keep the status text */
      }
      throw new Error(message);
    }
    return response.json();
  }

  /* ------------------------------------------------------------------ */
  /* Views                                                              */
  /* ------------------------------------------------------------------ */

  function setView(view) {
    state.view = view;
    $("#view-search").hidden = view !== "search";
    $("#view-sites").hidden = view !== "sites";
    $$("[data-nav]").forEach((link) => {
      link.classList.toggle("is-active", link.dataset.nav === view);
    });
    if (view === "sites") renderDirectory();
    window.scrollTo(0, 0);
  }

  function route() {
    setView(window.location.hash.startsWith("#/sites") ? "sites" : "search");
  }

  function openModal(node, focusTarget) {
    if (!node) return;
    node.hidden = false;
    document.body.classList.add("no-scroll");
    if (focusTarget) {
      window.setTimeout(() => focusTarget.focus(), 60);
    }
  }

  function closeModal(node) {
    if (!node) return;
    node.hidden = true;
    if ($("#picker-modal").hidden && $("#site-modal").hidden) {
      document.body.classList.remove("no-scroll");
    }
  }

  /* ------------------------------------------------------------------ */
  /* Scope and picker                                                   */
  /* ------------------------------------------------------------------ */

  function eligibleSiteCount() {
    if (state.sites.length) {
      return state.sites.filter((site) => state.includeNsfw || !site.nsfw).length;
    }
    if (state.meta) {
      return state.meta.sites - (state.includeNsfw ? 0 : state.meta.nsfw);
    }
    return 481;
  }

  function updateScope() {
    const count = state.scope === "custom" ? state.selectedSites.size : eligibleSiteCount();
    $("#scope-label").textContent = state.scope === "custom" ? "Custom scope" : "All sites";
    $("#scope-count").textContent = count;
    $("#scope-note").textContent = `${count} site${count === 1 ? "" : "s"} will be checked`;
  }

  function openPicker() {
    if (!state.sites.length) {
      toast("The site list is still loading.", "error");
      return;
    }
    if (state.scope === "custom") {
      state.pickerSelection = new Set(state.selectedSites);
    } else {
      state.pickerSelection = new Set(
        state.sites
          .filter((site) => state.includeNsfw || !site.nsfw)
          .map((site) => site.name)
      );
    }
    state.pickerShowNsfw = state.includeNsfw;
    $("#picker-nsfw").checked = state.pickerShowNsfw;
    syncToggleChip($("#picker-nsfw").closest(".toggle-label"), state.pickerShowNsfw);
    $("#picker-search").value = "";
    renderPicker();
    openModal($("#picker-modal"), $("#picker-search"));
  }

  function pickerFilteredSites() {
    const query = $("#picker-search").value.trim().toLowerCase();
    return state.sites.filter((site) => {
      if (!state.pickerShowNsfw && site.nsfw) return false;
      if (!query) return true;
      return (
        site.name.toLowerCase().includes(query) ||
        site.domain.toLowerCase().includes(query)
      );
    });
  }

  function renderPicker() {
    const list = $("#picker-list");
    if (!list) return;
    const rows = pickerFilteredSites();

    const fragment = document.createDocumentFragment();
    if (!rows.length) {
      fragment.append(el("p", "picker-empty", "No sites match this filter."));
    }
    rows.forEach((site) => {
      const label = el("label", "picker-row");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.dataset.picker = site.name;
      input.checked = state.pickerSelection.has(site.name);

      const check = el("span", "picker-check");
      check.append(svgIcon("i-check", "icon icon-xs"));

      const avatar = el("span", "site-avatar");
      applyAvatar(avatar, site.name);

      const name = el("span", "picker-name", site.name);
      const tag = el("span", "picker-nsfw", "NSFW");
      const domain = el("span", "picker-domain", site.domain);

      label.append(input, check, avatar, name);
      if (site.nsfw) label.append(tag);
      label.append(domain);
      fragment.append(label);
    });
    list.replaceChildren(fragment);
    updatePickerCount();
  }

  function updatePickerCount() {
    const count = state.pickerSelection.size;
    $("#picker-count").textContent = `${count} selected`;
    $("#picker-apply").disabled = count === 0;
  }

  function applyPicker() {
    const selection = new Set(state.pickerSelection);
    if (!selection.size) {
      toast("Choose at least one site.", "error");
      return;
    }
    const hasNsfw = state.sites.some((site) => site.nsfw && selection.has(site.name));
    if (hasNsfw && !state.includeNsfw) {
      state.includeNsfw = true;
      $("#nsfw-toggle").checked = true;
      syncToggleChip($("#nsfw-chip"), true);
    }
    const eligible = state.sites.filter((site) => state.includeNsfw || !site.nsfw);
    const allChosen =
      eligible.length > 0 &&
      selection.size === eligible.length &&
      eligible.every((site) => selection.has(site.name));

    state.selectedSites = selection;
    state.scope = allChosen ? "all" : "custom";
    updateScope();
    closeModal($("#picker-modal"));
    toast(
      allChosen ? "Search scope set to all sites." : `${selection.size} sites selected.`,
      "success"
    );
  }

  /* ------------------------------------------------------------------ */
  /* Search                                                             */
  /* ------------------------------------------------------------------ */

  function setRunning(running) {
    state.running = running;
    const button = $("#search-btn");
    button.disabled = running;
    button.querySelector("span").textContent = running ? "Searching…" : "Search";
    $("#cancel-btn").hidden = !running;
    if (!running) state.cancelling = false;
  }

  function resetForSearch(rawInput) {
    clearTimeout(state.pollTimer);
    state.jobId = null;
    state.job = null;
    state.results = [];
    state.cursor = 0;
    state.filter = "all";
    state.query = "";
    state.renderKey = "";
    state.emailSummaryKey = "";
    state.cancelling = false;
    state.pollFailures = 0;

    $("#result-filter").value = "";
    $("#result-list").replaceChildren();
    $("#results-loading").hidden = false;
    $("#results-empty").hidden = true;
    $("#email-summary").hidden = true;
    $("#email-summary-groups").replaceChildren();
    $("#email-summary-count").textContent = "";
    $("#results").hidden = false;
    $("#how-it-works").hidden = true;

    $$(".tab").forEach((tab) => {
      const active = tab.dataset.filter === "all";
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
    });

    const runPanel = $("#run-panel");
    runPanel.hidden = false;
    runPanel.dataset.state = "queued";
    $("#run-state").textContent = "Starting";
    $("#run-title").textContent = rawInput.length > 44 ? `${rawInput.slice(0, 44)}…` : rawInput;
    $("#run-timer").textContent = "0:00";
    $("#run-progress").textContent = "Preparing the search";
    $("#run-found").querySelector("b").textContent = "0";
    $("#progress-fill").style.width = "0%";
    $("#results-sub").textContent = "Waiting for the first result.";
    $("#copy-btn").disabled = true;
    $("#export-btn").disabled = true;
    $("#cancel-btn").disabled = true;
    $("#cancel-btn").hidden = false;
    syncToggleChip($("#nsfw-chip"), state.includeNsfw);
    updateStats();
  }

  async function startSearch(event) {
    event.preventDefault();
    if (state.running) return;

    const raw = $("#usernames").value.trim();
    if (!raw) {
      $("#input-shell").classList.add("is-invalid");
      $("#usernames").focus();
      toast("Enter a username to search.", "error");
      return;
    }
    $("#input-shell").classList.remove("is-invalid");

    const timeout = Math.min(300, Math.max(1, Number($("#timeout").value) || 30));
    $("#timeout").value = String(timeout);

    const payload = {
      usernames: [raw],
      sites: state.scope === "custom" ? Array.from(state.selectedSites) : null,
      include_nsfw: state.includeNsfw,
      timeout,
      proxy: $("#proxy").value.trim() || null,
      live_manifest: $("#live-manifest").checked,
      find_emails: $("#email-toggle").checked,
    };

    resetForSearch(raw);
    setRunning(true);
    const runPanel = $("#run-panel");
    window.setTimeout(() => runPanel.scrollIntoView({ behavior: "smooth", block: "center" }), 80);

    try {
      const started = await api("/api/search", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.jobId = started.id;
      state.cursor = 0;
      state.job = {
        id: started.id,
        state: started.state,
        usernames: started.usernames,
        total: started.total,
        completed: 0,
        elapsed: 0,
        siteCount: started.sites,
        findEmails: started.findEmails,
        emailCount: 0,
        stats: emptyStats(),
        error: null,
        source: started.source,
      };
      $("#cancel-btn").disabled = false;
      renderJob();
      updateStats();
      schedulePoll(120);
    } catch (error) {
      clearTimeout(state.pollTimer);
      setRunning(false);
      state.job = {
        state: "error",
        usernames: [],
        total: 0,
        completed: 0,
        elapsed: 0,
        siteCount: 0,
        stats: emptyStats(),
        error: error.message,
      };
      const panel = $("#run-panel");
      panel.hidden = false;
      panel.dataset.state = "error";
      $("#run-state").textContent = "Search failed";
      $("#run-title").textContent = "Could not start the search";
      $("#run-progress").textContent = error.message;
      $("#results-loading").hidden = true;
      $("#results").hidden = true;
      $("#how-it-works").hidden = false;
      toast(error.message, "error");
    }
  }

  function jobLabel(usernames) {
    if (!usernames || !usernames.length) return "Search";
    if (usernames.length === 1) return `@${usernames[0]}`;
    if (usernames.length <= 3) return usernames.map((name) => `@${name}`).join("  ");
    return `${usernames.length} usernames`;
  }

  function schedulePoll(delay = 650) {
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(pollJob, delay);
  }

  async function pollJob() {
    if (!state.jobId) return;
    try {
      const snapshot = await api(
        `/api/jobs/${state.jobId}?cursor=${state.cursor}`
      );
      state.pollFailures = 0;
      if (snapshot.cursor < state.cursor) {
        state.results = snapshot.results.slice();
      } else if (snapshot.cursor > state.cursor) {
        state.results.push(...snapshot.results);
      }
      state.cursor = snapshot.cursor;
      state.job = snapshot;
      renderJob();
      updateStats();
      renderResults();
      if (snapshot.state === "queued" || snapshot.state === "running") {
        schedulePoll(650);
      } else {
        let finalSnapshot = snapshot;
        try {
          finalSnapshot = await api(`/api/jobs/${state.jobId}?cursor=0`);
          state.results = finalSnapshot.results;
          state.cursor = finalSnapshot.cursor;
          state.job = finalSnapshot;
          state.renderKey = "";
          renderJob();
          updateStats();
          renderResults();
        } catch (_error) {
          state.job = snapshot;
        }
        finishSearch(finalSnapshot);
      }
    } catch (error) {
      state.pollFailures += 1;
      if (state.pollFailures >= 4) {
        failSearch(error.message);
      } else {
        schedulePoll(1400);
      }
    }
  }

  function finishSearch(snapshot) {
    clearTimeout(state.pollTimer);
    state.cancelling = false;
    setRunning(false);
    renderJob();
    updateStats();
    renderResults();
    $("#results-loading").hidden = true;
    $("#cancel-btn").hidden = true;

    if (snapshot.state === "done") {
      const found = snapshot.stats ? snapshot.stats.claimed : 0;
      toast(
        `Search complete — ${found} profile${found === 1 ? "" : "s"} found.`,
        found ? "success" : "info"
      );
    } else if (snapshot.state === "cancelled") {
      toast("Search cancelled. Partial results are kept.");
    } else if (snapshot.state === "error") {
      toast(snapshot.error || "The search stopped with an error.", "error");
    }
  }

  function failSearch(message) {
    clearTimeout(state.pollTimer);
    setRunning(false);
    const panel = $("#run-panel");
    panel.hidden = false;
    panel.dataset.state = "error";
    $("#run-state").textContent = "Connection lost";
    $("#run-progress").textContent = message;
    $("#results-loading").hidden = true;
    if (state.job) state.job.state = "error";
    renderResults();
    toast(`Lost contact with the server: ${message}`, "error");
  }

  async function cancelSearch() {
    if (!state.jobId || state.cancelling) return;
    state.cancelling = true;
    $("#cancel-btn").disabled = true;
    $("#run-state").textContent = "Cancelling…";
    try {
      await api(`/api/jobs/${state.jobId}/cancel`, { method: "POST" });
    } catch (error) {
      state.cancelling = false;
      $("#cancel-btn").disabled = false;
      toast(error.message, "error");
    }
  }

  /* ------------------------------------------------------------------ */
  /* Job and result rendering                                           */
  /* ------------------------------------------------------------------ */

  function renderJob() {
    const job = state.job;
    if (!job) return;
    const panel = $("#run-panel");
    panel.hidden = false;
    panel.dataset.state = job.state;

    const labels = {
      queued: "Queued",
      running: "Searching",
      done: "Search complete",
      cancelled: "Search cancelled",
      error: "Search failed",
    };
    let kicker = labels[job.state] || job.state;
    if (state.cancelling && (job.state === "running" || job.state === "queued")) {
      kicker = "Cancelling";
    } else if (job.state === "running" && job.current) {
      kicker = `Searching @${job.current}`;
    }
    $("#run-state").textContent = kicker;
    $("#run-title").textContent = jobLabel(job.usernames);
    $("#run-timer").textContent = formatDuration(job.elapsed);

    const percent = job.total ? Math.round((job.completed / job.total) * 100) : 0;
    $("#progress-fill").style.width = `${percent}%`;
    $("#progress").setAttribute("aria-valuenow", String(percent));
    $("#run-progress").textContent = `${job.completed} of ${job.total} checks`;
    $("#run-found").querySelector("b").textContent = job.stats ? job.stats.claimed : 0;

    const active = job.state === "queued" || job.state === "running";
    $("#cancel-btn").hidden = !active;
    $("#cancel-btn").disabled = Boolean(state.cancelling);
    $("#export-btn").disabled = active;
    renderEmailSummary();
  }

  function renderEmailSummary() {
    const summary = (state.job && state.job.emailSummary) || [];
    const key = JSON.stringify(summary);
    if (key === state.emailSummaryKey) return;
    state.emailSummaryKey = key;

    const panel = $("#email-summary");
    const body = $("#email-summary-groups");
    if (!summary.length) {
      panel.hidden = true;
      body.replaceChildren();
      $("#email-summary-count").textContent = "";
      return;
    }

    const addresses = new Set();
    const fragment = document.createDocumentFragment();
    summary.forEach((group) => {
      const groupNode = el("div", "email-summary-group");
      groupNode.append(el("p", "email-summary-user", `@${group.username}`));
      const list = el("ul", "email-summary-list");
      group.emails.forEach((item) => {
        addresses.add(item.email.toLowerCase());
        const row = el("li", "email-summary-item");
        row.append(el("span", "email-summary-address", item.email));
        const sources = el("span", "email-summary-sources");
        item.sources.forEach((source) => {
          const label = source.source || source.site || "Source";
          const sourceItem = el("span", "email-summary-source-item");
          if (source.url) {
            const link = document.createElement("a");
            link.className = "email-summary-link";
            link.href = source.url;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.append(
              document.createTextNode(label),
              svgIcon("i-external", "icon icon-xs")
            );
            sourceItem.append(link);
          } else {
            sourceItem.append(el("span", "email-summary-source", label));
          }
          sourceMeta(source).forEach((part) =>
            sourceItem.append(el("span", "email-summary-meta", part))
          );
          sources.append(sourceItem);
        });
        row.append(sources);
        list.append(row);
      });
      groupNode.append(list);
      fragment.append(groupNode);
    });

    const count = addresses.size;
    $("#email-summary-count").textContent = `${count} unique email${count === 1 ? "" : "s"}`;
    panel.hidden = false;
    body.replaceChildren(fragment);
  }

  function updateStats() {
    const stats = (state.job && state.job.stats) || emptyStats();
    const issues = stats.unknown + stats.illegal + stats.waf;
    $("#stat-found").textContent = stats.claimed;
    $("#stat-checked").textContent = stats.checked;
    $("#stat-available").textContent = stats.available;
    $("#stat-issues").textContent = issues;

    $("#count-all").textContent = stats.checked;
    $("#count-claimed").textContent = stats.claimed;
    $("#count-available").textContent = stats.available;
    $("#count-issues").textContent = issues;

    $("#copy-btn").disabled = stats.claimed === 0;
    const job = state.job;
    if (job) {
      const active = job.state === "queued" || job.state === "running";
      const parts = [
        `${job.completed} of ${job.total} checks`,
        `${stats.claimed} found`,
        formatDuration(job.elapsed),
      ];
      if (job.emailCount) {
        parts.splice(2, 0, `${job.emailCount} public email${job.emailCount === 1 ? "" : "s"}`);
      }
      if (!active && job.siteCount) {
        parts[0] = `${job.siteCount} site${job.siteCount === 1 ? "" : "s"} · ${job.total} checks`;
      }
      $("#results-sub").textContent = parts.join("  ·  ");
    }
  }

  function filteredResults() {
    let rows = state.results;
    if (state.filter === "claimed") {
      rows = rows.filter((row) => row.status === "Claimed");
    } else if (state.filter === "available") {
      rows = rows.filter((row) => row.status === "Available");
    } else if (state.filter === "issues") {
      rows = rows.filter((row) =>
        ["Unknown", "Illegal", "WAF"].includes(row.status)
      );
    }
    const query = state.query.trim().toLowerCase();
    if (query) {
      rows = rows.filter((row) =>
        [
          row.site,
          row.username,
          row.urlUser,
          row.email,
          row.emailSource,
          row.emailSourceUrl,
          row.context,
        ]
          .filter(Boolean)
          .some((value) => String(value).toLowerCase().includes(query))
      );
    }
    const rank = { Claimed: 0, Unknown: 1, WAF: 2, Illegal: 3, Available: 4 };
    return rows.slice().sort((a, b) => {
      const byStatus = (rank[a.status] ?? 9) - (rank[b.status] ?? 9);
      if (byStatus !== 0) return byStatus;
      return a.site.localeCompare(b.site, undefined, { sensitivity: "base" });
    });
  }

  function sourceMeta(source) {
    const parts = [];
    const commitCount = source.commitCount || 0;
    if (commitCount > 0) {
      parts.push(`${commitCount} commit${commitCount === 1 ? "" : "s"}`);
    }
    if (source.repository) parts.push(source.repository);
    if (source.date) {
      const isCommit = String(source.source || "")
        .toLowerCase()
        .includes("commit");
      parts.push(`${isCommit ? "Committed" : "Updated"} ${source.date}`);
    }
    return parts;
  }

  function createResultRow(row) {
    const meta = statusMeta(row.status);
    const claimed = row.status === "Claimed" && Boolean(row.urlUser);
    const node = el("div", `result-row is-${meta.tone}`);
    if (row.context) node.title = row.context;

    const avatar = el("span", "site-avatar");
    applyAvatar(avatar, row.site);

    const main = el("div", "result-main");
    const line = el("div", "result-line");
    line.append(el("span", "site-name", row.site));
    if ((state.job?.usernames?.length || 1) > 1) {
      line.append(el("span", "user-chip", `@${row.username}`));
    }
    let subline = shortUrl(row.urlUser || row.urlMain);
    if (row.status === "Unknown") {
      subline = row.context || "No clear response from this site";
    } else if (row.status === "WAF") {
      subline = "Blocked by bot protection";
    } else if (row.status === "Illegal") {
      subline = "Username format is not allowed here";
    }
    main.append(line, el("span", "site-host", subline));

    const profile = document.createElement(claimed ? "a" : "div");
    profile.className = "result-profile";
    if (claimed) {
      profile.href = row.urlUser;
      profile.target = "_blank";
      profile.rel = "noopener noreferrer";
      profile.setAttribute("aria-label", `Open ${row.site} profile for @${row.username}`);
    }
    profile.append(avatar, main);

    const pill = el("span", `status-pill ${meta.tone}`);
    pill.append(el("span", "pill-dot"), document.createTextNode(meta.label));

    const timing = el(
      "span",
      "row-metric mono",
      row.queryTime !== null && row.queryTime !== undefined
        ? `${Math.round(row.queryTime * 1000)} ms`
        : "—"
    );
    const code = el(
      "span",
      "row-code mono",
      row.httpStatus !== null && row.httpStatus !== undefined && row.httpStatus !== ""
        ? String(row.httpStatus)
        : "—"
    );

    const open = document.createElement(claimed ? "a" : "span");
    open.className = "row-open";
    if (claimed) {
      open.href = row.urlUser;
      open.target = "_blank";
      open.rel = "noopener noreferrer";
      open.tabIndex = -1;
      open.setAttribute("aria-hidden", "true");
      open.append(svgIcon("i-external", "icon icon-sm"));
    }

    node.append(profile, pill, timing, code, open);

    if (row.email) {
      const emailRow = el("div", "result-email");
      emailRow.append(el("span", "site-email", `Public email: ${row.email}`));
      if (row.emailSourceUrl) {
        const source = document.createElement("a");
        source.className = "email-source";
        source.href = row.emailSourceUrl;
        source.target = "_blank";
        source.rel = "noopener noreferrer";
        source.append(
          document.createTextNode(
            row.emailSource ? `Open ${row.emailSource}` : "Open source"
          ),
          svgIcon("i-external", "icon icon-xs")
        );
        emailRow.append(source);
      } else if (row.emailSource) {
        emailRow.append(el("span", "email-source", row.emailSource));
      }
      sourceMeta({
        source: row.emailSource,
        date: row.emailSourceDate,
        repository: row.emailSourceRepository,
        commitCount: row.emailSourceCommitCount,
      }).forEach((part) => emailRow.append(el("span", "email-source-meta", part)));
      node.append(emailRow);
    }

    return node;
  }

  function renderResults() {
    const key = `${state.results.length}|${state.cursor}|${state.filter}|${state.query}|${state.job ? state.job.state : "none"}`;
    if (key === state.renderKey) return;
    state.renderKey = key;

    const rows = filteredResults();
    const fragment = document.createDocumentFragment();
    rows.forEach((row) => fragment.append(createResultRow(row)));
    $("#result-list").replaceChildren(fragment);

    const active =
      state.job && (state.job.state === "queued" || state.job.state === "running");
    const loading = $("#results-loading");
    loading.hidden = !(active && state.results.length === 0);

    const empty = $("#results-empty");
    empty.hidden = rows.length > 0 || loading.hidden === false;
    if (!empty.hidden) {
      empty.querySelector("h3").textContent = state.results.length
        ? "No results in this filter"
        : "No results";
      empty.querySelector("p").textContent = state.results.length
        ? "Try another tab or clear the filter text."
        : "The engine did not return any checks. Try a different username or site scope.";
    }
  }

  /* ------------------------------------------------------------------ */
  /* Export and copy                                                    */
  /* ------------------------------------------------------------------ */

  function closeExportMenu() {
    $("#export-menu").hidden = true;
    $("#export-btn").setAttribute("aria-expanded", "false");
  }

  function toggleExportMenu() {
    const menu = $("#export-menu");
    menu.hidden = !menu.hidden;
    $("#export-btn").setAttribute("aria-expanded", String(!menu.hidden));
  }

  function downloadExport(format) {
    closeExportMenu();
    if (!state.jobId || !state.job) {
      toast("Run a search before exporting.", "error");
      return;
    }
    if (state.job.state === "queued" || state.job.state === "running") {
      toast("Wait for the search to finish before exporting.", "error");
      return;
    }
    const link = document.createElement("a");
    link.href = `/api/jobs/${state.jobId}/export/${format}`;
    link.rel = "noopener";
    document.body.append(link);
    link.click();
    link.remove();
    toast(`Preparing the ${format.toUpperCase()} export.`, "success");
  }

  async function copyLinks() {
    const links = state.results
      .filter((row) => row.status === "Claimed" && row.urlUser)
      .map((row) => row.urlUser);
    if (!links.length) {
      toast("No found profiles to copy yet.", "error");
      return;
    }
    const text = links.join("\n");
    try {
      await navigator.clipboard.writeText(text);
    } catch (_error) {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.append(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
    toast(`Copied ${links.length} profile link${links.length === 1 ? "" : "s"}.`, "success");
  }

  /* ------------------------------------------------------------------ */
  /* Site directory                                                     */
  /* ------------------------------------------------------------------ */

  function renderDirectory() {
    const body = $("#sites-body");
    if (!body) return;
    const query = $("#sites-search").value.trim().toLowerCase();
    const showNsfw = $("#sites-nsfw").checked;

    const rows = state.sites.filter((site) => {
      if (!showNsfw && site.nsfw) return false;
      if (!query) return true;
      return (
        site.name.toLowerCase().includes(query) ||
        site.domain.toLowerCase().includes(query)
      );
    });

    $("#sites-count").textContent = state.sites.length
      ? `${rows.length} of ${state.sites.length} sites`
      : "Loading sites…";
    $("#sites-empty").hidden = rows.length > 0;

    const fragment = document.createDocumentFragment();
    if (!state.sites.length) {
      const row = document.createElement("tr");
      const cell = el("td", "domain-cell", "Loading the site directory…");
      cell.colSpan = 5;
      row.append(cell);
      fragment.append(row);
    }
    rows.forEach((site) => {
      const row = document.createElement("tr");
      row.tabIndex = 0;
      row.dataset.site = site.name;

      const siteCell = document.createElement("td");
      const wrap = el("div", "site-cell");
      const avatar = el("span", "site-avatar");
      applyAvatar(avatar, site.name);
      wrap.append(avatar, el("span", "site-name", site.name));
      siteCell.append(wrap);

      const domainCell = el("td", "domain-cell", site.domain || "—");
      const detectCell = document.createElement("td");
      detectCell.append(el("span", "detect-tag", detectionLabel(site.detection)));

      const typeCell = document.createElement("td");
      typeCell.append(
        el("span", `type-tag${site.nsfw ? " nsfw" : ""}`, site.nsfw ? "NSFW" : "Public")
      );

      const arrowCell = document.createElement("td");
      const arrow = el("span", "row-arrow");
      arrow.append(svgIcon("i-arrow", "icon icon-sm"));
      arrowCell.append(arrow);

      row.append(siteCell, domainCell, detectCell, typeCell, arrowCell);
      fragment.append(row);
    });
    body.replaceChildren(fragment);
  }

  async function openSiteDetail(name) {
    state.detailName = name;
    const summary = state.sites.find((site) => site.name === name);
    $("#site-title").textContent = name;
    $("#site-avatar").textContent = "";
    if (summary) applyAvatar($("#site-avatar"), name);
    $("#site-home").textContent = summary ? summary.domain : "";
    $("#site-home").href = summary ? summary.urlMain : "#";
    $("#site-open").href = summary ? summary.urlMain : "#";
    $("#site-use").dataset.name = name;
    $("#site-details").replaceChildren(el("p", "detail-loading", "Loading site details…"));
    openModal($("#site-modal"), $(".icon-btn[data-close='site']"));

    try {
      let detail = state.detailCache.get(name);
      if (!detail) {
        detail = await api(`/api/site?name=${encodeURIComponent(name)}`);
        state.detailCache.set(name, detail);
      }
      if (state.detailName !== name) return;
      renderSiteDetails(detail);
    } catch (error) {
      if (state.detailName !== name) return;
      $("#site-details").replaceChildren(el("p", "detail-loading", error.message));
      toast(error.message, "error");
    }
  }

  function detailRow(label, buildValue) {
    const row = el("div", "detail-row");
    row.append(el("span", "detail-label", label));
    const value = el("div", "detail-value");
    const content = buildValue();
    if (content === null || content === undefined) {
      value.textContent = "—";
    } else if (content instanceof Node) {
      value.append(content);
    } else {
      value.textContent = String(content);
    }
    row.append(value);
    return row;
  }

  function codeValue(text) {
    const code = document.createElement("code");
    code.textContent = String(text);
    return code;
  }

  function codesValue(values) {
    const wrap = el("div", "detail-values");
    const list = Array.isArray(values) ? values : [values];
    list.filter((item) => item !== null && item !== undefined && item !== "").forEach((item) => {
      wrap.append(codeValue(item));
    });
    if (!wrap.childNodes.length) wrap.textContent = "—";
    return wrap;
  }

  function linkValue(href, text) {
    const link = document.createElement("a");
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = text || href;
    return link;
  }

  function renderSiteDetails(detail) {
    const fragment = document.createDocumentFragment();
    fragment.append(detailRow("Detection", () => detectionLabel(detail.errorType)));
    fragment.append(detailRow("Profile URL", () => codeValue(detail.url || "—")));
    if (detail.urlProbe) {
      fragment.append(detailRow("Probe URL", () => codeValue(detail.urlProbe)));
    }
    fragment.append(
      detailRow("Claimed sample", () => codeValue(detail.usernameClaimed || "—"))
    );
    if (detail.regexCheck) {
      fragment.append(detailRow("Regex check", () => codeValue(detail.regexCheck)));
    }
    if (detail.errorCode !== null && detail.errorCode !== undefined) {
      fragment.append(detailRow("Error codes", () => codesValue(detail.errorCode)));
    }
    if (detail.errorMsg) {
      fragment.append(detailRow("Page markers", () => codesValue(detail.errorMsg)));
    }
    if (detail.requestMethod) {
      fragment.append(
        detailRow("Request", () => {
          const text =
            detail.requestPayload !== null && detail.requestPayload !== undefined
              ? `${detail.requestMethod.toUpperCase()} ${JSON.stringify(detail.requestPayload)}`
              : detail.requestMethod.toUpperCase();
          return codeValue(text);
        })
      );
    }
    fragment.append(detailRow("Custom headers", () => (detail.usesHeaders ? "Yes" : "No")));
    fragment.append(detailRow("Type", () => (detail.isNSFW ? "NSFW" : "Public")));
    fragment.append(
      detailRow("Homepage", () =>
        detail.urlMain ? linkValue(detail.urlMain, detail.urlMain) : "—"
      )
    );
    $("#site-details").replaceChildren(fragment);
  }

  function useDetailSite() {
    const name = $("#site-use").dataset.name;
    if (!name) return;
    const summary = state.sites.find((site) => site.name === name);
    state.scope = "custom";
    state.selectedSites = new Set([name]);
    if (summary && summary.nsfw && !state.includeNsfw) {
      state.includeNsfw = true;
      $("#nsfw-toggle").checked = true;
      syncToggleChip($("#nsfw-chip"), true);
    }
    updateScope();
    closeModal($("#site-modal"));
    if (state.view !== "search") {
      window.location.hash = "#/search";
    } else {
      setView("search");
    }
    $("#usernames").focus();
    toast(`Search scope set to ${name}.`, "success");
  }

  /* ------------------------------------------------------------------ */
  /* Events                                                             */
  /* ------------------------------------------------------------------ */

  function bindEvents() {
    window.addEventListener("hashchange", route);

    $("#search-form").addEventListener("submit", startSearch);
    $("#usernames").addEventListener("input", (event) => {
      $("#clear-input").hidden = !event.target.value;
      $("#input-shell").classList.remove("is-invalid");
    });
    $("#clear-input").addEventListener("click", () => {
      const input = $("#usernames");
      input.value = "";
      $("#clear-input").hidden = true;
      input.focus();
    });

    $("#scope-btn").addEventListener("click", openPicker);
    $("#advanced-btn").addEventListener("click", (event) => {
      const panel = $("#advanced-panel");
      panel.hidden = !panel.hidden;
      event.currentTarget.setAttribute("aria-expanded", String(!panel.hidden));
    });
    $("#nsfw-toggle").addEventListener("change", (event) => {
      state.includeNsfw = event.target.checked;
      syncToggleChip($("#nsfw-chip"), state.includeNsfw);
      updateScope();
    });

    $("#cancel-btn").addEventListener("click", cancelSearch);

    $$(".tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        state.filter = tab.dataset.filter;
        $$(".tab").forEach((item) => {
          const active = item === tab;
          item.classList.toggle("is-active", active);
          item.setAttribute("aria-selected", String(active));
        });
        renderResults();
      });
    });

    $("#result-filter").addEventListener("input", (event) => {
      state.query = event.target.value;
      renderResults();
    });

    $("#copy-btn").addEventListener("click", copyLinks);
    $("#export-btn").addEventListener("click", (event) => {
      event.stopPropagation();
      toggleExportMenu();
    });
    $("#export-menu").addEventListener("click", (event) => {
      const item = event.target.closest("[data-format]");
      if (item) downloadExport(item.dataset.format);
    });

    $("#sites-search").addEventListener("input", renderDirectory);
    $("#sites-nsfw").addEventListener("change", (event) => {
      syncToggleChip($("#sites-nsfw-chip"), event.target.checked);
      renderDirectory();
    });
    $("#sites-body").addEventListener("click", (event) => {
      const row = event.target.closest("tr[data-site]");
      if (row) openSiteDetail(row.dataset.site);
    });
    $("#sites-body").addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      const row = event.target.closest("tr[data-site]");
      if (row) {
        event.preventDefault();
        openSiteDetail(row.dataset.site);
      }
    });

    $("#picker-search").addEventListener("input", renderPicker);
    $("#picker-nsfw").addEventListener("change", (event) => {
      state.pickerShowNsfw = event.target.checked;
      syncToggleChip(event.target.closest(".toggle-label"), state.pickerShowNsfw);
      renderPicker();
    });
    $("#picker-list").addEventListener("change", (event) => {
      const input = event.target.closest("input[data-picker]");
      if (!input) return;
      if (input.checked) state.pickerSelection.add(input.dataset.picker);
      else state.pickerSelection.delete(input.dataset.picker);
      updatePickerCount();
    });
    $("#picker-all").addEventListener("click", () => {
      pickerFilteredSites().forEach((site) => state.pickerSelection.add(site.name));
      renderPicker();
    });
    $("#picker-clear").addEventListener("click", () => {
      state.pickerSelection.clear();
      renderPicker();
    });
    $("#picker-apply").addEventListener("click", applyPicker);

    $("#site-use").addEventListener("click", useDetailSite);

    document.addEventListener("click", (event) => {
      const closer = event.target.closest("[data-close]");
      if (closer) {
        closeModal(closer.dataset.close === "picker" ? $("#picker-modal") : $("#site-modal"));
      }
      if (!event.target.closest(".menu-wrap")) closeExportMenu();
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeModal($("#picker-modal"));
        closeModal($("#site-modal"));
        closeExportMenu();
        return;
      }
      if (event.key === "/" && !isTypingTarget(event.target)) {
        const modalOpen = !$("#picker-modal").hidden || !$("#site-modal").hidden;
        if (!modalOpen) {
          event.preventDefault();
          $("#usernames").focus();
        }
      }
    });
  }

  /* ------------------------------------------------------------------ */
  /* Boot                                                               */
  /* ------------------------------------------------------------------ */

  async function loadMeta() {
    try {
      const meta = await api("/api/meta");
      state.meta = meta;
      $("#version").textContent = `v${meta.version}`;
      $("#footer-version").textContent = meta.version;
      $("#hero-sites").textContent = meta.sites;
      $("#trust-sites").textContent = meta.sites;
      $("#directory-total").textContent = meta.sites;
      $("#nsfw-count").textContent = meta.nsfw;
      document.title = `Sherlock — ${meta.sites} sites, one username`;
      const features = meta.features || {};
      if (features.proxy === false) $("#proxy-field").hidden = true;
      if (features.liveManifest === false) $("#live-field").hidden = true;
      if (features.publicEmails === false) $("#email-chip").hidden = true;
      if (meta.maxTimeout) {
        const timeout = $("#timeout");
        timeout.max = meta.maxTimeout;
        if (Number(timeout.value) > meta.maxTimeout) timeout.value = meta.maxTimeout;
      }
      updateScope();
    } catch (error) {
      toast(`Could not load app details: ${error.message}`, "error");
    }
  }

  async function loadSites() {
    try {
      const data = await api("/api/sites");
      state.sites = data.sites;
      $("#nsfw-count").textContent = data.nsfw;
      updateScope();
      if (state.view === "sites") renderDirectory();
    } catch (error) {
      toast(`Could not load the site list: ${error.message}`, "error");
      if (state.view === "sites") renderDirectory();
    }
  }

  function init() {
    bindEvents();
    route();
    loadMeta();
    loadSites();
  }

  init();
})();
