/* TaskFlow Main Frontend Application */

(function () {
  const cfg = window.TASKFLOW_CONFIG || {};
  const PREFS_KEY = "taskflow_reminder_prefs";

  let currentUser = null;
  let tasksCache = [];
  let currentFilter = "all";
  let pendingRoute = parseRouteParams();
  let activeResponseContext = null;
  let deferredInstallPrompt = null;
  let notificationManager = null;

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  function showToast(message, type = "info") {
    const container = $("toast-container");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 4000);
  }

  function parseRouteParams() {
    const params = new URLSearchParams(window.location.search);
    const view = params.get("view");
    const taskId = params.get("taskId");
    const reminderId = params.get("reminderId");
    const action = params.get("action") || "open";
    if (view === "respond" && taskId && reminderId) {
      return { view, taskId, reminderId, action };
    }
    return null;
  }

  function clearRouteParams() {
    if (window.location.search) {
      window.history.replaceState({}, "", "/");
    }
    pendingRoute = null;
  }

  function formatIstDateTime(isoStr) {
    if (!isoStr) return "—";
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return isoStr;
    return dt.toLocaleString("en-IN", {
      timeZone: "Asia/Kolkata",
      dateStyle: "medium",
      timeStyle: "short"
    }) + " IST";
  }

  function toIstDateTimeLocalValue(dateObj) {
    // Format Date as YYYY-MM-DDTHH:mm in Asia/Kolkata for <input type="datetime-local">
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Kolkata",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false
    }).formatToParts(dateObj);
    const map = {};
    for (const p of parts) map[p.type] = p.value;
    const hour = map.hour === "24" ? "00" : map.hour;
    return `${map.year}-${map.month}-${map.day}T${hour}:${map.minute}`;
  }

  function getSavedPrefs() {
    try {
      return JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") || {};
    } catch (_e) {
      return {};
    }
  }

  function savePrefs(prefs) {
    localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
  }

  function initFirebaseApp() {
    const fb = cfg.FIREBASE_CONFIG || {};
    if (!fb.apiKey || fb.apiKey === "YOUR_FIREBASE_API_KEY") {
      showToast("Configure frontend/js/config.js with your Firebase project keys.", "error");
      return false;
    }
    if (!firebase.apps.length) {
      firebase.initializeApp(fb);
    }
    return true;
  }

  async function apiRequest(path, options = {}) {
    if (!currentUser) {
      throw new Error("Please sign in to continue.");
    }
    const token = await currentUser.getIdToken();
    const headers = {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
      ...(options.headers || {})
    };
    const baseUrl = (cfg.API_BASE_URL || "").replace(/\/+$/, "");
    let res;
    try {
      res = await fetch(`${baseUrl}${path}`, { ...options, headers });
    } catch (_networkErr) {
      throw new Error("Unable to reach TaskFlow backend. Check your internet connection.");
    }

    let payload = {};
    try {
      payload = await res.json();
    } catch (_e) {
      payload = {};
    }

    if (!res.ok) {
      throw new Error(payload.detail || payload.message || `Request failed (${res.status})`);
    }
    return payload;
  }

  // Tab & View Switching
  function showTab(tabName) {
    $("response-view").classList.add("hidden");
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    $("tab-dashboard").classList.toggle("hidden", tabName !== "dashboard");
    $("tab-notifications").classList.toggle("hidden", tabName !== "notifications");
    $("tab-history").classList.toggle("hidden", tabName !== "history");

    if (tabName === "history") {
      loadHistory();
    } else if (tabName === "notifications") {
      if (notificationManager) notificationManager.refreshStatus();
      loadAgentSettings();
    }
  }

  async function loadAgentSettings() {
    try {
      const s = await apiRequest("/api/agent/settings", { method: "GET" });
      $("agent-ai-scheduling").checked = Boolean(s.aiSchedulingEnabled);
      $("agent-ai-rescheduling").checked = Boolean(s.aiReschedulingEnabled);
      $("agent-work-start").value = String(s.workStartHour ?? 9);
      $("agent-work-end").value = String(s.workEndHour ?? 21);
      $("agent-quiet-start").value = String(s.quietStartHour ?? 22);
      $("agent-quiet-end").value = String(s.quietEndHour ?? 7);
      $("agent-max-postponements").value = String(s.maxPostponements ?? 3);
      $("agent-timezone").value = s.timezone || "Asia/Kolkata";
    } catch (_err) {
      // Ignore transient load error
    }
  }

  function renderNotificationStatus(state) {
    const permBadge = $("notif-permission-badge");
    const devBadge = $("notif-device-badge");
    if (state.permissionText) {
      permBadge.textContent = state.permissionText;
      permBadge.className = "badge " + (
        state.permissionText === "Notifications enabled"
          ? "badge-success"
          : state.permissionText === "Permission denied"
            ? "badge-danger"
            : state.permissionText === "Permission requested"
              ? "badge-warning"
              : "badge-neutral"
      );
    }
    if (state.deviceText) {
      devBadge.textContent = state.deviceText;
      devBadge.className = "badge " + (
        state.deviceText === "Device registered"
          ? "badge-success"
          : state.deviceText === "Registration failed"
            ? "badge-danger"
            : "badge-neutral"
      );
    }
    if (typeof state.activeDeviceCount === "number") {
      $("notif-device-count").textContent = String(state.activeDeviceCount);
    }
    if ("lastSuccessfulTestAt" in state) {
      $("notif-last-test").textContent = state.lastSuccessfulTestAt
        ? formatIstDateTime(state.lastSuccessfulTestAt)
        : "Never";
    }
    const feedbackEl = $("notif-feedback");
    if (state.feedback) {
      feedbackEl.textContent = state.feedback;
      feedbackEl.className = `alert alert-${state.feedbackType || "info"}`;
      feedbackEl.classList.remove("hidden");
    }
  }

  // Dashboard Data
  async function loadTasksAndStats() {
    try {
      const [tasksRes, statsRes] = await Promise.all([
        apiRequest("/api/tasks", { method: "GET" }),
        apiRequest("/api/tasks/stats", { method: "GET" })
      ]);
      tasksCache = tasksRes.items || [];
      $("stat-total").textContent = String(statsRes.total || 0);
      $("stat-pending").textContent = String(statsRes.pending || 0);
      $("stat-completed").textContent = String(statsRes.completed || 0);
      $("stat-reminders").textContent = String(statsRes.activeReminders || 0);
      renderTaskList();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  const DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

  function getIstWeekday() {
    const dayStr = new Intl.DateTimeFormat("en-US", {
      timeZone: "Asia/Kolkata",
      weekday: "short"
    }).format(new Date());
    const idx = DAY_NAMES.indexOf(dayStr);
    return idx >= 0 ? idx : 0;
  }

  function setRecurrenceType(type) {
    $("task-recurrence-type").value = type;
    document.querySelectorAll(".sched-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.recurrence === type);
    });
    $("daily-schedule-info").classList.toggle("hidden", type !== "daily");
    $("weekly-schedule-fields").classList.toggle("hidden", type !== "weekly");
    $("custom-schedule-fields").classList.toggle("hidden", type !== "none");
  }

  function getSelectedWeekdays() {
    const days = [];
    document.querySelectorAll(".day-chip.active").forEach((btn) => {
      days.push(Number(btn.dataset.day));
    });
    return days;
  }

  function setSelectedWeekdays(days) {
    const set = new Set((days || []).map(Number));
    document.querySelectorAll(".day-chip").forEach((btn) => {
      btn.classList.toggle("active", set.has(Number(btn.dataset.day)));
    });
  }

  function formatScheduleLabel(task) {
    const type = task.recurrenceType || "none";
    if (type === "daily") {
      return "Daily • 11 AM, 4 PM, 7 PM, 10 PM";
    }
    if (type === "weekly") {
      const days = (task.recurrenceDays || []).map((d) => DAY_NAMES[d] || "").filter(Boolean);
      const dayStr = days.length ? days.join(", ") : "Weekly";
      return `Weekly (${dayStr}) • 11 AM`;
    }
    return "Custom";
  }

  function renderTaskList() {
    const listEl = $("task-list");
    const filtered = tasksCache.filter((t) => {
      if (currentFilter === "daily") return t.recurrenceType === "daily";
      if (currentFilter === "weekly") return t.recurrenceType === "weekly";
      if (currentFilter === "pending") return t.status !== "completed";
      if (currentFilter === "completed") return t.status === "completed";
      return true;
    });

    if (!filtered.length) {
      listEl.innerHTML = `<p class="muted">No ${currentFilter === "all" ? "" : currentFilter + " "}tasks yet.</p>`;
      return;
    }

    listEl.innerHTML = "";
    for (const task of filtered) {
      const isDone = task.status === "completed";
      const item = document.createElement("div");
      item.className = `task-item ${isDone ? "completed" : ""}`;

      const reminderMeta = task.reminderEnabled && task.reminderAt
        ? `Next: ${formatIstDateTime(task.reminderAt)}`
        : "No reminder";
      const schedLabel = formatScheduleLabel(task);
      const streakPart = task.streakCount ? ` • Streak: ${task.streakCount}` : "";
      const postponePart = task.postponementCount ? ` • Postponed: ${task.postponementCount}x` : "";
      const aiBadge = task.scheduledByAI
        ? `<span class="badge badge-warning">Scheduled by AI</span>`
        : "";

      item.innerHTML = `
        <div class="task-item-top">
          <h3 class="task-title"></h3>
          <div class="task-badges">
            ${aiBadge}
            <span class="badge badge-info">${escapeHtml(schedLabel)}</span>
            <span class="badge ${isDone ? "badge-success" : "badge-neutral"}">${escapeHtml(task.priority || "medium")}</span>
          </div>
        </div>
        <p class="task-meta"></p>
        ${task.aiReason ? `<p class="meta-line ai-reason-line"></p>` : ""}
        <div class="task-actions"></div>
      `;
      item.querySelector(".task-title").textContent = task.title;
      item.querySelector(".task-meta").textContent = `${reminderMeta}${streakPart}${postponePart} • Follow-ups: ${task.followUpCount || 0} • Snoozes: ${task.snoozeCount || 0}`;
      if (task.aiReason) {
        item.querySelector(".ai-reason-line").textContent = `AI: ${task.aiReason}`;
      }

      const actionsEl = item.querySelector(".task-actions");
      if (!isDone) {
        const doneBtn = document.createElement("button");
        doneBtn.type = "button";
        doneBtn.className = "btn btn-success btn-sm";
        doneBtn.textContent = "Done";
        doneBtn.addEventListener("click", () => quickCompleteTask(task.taskId));
        actionsEl.appendChild(doneBtn);

        if (task.activeReminderId) {
          const respondBtn = document.createElement("button");
          respondBtn.type = "button";
          respondBtn.className = "btn btn-secondary btn-sm";
          respondBtn.textContent = "Respond";
          respondBtn.addEventListener("click", () =>
            openResponseScreen({ taskId: task.taskId, reminderId: task.activeReminderId, action: "open" })
          );
          actionsEl.appendChild(respondBtn);
        }
      }

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn btn-outline btn-sm";
      editBtn.textContent = "Edit";
      editBtn.addEventListener("click", () => populateTaskForm(task));
      actionsEl.appendChild(editBtn);

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-ghost btn-sm";
      delBtn.textContent = "Delete";
      delBtn.addEventListener("click", () => deleteTask(task.taskId));
      actionsEl.appendChild(delBtn);

      listEl.appendChild(item);
    }
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function populateTaskForm(task) {
    $("task-edit-id").value = task.taskId;
    $("task-form-title").textContent = "Edit Task";
    $("reset-task-form-btn").classList.remove("hidden");
    $("task-title").value = task.title || "";
    $("task-description").value = task.description || "";
    $("task-priority").value = task.priority || "medium";
    setRecurrenceType(task.recurrenceType || "none");
    setSelectedWeekdays(task.recurrenceDays && task.recurrenceDays.length ? task.recurrenceDays : [getIstWeekday()]);
    $("task-duration-mins").value = String(task.estimatedDurationMinutes || 30);
    $("task-deadline-at").value = task.deadlineAt ? toIstDateTimeLocalValue(new Date(task.deadlineAt)) : "";
    $("task-ai-schedule").checked = Boolean(task.scheduledByAI);
    $("task-reminder-enabled").checked = Boolean(task.reminderEnabled);
    $("task-reminder-fields").classList.toggle("hidden", $("task-ai-schedule").checked || !task.reminderEnabled);
    $("task-reminder-at").value = task.reminderAt ? toIstDateTimeLocalValue(new Date(task.reminderAt)) : "";
    $("task-max-reminders").value = String(task.maxReminders || 5);
    $("task-followup-interval").value = String(task.followUpInterval || 15);
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function resetTaskForm() {
    const prefs = getSavedPrefs();
    $("task-edit-id").value = "";
    $("task-form-title").textContent = "New Task";
    $("reset-task-form-btn").classList.add("hidden");
    $("task-form").reset();
    setRecurrenceType("daily");
    setSelectedWeekdays([getIstWeekday()]);
    $("task-duration-mins").value = "30";
    $("task-ai-schedule").checked = true;
    $("task-reminder-enabled").checked = true;
    $("task-reminder-fields").classList.add("hidden");
    $("task-max-reminders").value = String(prefs.maxReminders || 5);
    $("task-followup-interval").value = String(prefs.followUpInterval || 15);
  }

  async function quickCompleteTask(taskId) {
    try {
      await apiRequest(`/api/tasks/${encodeURIComponent(taskId)}`, {
        method: "PUT",
        body: JSON.stringify({ status: "completed" })
      });
      showToast("Task marked as completed!", "success");
      await loadTasksAndStats();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function deleteTask(taskId) {
    try {
      await apiRequest(`/api/tasks/${encodeURIComponent(taskId)}`, { method: "DELETE" });
      showToast("Task deleted.", "info");
      await loadTasksAndStats();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // Reminder History
  async function loadHistory() {
    const listEl = $("history-list");
    listEl.innerHTML = `<p class="muted">Loading reminder history...</p>`;
    try {
      const res = await apiRequest("/api/reminders/history", { method: "GET" });
      const items = res.items || [];
      if (!items.length) {
        listEl.innerHTML = `<p class="muted">No reminder history yet.</p>`;
        return;
      }
      listEl.innerHTML = "";
      for (const h of items) {
        const card = document.createElement("div");
        card.className = "task-item";
        card.innerHTML = `
          <div class="task-item-top">
            <strong class="task-title"></strong>
            <span class="badge badge-neutral">${escapeHtml(h.response || h.reminderType || "event")}</span>
          </div>
          <p class="task-meta"></p>
        `;
        card.querySelector(".task-title").textContent = h.taskTitle || h.taskId;
        const when = formatIstDateTime(h.responseAt || h.reminderSentAt || h.createdAt);
        const nextStr = h.nextReminderAt ? ` • Next: ${formatIstDateTime(h.nextReminderAt)}` : "";
        card.querySelector(".task-meta").textContent = `${when}${nextStr}`;
        listEl.appendChild(card);
      }
    } catch (err) {
      listEl.innerHTML = `<p class="error-text">${escapeHtml(err.message)}</p>`;
    }
  }

  // Task Response Screen (Accountability Check)
  async function openResponseScreen({ taskId, reminderId, action }) {
    $("tab-dashboard").classList.add("hidden");
    $("tab-notifications").classList.add("hidden");
    $("tab-history").classList.add("hidden");
    $("response-view").classList.remove("hidden");

    $("response-loading").classList.remove("hidden");
    $("response-unavailable").classList.add("hidden");
    $("response-content").classList.add("hidden");
    $("resp-not-done-panel").classList.add("hidden");
    $("resp-snooze-panel").classList.add("hidden");
    $("response-primary-actions").classList.remove("hidden");

    activeResponseContext = { taskId, reminderId, action };

    try {
      const detail = await apiRequest(`/api/reminders/${encodeURIComponent(reminderId)}`, {
        method: "GET"
      });
      $("response-loading").classList.add("hidden");

      if (detail.taskDeleted || !detail.task) {
        $("response-unavailable-title").textContent = "Task Deleted";
        $("response-unavailable-msg").textContent = "This task has been deleted and no longer requires action.";
        $("response-unavailable").classList.remove("hidden");
        clearRouteParams();
        return;
      }

      const task = detail.task;
      if (task.status === "completed") {
        $("response-unavailable-title").textContent = "Task Already Completed";
        $("response-unavailable-msg").textContent = `"${task.title}" was already completed. No further reminders will be sent.`;
        $("response-unavailable").classList.remove("hidden");
        clearRouteParams();
        return;
      }

      $("response-task-title").textContent = task.title;
      $("response-task-desc").textContent = task.description || "No additional notes.";
      $("response-task-meta").textContent = task.reminderAt
        ? `Scheduled: ${formatIstDateTime(task.reminderAt)}`
        : "";
      $("response-content").classList.remove("hidden");

      if (action === "done") {
        await handleResponseComplete();
      } else if (action === "not_done") {
        showNotDonePanel();
      } else if (action === "snooze") {
        showSnoozePanel();
      }
    } catch (err) {
      $("response-loading").classList.add("hidden");
      $("response-unavailable-title").textContent = "Reminder Unavailable";
      $("response-unavailable-msg").textContent = err.message || "Could not load this reminder.";
      $("response-unavailable").classList.remove("hidden");
    }
  }

  async function handleResponseComplete() {
    if (!activeResponseContext) return;
    try {
      const res = await apiRequest(
        `/api/reminders/${encodeURIComponent(activeResponseContext.reminderId)}/complete`,
        {
          method: "POST",
          body: JSON.stringify({
            deviceId: window.TaskFlowNotifications.getDeviceId()
          })
        }
      );
      clearRouteParams();
      showToast(res.message || "Task completed! Future reminders stopped.", "success");
      showTab("dashboard");
      await loadTasksAndStats();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function showNotDonePanel() {
    $("response-primary-actions").classList.add("hidden");
    $("resp-snooze-panel").classList.add("hidden");
    $("resp-not-done-panel").classList.remove("hidden");
  }

  function showSnoozePanel() {
    $("response-primary-actions").classList.add("hidden");
    $("resp-not-done-panel").classList.add("hidden");
    $("resp-snooze-panel").classList.remove("hidden");
  }

  async function handleReschedule(option, customReminderAt = null, reason = null) {
    if (!activeResponseContext) return;
    try {
      const res = await apiRequest(
        `/api/reminders/${encodeURIComponent(activeResponseContext.reminderId)}/reschedule`,
        {
          method: "POST",
          body: JSON.stringify({
            option,
            customReminderAt,
            reason,
            deviceId: window.TaskFlowNotifications.getDeviceId()
          })
        }
      );
      if (res.status === "needs_user_input") {
        showToast(res.aiExplanation || "Please select a custom time.", "error");
        return;
      }
      clearRouteParams();
      showToast(
        res.aiExplanation || `Next reminder scheduled for ${formatIstDateTime(res.nextReminderAt)}`,
        "success"
      );
      showTab("dashboard");
      await loadTasksAndStats();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function handleSnooze(option) {
    if (!activeResponseContext) return;
    try {
      const res = await apiRequest(
        `/api/reminders/${encodeURIComponent(activeResponseContext.reminderId)}/snooze`,
        {
          method: "POST",
          body: JSON.stringify({
            option,
            deviceId: window.TaskFlowNotifications.getDeviceId()
          })
        }
      );
      clearRouteParams();
      showToast(`Snoozed! Next reminder at ${formatIstDateTime(res.nextReminderAt)}`, "success");
      showTab("dashboard");
      await loadTasksAndStats();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // Event Bindings
  function bindEvents() {
    // Offline/Online listeners
    const updateOnline = () => $("offline-banner").classList.toggle("hidden", navigator.onLine);
    window.addEventListener("online", updateOnline);
    window.addEventListener("offline", updateOnline);
    updateOnline();

    // PWA Install Prompt
    window.addEventListener("beforeinstallprompt", (e) => {
      e.preventDefault();
      deferredInstallPrompt = e;
      $("install-pwa-btn").classList.remove("hidden");
    });

    $("install-pwa-btn").addEventListener("click", async () => {
      if (!deferredInstallPrompt) return;
      deferredInstallPrompt.prompt();
      await deferredInstallPrompt.userChoice;
      deferredInstallPrompt = null;
      $("install-pwa-btn").classList.add("hidden");
    });

    // Auth
    $("auth-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("auth-error").classList.add("hidden");
      try {
        await firebase.auth().signInWithEmailAndPassword(
          $("auth-email").value.trim(),
          $("auth-password").value
        );
      } catch (err) {
        $("auth-error").textContent = err.message;
        $("auth-error").classList.remove("hidden");
      }
    });

    $("signup-btn").addEventListener("click", async () => {
      $("auth-error").classList.add("hidden");
      try {
        await firebase.auth().createUserWithEmailAndPassword(
          $("auth-email").value.trim(),
          $("auth-password").value
        );
      } catch (err) {
        $("auth-error").textContent = err.message;
        $("auth-error").classList.remove("hidden");
      }
    });

    $("google-signin-btn").addEventListener("click", async () => {
      $("auth-error").classList.add("hidden");
      try {
        const provider = new firebase.auth.GoogleAuthProvider();
        await firebase.auth().signInWithPopup(provider);
      } catch (err) {
        $("auth-error").textContent = err.message;
        $("auth-error").classList.remove("hidden");
      }
    });

    $("logout-btn").addEventListener("click", async () => {
      await firebase.auth().signOut();
    });

    // Tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => showTab(btn.dataset.tab));
    });

    // Filter pills
    document.querySelectorAll(".pill-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        currentFilter = btn.dataset.filter;
        document.querySelectorAll(".pill-btn").forEach((b) => b.classList.toggle("active", b === btn));
        renderTaskList();
      });
    });

    // Schedule type pills (Daily / Weekly / Custom)
    document.querySelectorAll(".sched-btn").forEach((btn) => {
      btn.addEventListener("click", () => setRecurrenceType(btn.dataset.recurrence));
    });

    // Weekly day toggles
    document.querySelectorAll(".day-chip").forEach((btn) => {
      btn.addEventListener("click", () => btn.classList.toggle("active"));
    });

    // Custom task AI schedule & manual reminder toggles
    const syncCustomReminderFields = () => {
      const aiOn = $("task-ai-schedule").checked;
      const remOn = $("task-reminder-enabled").checked;
      $("task-reminder-fields").classList.toggle("hidden", aiOn || !remOn);
    };
    $("task-ai-schedule").addEventListener("change", syncCustomReminderFields);
    $("task-reminder-enabled").addEventListener("change", syncCustomReminderFields);

    document.querySelectorAll(".chip-btn[data-quick-mins]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mins = Number(btn.dataset.quickMins || 15);
        const target = new Date(Date.now() + mins * 60 * 1000);
        $("task-ai-schedule").checked = false;
        $("task-reminder-enabled").checked = true;
        $("task-reminder-fields").classList.remove("hidden");
        $("task-reminder-at").value = toIstDateTimeLocalValue(target);
      });
    });

    $("reset-task-form-btn").addEventListener("click", resetTaskForm);

    $("task-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const editId = $("task-edit-id").value;
      const recurrenceType = $("task-recurrence-type").value || "daily";
      const isRecurring = recurrenceType === "daily" || recurrenceType === "weekly";
      const aiSchedule = !isRecurring && $("task-ai-schedule").checked;
      const reminderEnabled = isRecurring ? true : $("task-reminder-enabled").checked;
      const recurrenceDays =
        recurrenceType === "weekly"
          ? (getSelectedWeekdays().length ? getSelectedWeekdays() : [getIstWeekday()])
          : [];
      const reminderVal = $("task-reminder-at").value;
      const deadlineVal = $("task-deadline-at").value;

      if (!isRecurring && !aiSchedule && reminderEnabled && !reminderVal) {
        showToast("Please select a custom reminder date & time or enable AI auto-schedule.", "error");
        return;
      }

      const payload = {
        title: $("task-title").value.trim(),
        description: $("task-description").value.trim(),
        priority: $("task-priority").value,
        reminderEnabled,
        recurrenceType,
        recurrenceTime: recurrenceType === "weekly" ? "11:00" : null,
        recurrenceDays,
        estimatedDurationMinutes: Number($("task-duration-mins").value || 30),
        deadlineAt: !isRecurring && deadlineVal ? deadlineVal : null,
        aiSchedule,
        reminderAt: !isRecurring && !aiSchedule && reminderEnabled ? reminderVal : null,
        maxReminders: Number($("task-max-reminders").value || 5),
        followUpInterval: Number($("task-followup-interval").value || 15)
      };

      try {
        if (editId) {
          await apiRequest(`/api/tasks/${encodeURIComponent(editId)}`, {
            method: "PUT",
            body: JSON.stringify(payload)
          });
          showToast("Task updated!", "success");
        } else {
          const created = await apiRequest("/api/tasks", {
            method: "POST",
            body: JSON.stringify(payload)
          });
          if (created.agentResult && created.agentResult.reason) {
            showToast(created.agentResult.reason, created.agentResult.status === "needs_user_input" ? "error" : "success");
          } else {
            showToast("Task created!", "success");
          }
        }
        resetTaskForm();
        await loadTasksAndStats();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Notification buttons
    $("enable-notif-btn").addEventListener("click", () => notificationManager.enableNotifications());
    $("disable-notif-btn").addEventListener("click", () => notificationManager.disableNotifications());
    $("test-notif-btn").addEventListener("click", () => notificationManager.sendTestNotification());

    $("save-prefs-btn").addEventListener("click", () => {
      const prefs = {
        maxReminders: Number($("pref-max-reminders").value || 5),
        followUpInterval: Number($("pref-followup-interval").value || 15)
      };
      savePrefs(prefs);
      $("task-max-reminders").value = String(prefs.maxReminders);
      $("task-followup-interval").value = String(prefs.followUpInterval);
      showToast("Reminder preferences saved.", "success");
    });

    $("save-agent-settings-btn").addEventListener("click", async () => {
      try {
        await apiRequest("/api/agent/settings", {
          method: "PUT",
          body: JSON.stringify({
            aiSchedulingEnabled: $("agent-ai-scheduling").checked,
            aiReschedulingEnabled: $("agent-ai-rescheduling").checked,
            workStartHour: Number($("agent-work-start").value || 9),
            workEndHour: Number($("agent-work-end").value || 21),
            quietStartHour: Number($("agent-quiet-start").value || 22),
            quietEndHour: Number($("agent-quiet-end").value || 7),
            maxPostponements: Number($("agent-max-postponements").value || 3),
            timezone: $("agent-timezone").value.trim() || "Asia/Kolkata"
          })
        });
        showToast("AI Agent settings saved.", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("refresh-history-btn").addEventListener("click", loadHistory);

    // Response screen buttons
    $("back-to-dashboard-btn").addEventListener("click", () => {
      clearRouteParams();
      showTab("dashboard");
    });
    $("unavailable-back-btn").addEventListener("click", () => {
      clearRouteParams();
      showTab("dashboard");
    });
    $("resp-done-btn").addEventListener("click", handleResponseComplete);
    $("resp-not-done-btn").addEventListener("click", showNotDonePanel);
    $("resp-snooze-btn").addEventListener("click", showSnoozePanel);
    $("resp-cancel-not-done").addEventListener("click", () => {
      $("resp-not-done-panel").classList.add("hidden");
      $("response-primary-actions").classList.remove("hidden");
    });
    $("resp-cancel-snooze").addEventListener("click", () => {
      $("resp-snooze-panel").classList.add("hidden");
      $("response-primary-actions").classList.remove("hidden");
    });

    $("resp-ai-reschedule-btn").addEventListener("click", () => {
      const reason = $("resp-not-done-reason").value.trim() || null;
      handleReschedule("auto", null, reason);
    });

    document.querySelectorAll(".reschedule-opt").forEach((btn) => {
      btn.addEventListener("click", () => handleReschedule(btn.dataset.option));
    });
    $("resp-custom-submit-btn").addEventListener("click", () => {
      const val = $("resp-custom-dt").value;
      if (!val) {
        showToast("Please pick a custom date and time.", "error");
        return;
      }
      handleReschedule("custom", val);
    });
    document.querySelectorAll(".snooze-opt").forEach((btn) => {
      btn.addEventListener("click", () => handleSnooze(btn.dataset.option));
    });

    // Listen to Service Worker click messages when app is already open
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.addEventListener("message", (event) => {
        const msg = event.data || {};
        if (msg.type === "TASKFLOW_NOTIFICATION_CLICK" && msg.taskId && msg.reminderId) {
          if (currentUser) {
            openResponseScreen({
              taskId: msg.taskId,
              reminderId: msg.reminderId,
              action: msg.action || "open"
            });
          } else {
            pendingRoute = {
              view: "respond",
              taskId: msg.taskId,
              reminderId: msg.reminderId,
              action: msg.action || "open"
            };
          }
        }
      });
    }
  }

  function bootstrap() {
    bindEvents();

    const prefs = getSavedPrefs();
    $("pref-max-reminders").value = String(prefs.maxReminders || 5);
    $("pref-followup-interval").value = String(prefs.followUpInterval || 15);
    resetTaskForm();

    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/firebase-messaging-sw.js", { scope: "/" }).catch(() => {});
    }

    if (!initFirebaseApp()) {
      return;
    }

    notificationManager = new window.TaskFlowNotifications.NotificationManager({
      apiRequest,
      onStatusChange: renderNotificationStatus,
      onForegroundReminder: (_payload, data) => {
        if (data.notificationType === "test") {
          showToast("Test notification received!", "success");
          return;
        }
        if (data.taskId && data.scheduledReminderId) {
          showToast(`Reminder: ${data.taskTitle || "Task due"}`, "info");
          openResponseScreen({
            taskId: data.taskId,
            reminderId: data.scheduledReminderId,
            action: "open"
          });
        }
      }
    });

    firebase.auth().onAuthStateChanged(async (user) => {
      currentUser = user;
      if (!user) {
        $("auth-view").classList.remove("hidden");
        $("main-view").classList.add("hidden");
        $("header-actions").classList.add("hidden");
        $("auth-redirect-notice").classList.toggle("hidden", !pendingRoute);
        return;
      }

      $("auth-view").classList.add("hidden");
      $("main-view").classList.remove("hidden");
      $("header-actions").classList.remove("hidden");
      $("auth-redirect-notice").classList.add("hidden");

      notificationManager.initMessagingIfReady();
      await Promise.all([
        loadTasksAndStats(),
        notificationManager.refreshStatus()
      ]);

      if (pendingRoute) {
        const route = pendingRoute;
        await openResponseScreen(route);
      } else {
        showTab("dashboard");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
