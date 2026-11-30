# TaskFlow – Mobile Push Notifications & Accountability System

TaskFlow is a mobile-first PWA task manager with an accountability push-notification system powered by **Firebase Cloud Messaging (FCM)**, **Firestore**, **Firebase Authentication**, **FastAPI**, and a persistent **APScheduler** background worker.

## Architecture

The repository is strictly separated into three independently deployable components:

- `frontend/` – Static HTML, CSS, Vanilla JS, PWA manifest, and `firebase-messaging-sw.js` (deployable to **Vercel**).
- `backend/` – FastAPI REST API (`app/`) for tasks, device registration, and reminder actions (deployable to **Render / Railway / Fly.io**).
- `worker/` – Persistent background reminder scheduler (`worker.py`) sharing `backend/app` service modules (deployable as a **background worker**).
- `firestore.rules` & `firestore.indexes.json` – Firestore security rules and composite indexes.

---

## 1. Firebase Setup (Required Once)

1. **Create a Firebase Project** in the [Firebase Console](https://console.firebase.google.com/).
2. **Authentication**:
   - Enable **Email/Password** and **Google** sign-in providers.
   - Add your Vercel domain (e.g. `your-app.vercel.app`) and `localhost` to **Authorized domains**.
3. **Firestore Database**:
   - Create a Firestore database in production mode.
   - Deploy `firestore.rules` and `firestore.indexes.json` using Firebase CLI (`firebase deploy --only firestore`) or paste them in the Firebase Console.
4. **Firebase Cloud Messaging (Web Push)**:
   - Go to **Project Settings → Cloud Messaging → Web configuration**.
   - Click **Generate key pair** under **Web Push certificates** to get your **VAPID public key**.
5. **Web App Config**:
   - Go to **Project Settings → General → Your apps → Web app** and copy `apiKey`, `authDomain`, `projectId`, `storageBucket`, `messagingSenderId`, and `appId`.
6. **Service Account (Backend & Worker only)**:
   - Go to **Project Settings → Service accounts → Generate new private key**.
   - Never commit this JSON file or place it in `frontend/`.

---

## 2. Local Development

### Backend (`backend/`)
```bash
cd backend
cp .env.example .env
# Edit .env and set FIREBASE_SERVICE_ACCOUNT_PATH=./serviceAccountKey.json and FIREBASE_PROJECT_ID
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

### Worker (`worker/`)
In a separate terminal:
```bash
cd worker
cp .env.example .env
# Edit .env with the same Firebase credentials and FRONTEND_URL=http://localhost:3000
pip install -r requirements.txt
python worker.py
```

### Frontend (`frontend/`)
In a third terminal:
1. Update `frontend/js/config.js` with your public `FIREBASE_CONFIG` and `VAPID_PUBLIC_KEY`.
2. Serve `frontend/` on `http://localhost:3000` (e.g. `npx serve -l 3000` or `python -m http.server 3000`).

---

## 3. Deploying `frontend/` to Vercel

1. Import the repository in **Vercel**.
2. Set **Root Directory** to `frontend`.
3. Add **Environment Variables** in Vercel Project Settings (used by `scripts/generate-config.js`):
   - `API_BASE_URL` (e.g. `https://taskflow-api.onrender.com`)
   - `VAPID_PUBLIC_KEY`
   - `FIREBASE_API_KEY`
   - `FIREBASE_AUTH_DOMAIN`
   - `FIREBASE_PROJECT_ID`
   - `FIREBASE_STORAGE_BUCKET`
   - `FIREBASE_MESSAGING_SENDER_ID`
   - `FIREBASE_APP_ID`
4. Deploy. `vercel.json` automatically configures `Service-Worker-Allowed: /` and `Cache-Control: no-cache` for `/firebase-messaging-sw.js`.

---

## 4. Deploying `backend/` (FastAPI Web Service)

Deploy `backend/` to Render, Railway, or Fly.io using `backend/Dockerfile` or `backend/Procfile`:
- **Root Directory**: `backend`
- **Start Command**: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- **Environment Variables**:
  - `FIREBASE_SERVICE_ACCOUNT_JSON` (paste the entire service account JSON string)
  - `FIREBASE_PROJECT_ID`
  - `FRONTEND_URL` (your Vercel URL, e.g. `https://taskflow.vercel.app`)
  - `CORS_ORIGINS` (your Vercel URL)
  - `TIMEZONE=Asia/Kolkata`

---

## 5. Deploying `worker/` via GitHub Actions (Recommended, Free & Independent of Render)

Instead of paying for an always-on worker or relying on Render's sleeping free web service, TaskFlow includes a lightweight one-shot worker ([`worker/run_once.py`](worker/run_once.py)) and workflow ([`.github/workflows/reminders.yml`](.github/workflows/reminders.yml)) that runs every **5 minutes** via GitHub Actions:

1. **Add GitHub Repository Secrets** (**GitHub Repo → Settings → Secrets and variables → Actions → New repository secret**):
   - `FIREBASE_SERVICE_ACCOUNT_JSON` = *(paste the full JSON contents of your Firebase Admin service account file)*
   - `FIREBASE_PROJECT_ID` = `taskflow-1fd6c`
   - `FRONTEND_URL` = `https://<your-vercel-app>.vercel.app` *(used for HTTPS notification click links)*
2. **Enable the Workflow**:
   - Go to the **Actions** tab in your GitHub repository.
   - Select **TaskFlow Scheduled Reminders** and click **Enable workflow** if prompted.
3. **Manual Test Run**:
   - In **Actions → TaskFlow Scheduled Reminders**, click **Run workflow** (`workflow_dispatch`) to trigger `worker/run_once.py` immediately and inspect the logs (`checked=... sent=... skipped=... failed=...`).

*(Alternatively, `worker/Dockerfile` is still available if you ever want to run `worker/worker.py` on Northflank or Railway.)*

---

## 6. Level 2 AI Agent (Gemini API) Configuration

TaskFlow includes a bounded tool-calling AI scheduling and accountability agent powered by the **Gemini API** (`backend/app/services/agent_service.py`, `backend/app/services/llm_provider.py`, `backend/app/services/agent_tools.py`):

- **Environment Variables** (`backend/.env` or Render/Railway):
  - `LLM_PROVIDER=gemini`
  - `GEMINI_API_KEY=<your-gemini-api-key>`
  - `GEMINI_MODEL=gemini-2.5-flash` (configurable)
  - `GEMINI_TIMEOUT_SECONDS=20`
  - `AGENT_MAX_TOOL_STEPS=6`
- **Fallback Behavior**: If `GEMINI_API_KEY` is not set or the Gemini API is rate-limited/unavailable, the backend automatically uses its deterministic conflict-free slot finder (`find_available_slots`) so scheduling and rescheduling continue working reliably.
- **Agent Endpoints**:
  - `GET /api/agent/settings` / `PUT /api/agent/settings`
  - `GET /api/agent/decisions`
  - `GET /api/agent/patterns`
  - `POST /api/agent/schedule/{task_id}`

---

## 7. Android Notification Testing & Troubleshooting

1. Open the deployed Vercel HTTPS URL on **Android Chrome** and sign in.
2. Go to **Notifications → Enable Notifications** and accept the browser permission prompt.
3. Click **Send Test Notification** to verify device registration and push delivery.
4. Create a **Daily** task (reminds automatically at **11:00 AM, 4:00 PM, 7:00 PM & 10:00 PM IST**), a **Weekly** task (reminds once a day at **11:00 AM IST**), or a **Custom** AI-scheduled task.
5. Close TaskFlow or lock your phone screen; when the reminder arrives, tap **Done**, **Not Done** (with optional reason for AI rescheduling), or **Snooze**.

### Troubleshooting
- **Notifications not arriving**: Ensure the site is served over HTTPS (or `localhost`), `firebase-messaging-sw.js` is registered at `/`, and `worker/worker.py` is running.
- **401 Unauthorized**: Verify Firebase Auth is enabled and your Vercel domain is listed under **Authentication → Settings → Authorized domains**.
- **AI Agent using fallback**: Ensure `GEMINI_API_KEY` is set in `backend/.env` (never in `frontend/`).

---

## 8. Running Tests

```bash
cd backend
python -m tests.test_reminders_and_api
python -m tests.test_agent_and_scheduling
```
