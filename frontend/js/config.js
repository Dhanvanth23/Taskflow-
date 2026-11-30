// Public frontend configuration for TaskFlow.
// Safe for client & service worker use. NEVER put Firebase Admin private keys here.
// On Vercel, `scripts/generate-config.js` can overwrite this file from environment variables.

(function (root) {
  var isLocal =
    typeof location !== "undefined" &&
    (location.hostname === "localhost" || location.hostname === "127.0.0.1");

  root.TASKFLOW_CONFIG = {
    API_BASE_URL: isLocal
      ? "http://localhost:8000"
      : "https://your-taskflow-backend.example.com",
    VAPID_PUBLIC_KEY:
      "BC3aF_GiJudlOfrpvTu3nkCbGJm4283loNNlCJShZBMQixqELvz0-iwslZtMxSktiMQsBUfNwera_gPHtYbrVK0",
    DEFAULT_TIMEZONE: "Asia/Kolkata",
    FIREBASE_CONFIG: {
      apiKey: "AIzaSyCjFJWnP_p3k-6ywEMaXDP1Ji2wUOPthAg",
      authDomain: "taskflow-1fd6c.firebaseapp.com",
      projectId: "taskflow-1fd6c",
      storageBucket: "taskflow-1fd6c.firebasestorage.app",
      messagingSenderId: "985034526264",
      appId: "1:985034526264:web:7670ff7ab311c015a160cd"
    }
  };
})(typeof self !== "undefined" ? self : window);
