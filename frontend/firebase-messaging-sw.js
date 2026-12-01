/* TaskFlow Service Worker: Firebase Cloud Messaging + PWA Offline Shell */
/* eslint-disable no-undef */

importScripts("/js/config.js");
importScripts("https://www.gstatic.com/firebasejs/10.14.1/firebase-app-compat.js");
importScripts("https://www.gstatic.com/firebasejs/10.14.1/firebase-messaging-compat.js");

const CACHE_NAME = "taskflow-shell-v3";
const APP_SHELL = [
  "/",
  "/index.html",
  "/offline.html",
  "/manifest.json",
  "/css/styles.css",
  "/js/config.js",
  "/js/notifications.js",
  "/js/app.js",
  "/icons/icon-192.png",
  "/icons/icon-512.png",
  "/icons/badge-72.png"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) return;

  if (event.request.mode === "navigate") {
    event.respondWith(
      fetch(event.request).catch(async () => {
        const cached = await caches.match("/index.html");
        return cached || caches.match("/offline.html");
      })
    );
    return;
  }

  event.respondWith(
    fetch(event.request)
      .then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(event.request))
  );
});

function hasValidFirebaseConfig(cfg) {
  return (
    cfg &&
    cfg.apiKey &&
    cfg.apiKey !== "YOUR_FIREBASE_API_KEY" &&
    cfg.projectId &&
    cfg.projectId !== "YOUR_PROJECT_ID"
  );
}

const tfConfig = (self.TASKFLOW_CONFIG && self.TASKFLOW_CONFIG.FIREBASE_CONFIG) || {};

if (hasValidFirebaseConfig(tfConfig)) {
  firebase.initializeApp(tfConfig);
  const messaging = firebase.messaging();

  messaging.onBackgroundMessage((payload) => {
    const data = (payload && payload.data) || {};
    const notif = (payload && payload.notification) || {};

    const title = notif.title || data.title || "TaskFlow – Task Reminder";
    const body =
      notif.body ||
      data.body ||
      (data.taskTitle
        ? `Time to ${data.taskTitle}. Did you complete this task?`
        : "Did you complete your scheduled task?");

    const isTest = data.notificationType === "test";
    const includeActions = data.includeActions !== "false" && !isTest;
    const options = {
      body,
      icon: "/icons/icon-192.png",
      badge: "/icons/badge-72.png",
      tag: `taskflow-${data.scheduledReminderId || data.taskId || "general"}`,
      renotify: true,
      silent: false,
      vibrate: [200, 100, 200, 100, 200],
      requireInteraction: !isTest,
      data: {
        taskId: data.taskId || "",
        userId: data.userId || "",
        notificationType: data.notificationType || "task_reminder",
        actionType: data.actionType || "prompt",
        scheduledReminderId: data.scheduledReminderId || "",
        taskTitle: data.taskTitle || ""
      }
    };

    if (includeActions) {
      options.actions = [
        { action: "done", title: "Done" },
        { action: "not_done", title: "Not Done" },
        { action: "snooze", title: "Snooze" }
      ];
    }

    return self.registration.showNotification(title, options).catch(() => {
      // Fallback for browsers that do not support notification actions
      delete options.actions;
      return self.registration.showNotification(title, options);
    });
  });
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();

  const data = (event.notification && event.notification.data) || {};
  const action = event.action || "open";
  const taskId = data.taskId || "";
  const reminderId = data.scheduledReminderId || "";

  let targetPath = "/";
  if (taskId && taskId !== "test" && reminderId && reminderId !== "test") {
    const params = new URLSearchParams({
      view: "respond",
      taskId,
      reminderId,
      action
    });
    targetPath = `/?${params.toString()}`;
  }

  const targetUrl = new URL(targetPath, self.location.origin).href;

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if (client.url.startsWith(self.location.origin) && "focus" in client) {
          if ("navigate" in client) {
            return client.navigate(targetUrl).then((navClient) => {
              if (navClient) {
                navClient.postMessage({
                  type: "TASKFLOW_NOTIFICATION_CLICK",
                  taskId,
                  reminderId,
                  action
                });
                return navClient.focus();
              }
              return client.focus();
            });
          }
          client.postMessage({
            type: "TASKFLOW_NOTIFICATION_CLICK",
            taskId,
            reminderId,
            action
          });
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});
