/* TaskFlow Push Notification & Device Registration Manager */

(function (global) {
  const DEVICE_ID_KEY = "taskflow_device_id";
  const FCM_TOKEN_KEY = "taskflow_fcm_token";

  function getDeviceId() {
    let id = localStorage.getItem(DEVICE_ID_KEY);
    if (!id) {
      id =
        (crypto.randomUUID && crypto.randomUUID().replace(/-/g, "")) ||
        `dev_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
      localStorage.setItem(DEVICE_ID_KEY, id);
    }
    return id;
  }

  function detectPlatform() {
    const ua = navigator.userAgent || "";
    if (/android/i.test(ua)) return "android";
    if (/iphone|ipad|ipod/i.test(ua)) return "ios";
    return "web";
  }

  function detectBrowser() {
    const ua = navigator.userAgent || "";
    if (/edg/i.test(ua)) return "Edge";
    if (/chrome|crios/i.test(ua)) return "Chrome";
    if (/firefox|fxios/i.test(ua)) return "Firefox";
    if (/safari/i.test(ua)) return "Safari";
    return "Browser";
  }

  function isHttpsOrLocal() {
    return (
      window.isSecureContext ||
      location.protocol === "https:" ||
      location.hostname === "localhost" ||
      location.hostname === "127.0.0.1"
    );
  }

  function playNotificationChime() {
    try {
      const AudioCtx = global.AudioContext || global.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const notes = [587.33, 880];
      notes.forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        const start = ctx.currentTime + idx * 0.14;
        gain.gain.setValueAtTime(0.001, start);
        gain.gain.exponentialRampToValueAtTime(0.22, start + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, start + 0.25);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(start);
        osc.stop(start + 0.26);
      });
    } catch (_e) {
      // Ignore audio policy restrictions before user gesture
    }
  }

  class NotificationManager {
    constructor({ apiRequest, onStatusChange, onForegroundReminder }) {
      this.apiRequest = apiRequest;
      this.onStatusChange = onStatusChange;
      this.onForegroundReminder = onForegroundReminder;
      this.swRegistration = null;
      this.messaging = null;
      this.currentToken = localStorage.getItem(FCM_TOKEN_KEY) || null;
    }

    initMessagingIfReady() {
      const cfg = global.TASKFLOW_CONFIG || {};
      const fb = cfg.FIREBASE_CONFIG || {};
      if (!fb.apiKey || fb.apiKey === "YOUR_FIREBASE_API_KEY") {
        return null;
      }
      if (!this.messaging && global.firebase && global.firebase.messaging && global.firebase.messaging.isSupported()) {
        this.messaging = global.firebase.messaging();
        this.messaging.onMessage((payload) => {
          const data = (payload && payload.data) || {};
          playNotificationChime();
          if (
            Notification.permission === "granted" &&
            this.swRegistration &&
            this.swRegistration.showNotification
          ) {
            const title = data.title || "TaskFlow – Task Reminder";
            const body = data.body || "Reminder from TaskFlow";
            this.swRegistration
              .showNotification(title, {
                body,
                icon: "/icons/icon-192.png",
                badge: "/icons/badge-72.png",
                silent: false,
                vibrate: [200, 100, 200],
                tag: `taskflow-${data.scheduledReminderId || data.taskId || "fg"}`,
                renotify: true,
                data
              })
              .catch(() => {});
          }
          if (typeof this.onForegroundReminder === "function") {
            this.onForegroundReminder(payload, data);
          }
        });
      }
      return this.messaging;
    }

    getInitialPermissionState() {
      if (!("Notification" in window) || !("serviceWorker" in navigator)) {
        return { permissionText: "Notifications not enabled", supported: false };
      }
      if (Notification.permission === "granted") {
        return { permissionText: "Notifications enabled", supported: true };
      }
      if (Notification.permission === "denied") {
        return { permissionText: "Permission denied", supported: true };
      }
      return { permissionText: "Notifications not enabled", supported: true };
    }

    async refreshStatus() {
      const perm = this.getInitialPermissionState();
      try {
        const backendStatus = await this.apiRequest("/api/notifications/status", { method: "GET" });
        this.onStatusChange({
          permissionText: perm.permissionText,
          deviceText: backendStatus.registered ? "Device registered" : "Not registered",
          activeDeviceCount: backendStatus.activeDeviceCount || 0,
          lastSuccessfulTestAt: backendStatus.lastSuccessfulTestAt || null,
          registered: Boolean(backendStatus.registered)
        });
      } catch (_err) {
        this.onStatusChange({
          permissionText: perm.permissionText,
          deviceText: "Not registered",
          activeDeviceCount: 0,
          lastSuccessfulTestAt: null,
          registered: false
        });
      }
    }

    async enableNotifications() {
      if (!("Notification" in window) || !("serviceWorker" in navigator)) {
        this.onStatusChange({
          permissionText: "Notifications not enabled",
          deviceText: "Registration failed",
          feedback: "This browser does not support push notifications.",
          feedbackType: "danger"
        });
        return;
      }

      if (!isHttpsOrLocal()) {
        this.onStatusChange({
          permissionText: "Notifications not enabled",
          deviceText: "Registration failed",
          feedback: "Push notifications require HTTPS.",
          feedbackType: "danger"
        });
        return;
      }

      const cfg = global.TASKFLOW_CONFIG || {};
      if (!cfg.VAPID_PUBLIC_KEY || cfg.VAPID_PUBLIC_KEY === "YOUR_FIREBASE_VAPID_PUBLIC_KEY") {
        this.onStatusChange({
          permissionText: "Notifications not enabled",
          deviceText: "Registration failed",
          feedback: "VAPID public key is not configured yet in js/config.js.",
          feedbackType: "danger"
        });
        return;
      }

      this.onStatusChange({
        permissionText: "Permission requested",
        deviceText: "Registering...",
        feedback: "Please allow notifications in your browser prompt.",
        feedbackType: "info"
      });

      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        const text = permission === "denied" ? "Permission denied" : "Notifications not enabled";
        this.onStatusChange({
          permissionText: text,
          deviceText: "Not registered",
          feedback:
            permission === "denied"
              ? "Notification permission was denied. Enable it in your browser site settings."
              : "Notification permission was dismissed.",
          feedbackType: "danger"
        });
        return;
      }

      this.onStatusChange({
        permissionText: "Notifications enabled",
        deviceText: "Registering..."
      });

      try {
        this.swRegistration = await navigator.serviceWorker.register("/firebase-messaging-sw.js", {
          scope: "/"
        });
        await navigator.serviceWorker.ready;

        const messaging = this.initMessagingIfReady();
        if (!messaging) {
          throw new Error("Firebase Messaging is not supported or not configured.");
        }

        const fcmToken = await messaging.getToken({
          vapidKey: cfg.VAPID_PUBLIC_KEY,
          serviceWorkerRegistration: this.swRegistration
        });

        if (!fcmToken) {
          throw new Error("Could not generate FCM registration token.");
        }

        const deviceId = getDeviceId();
        await this.apiRequest("/api/notifications/register-device", {
          method: "POST",
          body: JSON.stringify({
            token: fcmToken,
            platform: detectPlatform(),
            browser: detectBrowser(),
            deviceId
          })
        });

        this.currentToken = fcmToken;
        localStorage.setItem(FCM_TOKEN_KEY, fcmToken);

        await this.refreshStatus();
        this.onStatusChange({
          permissionText: "Notifications enabled",
          deviceText: "Device registered",
          feedback: "Device registered! You will now receive TaskFlow reminders.",
          feedbackType: "success"
        });
      } catch (err) {
        this.onStatusChange({
          permissionText: "Notifications enabled",
          deviceText: "Registration failed",
          feedback: err.message || "Failed to register device for push notifications.",
          feedbackType: "danger"
        });
      }
    }

    async disableNotifications() {
      const deviceId = getDeviceId();
      try {
        await this.apiRequest("/api/notifications/unregister-device", {
          method: "POST",
          body: JSON.stringify({
            token: this.currentToken,
            deviceId
          })
        });

        if (this.messaging && this.currentToken) {
          try {
            await this.messaging.deleteToken();
          } catch (_e) {
            // Ignore client token deletion failures
          }
        }

        localStorage.removeItem(FCM_TOKEN_KEY);
        this.currentToken = null;
        await this.refreshStatus();
        this.onStatusChange({
          deviceText: "Not registered",
          feedback: "Push notifications disabled for this device.",
          feedbackType: "info"
        });
      } catch (err) {
        this.onStatusChange({
          feedback: err.message || "Could not disable notifications.",
          feedbackType: "danger"
        });
      }
    }

    async sendTestNotification() {
      try {
        const res = await this.apiRequest("/api/notifications/test", {
          method: "POST",
          body: JSON.stringify({ token: this.currentToken })
        });
        await this.refreshStatus();
        this.onStatusChange({
          feedback: res.message || "Test notification sent!",
          feedbackType: "success"
        });
      } catch (err) {
        this.onStatusChange({
          feedback: err.message || "Failed to send test notification.",
          feedbackType: "danger"
        });
      }
    }
  }

  global.TaskFlowNotifications = {
    NotificationManager,
    getDeviceId
  };
})(window);
