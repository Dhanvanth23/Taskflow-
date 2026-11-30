// Vercel build-time config generator.
// Preserves public defaults from js/config.js and overrides any provided Vercel env vars
// (e.g. API_BASE_URL pointing to your Railway backend).
const fs = require("fs");
const path = require("path");

const configPath = path.join(__dirname, "..", "js", "config.js");

// Default public config (safe for frontend)
let existing = {
  API_BASE_URL: "https://your-taskflow-backend.up.railway.app",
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

const config = {
  API_BASE_URL: process.env.API_BASE_URL || existing.API_BASE_URL,
  VAPID_PUBLIC_KEY: process.env.VAPID_PUBLIC_KEY || existing.VAPID_PUBLIC_KEY,
  DEFAULT_TIMEZONE: process.env.DEFAULT_TIMEZONE || existing.DEFAULT_TIMEZONE,
  FIREBASE_CONFIG: {
    apiKey: process.env.FIREBASE_API_KEY || existing.FIREBASE_CONFIG.apiKey,
    authDomain: process.env.FIREBASE_AUTH_DOMAIN || existing.FIREBASE_CONFIG.authDomain,
    projectId: process.env.FIREBASE_PROJECT_ID || existing.FIREBASE_CONFIG.projectId,
    storageBucket: process.env.FIREBASE_STORAGE_BUCKET || existing.FIREBASE_CONFIG.storageBucket,
    messagingSenderId:
      process.env.FIREBASE_MESSAGING_SENDER_ID || existing.FIREBASE_CONFIG.messagingSenderId,
    appId: process.env.FIREBASE_APP_ID || existing.FIREBASE_CONFIG.appId
  }
};

if (!process.env.API_BASE_URL && !process.env.FIREBASE_API_KEY) {
  console.log("No Vercel env vars set; keeping local-aware js/config.js.");
  process.exit(0);
}

const content = `// Auto-generated at build time for Vercel deployment
(function (root) {
  var isLocal =
    typeof location !== "undefined" &&
    (location.hostname === "localhost" || location.hostname === "127.0.0.1");

  root.TASKFLOW_CONFIG = ${JSON.stringify(config, null, 2)};
  if (isLocal) {
    root.TASKFLOW_CONFIG.API_BASE_URL = "http://localhost:8000";
  }
})(typeof self !== "undefined" ? self : window);
`;

fs.writeFileSync(configPath, content, "utf8");
console.log("Generated js/config.js with API_BASE_URL=" + config.API_BASE_URL);
