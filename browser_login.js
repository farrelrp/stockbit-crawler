#!/usr/bin/env node
/**
 * Interactive Browser Login for Stockbit (No 2Captcha, No DevTools).
 *
 * Opens a real Chromium window at https://stockbit.com/login using a persistent
 * profile. The user logs in normally (Google, Facebook, or email/password).
 * Once logged in, this script automatically extracts:
 *   1. All HttpOnly session & 7-day refresh cookies (via Playwright context.cookies())
 *   2. The 24-hour Bearer JWT (via GET https://exodus.api.stockbit.com/auth/v1/session)
 *
 * And pushes them directly to the app (or prints JSON when called with --json).
 * Auto-installs `playwright` and its Chromium browser if missing.
 *
 * Usage:
 *   node browser_login.js
 *   node browser_login.js --server http://your-vps:5000
 *   node browser_login.js --json [--timeout 300] [--profile ./config_data/browser_profile]
 */
const { execSync, spawnSync } = require('child_process');
const fs = require('fs');
const http = require('http');
const https = require('https');
const os = require('os');
const path = require('path');

// --- CLI args ---
function parseArgs() {
  const args = process.argv.slice(2);
  const parsed = {
    server: '',
    json: false,
    timeoutSec: 300,
    profileDir: '',
    channel: '',
    noAutoInstall: false,
  };

  for (let i = 0; i < args.length; i++) {
    switch (args[i]) {
      case '--server':
      case '-s':
        parsed.server = (args[++i] || '').replace(/\/+$/, '');
        break;
      case '--json':
        parsed.json = true;
        break;
      case '--timeout':
        parsed.timeoutSec = Math.max(30, parseInt(args[++i], 10) || 300);
        break;
      case '--profile':
        parsed.profileDir = args[++i] || '';
        break;
      case '--channel':
        parsed.channel = args[++i] || '';
        break;
      case '--no-auto-install':
        parsed.noAutoInstall = true;
        break;
      case '--help':
      case '-h':
        process.stdout.write(
          'Usage: node browser_login.js [--server http://host:5000] [--timeout 300] [--profile DIR] [--channel chrome] [--json]\n'
        );
        process.exit(0);
    }
  }
  return parsed;
}

// --- Logging ---
const logs = [];
function log(msg) {
  const line = `[${new Date().toISOString()}] ${msg}`;
  logs.push(line);
  process.stderr.write(line + '\n');
}

function outputResult(config, result) {
  result.logs = logs;
  if (config.json) {
    process.stdout.write(JSON.stringify(result) + '\n');
  } else if (result.success) {
    log(`SUCCESS: ${result.message || 'Session captured!'}`);
  } else {
    log(`FAILED: ${result.error || 'Unknown error'}`);
  }
}

// --- Auto-install Playwright & Chromium if missing ---
function ensurePlaywrightInstalled(noAutoInstall) {
  try {
    return require('playwright');
  } catch (e) {
    if (noAutoInstall) {
      throw new Error('playwright is not installed. Run: npm install playwright && npx playwright install chromium');
    }
  }

  // Install into repo dir if package.json exists here, else ~/.stockbit-browser-login
  const scriptDir = __dirname;
  const hasLocalPkg = fs.existsSync(path.join(scriptDir, 'package.json'));
  const installDir = hasLocalPkg
    ? scriptDir
    : path.join(os.homedir(), '.stockbit-browser-login');

  if (!fs.existsSync(installDir)) {
    fs.mkdirSync(installDir, { recursive: true });
  }

  const standaloneModule = path.join(installDir, 'node_modules', 'playwright');
  if (fs.existsSync(standaloneModule)) {
    return require(standaloneModule);
  }

  log(`Playwright not found. Installing playwright into ${installDir}...`);
  const npmCmd = process.platform === 'win32' ? 'npm.cmd' : 'npm';
  const res = spawnSync(
    npmCmd,
    ['install', '--no-audit', '--no-fund', '--no-save', 'playwright'],
    { cwd: installDir, stdio: ['ignore', 'pipe', 'pipe'], encoding: 'utf8' }
  );
  if (res.status !== 0) {
    throw new Error(`Failed to install playwright: ${(res.stderr || res.stdout || '').slice(0, 400)}`);
  }
  log('Playwright package installed.');
  return require(path.join(installDir, 'node_modules', 'playwright'));
}

function installChromiumBrowser() {
  log('Chromium browser binary not found. Running "npx playwright install chromium"...');
  const npxCmd = process.platform === 'win32' ? 'npx.cmd' : 'npx';
  const res = spawnSync(npxCmd, ['playwright', 'install', 'chromium'], {
    cwd: __dirname,
    stdio: ['ignore', 'pipe', 'pipe'],
    encoding: 'utf8',
  });
  if (res.status !== 0) {
    throw new Error(`Failed to install Chromium: ${(res.stderr || res.stdout || '').slice(0, 400)}`);
  }
  log('Chromium browser installed.');
}

async function launchBrowserContext(playwright, profileDir, channel, noAutoInstall) {
  const launchOpts = {
    headless: false,
    viewport: { width: 1280, height: 800 },
    args: ['--disable-blink-features=AutomationControlled'],
  };
  if (channel) {
    launchOpts.channel = channel;
  }

  try {
    return await playwright.chromium.launchPersistentContext(profileDir, launchOpts);
  } catch (err) {
    const msg = String(err && err.message ? err.message : err);
    if (!noAutoInstall && /Executable doesn't exist|browserType\.launch/i.test(msg)) {
      installChromiumBrowser();
      return await playwright.chromium.launchPersistentContext(profileDir, launchOpts);
    }
    throw err;
  }
}

// --- Push session to server ---
function postJson(urlStr, payload) {
  return new Promise((resolve, reject) => {
    const url = new URL(urlStr);
    const body = JSON.stringify(payload);
    const client = url.protocol === 'https:' ? https : http;
    const req = client.request(
      {
        hostname: url.hostname,
        port: url.port || (url.protocol === 'https:' ? 443 : 80),
        path: url.pathname + url.search,
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Content-Length': Buffer.byteLength(body),
        },
        timeout: 15000,
      },
      (res) => {
        let data = '';
        res.on('data', (chunk) => { data += chunk; });
        res.on('end', () => {
          try {
            resolve({ status: res.statusCode, json: JSON.parse(data) });
          } catch {
            resolve({ status: res.statusCode, text: data });
          }
        });
      }
    );
    req.on('error', reject);
    req.on('timeout', () => {
      req.destroy(new Error('Request timed out'));
    });
    req.write(body);
    req.end();
  });
}

// --- Main interactive login flow ---
async function runBrowserLogin(config) {
  const playwright = ensurePlaywrightInstalled(config.noAutoInstall);

  const defaultProfile = fs.existsSync(path.join(__dirname, 'config_data'))
    ? path.join(__dirname, 'config_data', 'browser_profile')
    : path.join(os.homedir(), '.stockbit-browser-login', 'profile');
  const profileDir = config.profileDir || defaultProfile;
  fs.mkdirSync(profileDir, { recursive: true });

  log(`Launching browser (profile: ${profileDir})...`);
  const context = await launchBrowserContext(
    playwright,
    profileDir,
    config.channel,
    config.noAutoInstall
  );

  let page = context.pages()[0] || (await context.newPage());
  let capturedToken = null;

  // Listen for any /auth/v1/session or /login/refresh response while user logs in
  context.on('response', async (response) => {
    const url = response.url();
    if (
      url.includes('/auth/v1/session') ||
      url.includes('/login/refresh') ||
      url.includes('/api/login')
    ) {
      try {
        if (response.status() === 200) {
          const data = await response.json().catch(() => null);
          const tok =
            data?.data?.access_token ||
            data?.data?.access?.token ||
            data?.access_token ||
            data?.token;
          if (tok && tok.length > 50) {
            capturedToken = tok;
          }
        }
      } catch {}
    }
  });

  try {
    log('Opening https://stockbit.com/login — please log in (Google or email)...');
    await page.goto('https://stockbit.com/login', {
      waitUntil: 'domcontentloaded',
      timeout: 30000,
    });

    const deadline = Date.now() + config.timeoutSec * 1000;
    let loggedIn = false;

    while (Date.now() < deadline) {
      if (context.pages().length === 0) {
        throw new Error('Browser was closed before login completed.');
      }

      // Check cookies for Stockbit's logged-in marker
      const currentCookies = await context.cookies([
        'https://stockbit.com',
        'https://exodus.api.stockbit.com',
      ]);
      const hasSocialFlag = currentCookies.some(
        (c) => c.name === 'sb_is_social_logged_in' && c.value === 'y'
      );
      const currentUrl = page.url();
      const leftLoginPage =
        currentUrl.startsWith('https://stockbit.com/') &&
        !currentUrl.includes('/login') &&
        !currentUrl.includes('/register') &&
        !currentUrl.includes('/verification');

      if (hasSocialFlag || leftLoginPage || capturedToken) {
        // Verify we can actually fetch a valid JWT from /auth/v1/session
        const bootToken = await page
          .evaluate(async () => {
            try {
              const r = await fetch('https://exodus.api.stockbit.com/auth/v1/session', {
                credentials: 'include',
              });
              if (!r.ok) return null;
              const d = await r.json();
              return d?.data?.access_token || d?.access_token || null;
            } catch {
              return null;
            }
          })
          .catch(() => null);

        if (bootToken && bootToken.length > 50) {
          capturedToken = bootToken;
          loggedIn = true;
          log('Login detected and verified via /auth/v1/session!');
          break;
        }
      }

      await new Promise((r) => setTimeout(r, 1000));
    }

    if (!loggedIn) {
      throw new Error(`Timed out after ${config.timeoutSec}s waiting for Stockbit login.`);
    }

    // Grab ALL cookies (including HttpOnly session & 7-day refresh cookies)
    const finalCookies = await context.cookies([
      'https://stockbit.com',
      'https://exodus.api.stockbit.com',
    ]);
    const cookieMap = new Map();
    for (const c of finalCookies) {
      cookieMap.set(c.name, c.value);
    }
    const cookieHeader = Array.from(cookieMap.entries())
      .map(([k, v]) => `${k}=${v}`)
      .join('; ');

    log(
      `Captured ${cookieMap.size} cookie(s) (including HttpOnly) and Bearer JWT (${capturedToken.length} chars).`
    );

    await context.close();

    // If --server was given (e.g. remote headless VPS), push directly to /api/token/set
    if (config.server) {
      const targetUrl = `${config.server}/api/token/set`;
      log(`Pushing session to ${targetUrl}...`);
      const pushResp = await postJson(targetUrl, {
        token: capturedToken,
        cookies: cookieHeader,
      });
      if (pushResp.status !== 200 || !pushResp.json?.success) {
        throw new Error(
          `Server rejected session (HTTP ${pushResp.status}): ${JSON.stringify(
            pushResp.json || pushResp.text
          ).slice(0, 300)}`
        );
      }
      log(`Session pushed to ${config.server} successfully!`);
      return {
        success: true,
        message: pushResp.json.message || 'Session pushed to server!',
        resumed_jobs: pushResp.json.resumed_jobs || 0,
        bearer_token: capturedToken,
        cookies: cookieHeader,
      };
    }

    return {
      success: true,
      message: 'Stockbit session captured via browser login!',
      bearer_token: capturedToken,
      cookies: cookieHeader,
    };
  } catch (err) {
    try {
      await context.close();
    } catch {}
    return {
      success: false,
      bearer_token: null,
      cookies: null,
      error: err.message || String(err),
    };
  }
}

// --- Entry point ---
(async () => {
  const config = parseArgs();
  try {
    const result = await runBrowserLogin(config);
    outputResult(config, result);
    process.exit(result.success ? 0 : 1);
  } catch (err) {
    outputResult(config, {
      success: false,
      bearer_token: null,
      cookies: null,
      error: err.message || String(err),
    });
    process.exit(1);
  }
})();
