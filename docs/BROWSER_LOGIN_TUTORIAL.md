# Stockbit Scraper — Laptop Launch & Browser Login Guide (Windows & Mac)

This guide walks you through launching the app on **Windows or Mac** and signing into Stockbit with **Google or Email/Password** — no 2Captcha and no DevTools needed.

Once signed in, the app automatically renews your **24-hour** access token and rotates your **7-day** `HttpOnly` refresh cookie in the background so your scraping and orderbook streaming stay connected.

---

## One-Time Prerequisites

- **Python 3.10+**
- **Node.js 18+** (download from [nodejs.org](https://nodejs.org) — LTS version)
- **Playwright & Chromium**: You do **not** need to install these manually. The first time you click **Open Browser & Login**, the script installs both automatically.

---

## Step 1 — Launch the App

### On Windows
- Double-click **`scripts\RUN_APP.bat`**, **or** open Command Prompt / PowerShell in the project folder and run:
  ```bat
  python app.py
  ```

### On Mac
- Open **Terminal** in the project folder and run:
  ```bash
  ./scripts/run.sh
  ```
  *(or `python3 app.py` if your Python environment is already activated)*

Then open your browser and go to:
**`http://localhost:5000/settings`**

---

## Step 2 — Click "Open Browser & Login"

On the **Settings** page, scroll to the **Browser Login (Recommended — No 2Captcha)** card and click **Open Browser & Login**.

![Step 1 — Click Open Browser & Login](images/step1_browser_login_card.png)

- On the very first run, wait ~20–40 seconds while it automatically downloads Playwright and Chromium (you'll see live progress in the black log box).
- After that, a Chromium window opens immediately at Stockbit.

---

## Step 3 — Sign In Normally on Stockbit

Sign in just like you normally do — using your **Google account** (Arrow 1) or **Email & Password** (Arrow 2):

![Step 2 — Sign in on Stockbit](images/step2_stockbit_login.png)

1. Click **Masuk dengan Google** and select your Google account (or type your Email & Password and click **Masuk**).
2. Complete any normal Google 2FA or Stockbit email OTP prompt if asked.
3. **Wait 1–2 seconds** once you land on the Stockbit home/stream page:
   - The script automatically captures **all `HttpOnly` cookies** (including the 7-day refresh cookie) and the **24h Bearer JWT**.
   - The Chromium window **closes automatically**.
   - Any paused jobs resume immediately and the Orderbook daemon reconnects.

*(Tip: Your browser profile is saved locally in `config_data/browser_profile`, so next time you ever need to re-login, Google is already signed in.)*

---

## Step 4 — Verify Active Session (Auto-Refresh Is Now Active)

Back on **Settings → Current Session Details**, you'll see both your **Bearer Token** and **Session Cookies** filled in.

![Step 3 — Current Session Details](images/step3_session_details.png)

- **Day-to-day (hands-free):** Before the 24h token expires (or on any HTTP 401), the app automatically calls Stockbit's `/login/refresh` endpoint using your saved `HttpOnly` cookies, extending both the 24h JWT and the 7-day refresh window.
- **Arrow 1 (`Refresh Session Now`):** Click anytime to manually force an immediate token + cookie refresh.
- **Arrow 2 (`Update Session / Cookies`):** Optional manual fallback (paste a DevTools Copy-as-cURL or raw Cookie header).

---

## Troubleshooting

- **Only need to re-login if the laptop was off for more than 7 days** (or if you manually logged out of Stockbit) — just click **Open Browser & Login** again.
- **Want to run browser login directly from Terminal / PowerShell?**
  ```bash
  node browser_login.js --server http://localhost:5000
  ```
