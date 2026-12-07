#!/usr/bin/env node
/**
 * General-purpose UX Invariant Crawler & Chaos Probe for stp-ui-review.
 *
 * Discovers routes from the app sidebar (plus optional seed routes) and tests
 * page-agnostic UX invariants without per-page hardcoded selectors:
 *   1. Runtime stability: zero uncaught `pageerror`, `console.error`, HTTP 5xx.
 *   2. Layout sanity: zero horizontal overflow (`docOverflow === 0`) at 1440x900 & 1280x800.
 *   3. Silent / dead click detection: non-destructive buttons & tabs produce observable
 *      feedback (URL change, DOM mutation, dialog/popover, or network request).
 *   4. Filter / tab reload persistence & list->detail->back round-trip preservation.
 *   5. Slow-network (`--slow-ms`) + fast-switch race fuzzing on tabs/filters.
 *
 * Usage:
 *   node tools/dev/ux_invariant_crawler.mjs [--out-dir /tmp/ux-probe] [--slow-ms 900]
 */
import { createRequire } from 'node:module';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);
const playwrightPath = process.env.PLAYWRIGHT_CORE_PATH
  || '/home/debian13/.npm/_npx/e41f203b7505f1fb/node_modules/playwright-core';
function resolveChromiumPath() {
  if (process.env.CHROMIUM_PATH) return process.env.CHROMIUM_PATH;
  const cacheDir = path.join(os.homedir(), '.cache/ms-playwright');
  if (fs.existsSync(cacheDir)) {
    const dirs = fs.readdirSync(cacheDir).filter((d) => d.startsWith('chromium-')).sort().reverse();
    for (const d of dirs) {
      const candidate = path.join(cacheDir, d, 'chrome-linux64/chrome');
      if (fs.existsSync(candidate)) return candidate;
    }
  }
  return undefined;
}

const chromiumPath = resolveChromiumPath();

const { chromium } = require(playwrightPath);

function argValue(flag, fallback) {
  const idx = process.argv.indexOf(flag);
  return idx >= 0 && process.argv[idx + 1] ? process.argv[idx + 1] : fallback;
}

const outDir = argValue('--out-dir', '/tmp/ux-probe');
const slowMs = Number.parseInt(argValue('--slow-ms', '900'), 10) || 900;
fs.mkdirSync(outDir, { recursive: true });

const baseUrl = process.env.UI_REVIEW_BASE_URL || 'http://stp-ui-review.localhost:15179';
const credsPath = path.join(os.homedir(), '.local/state/stp-ui-review/stack/credentials.json');
const creds = JSON.parse(fs.readFileSync(credsPath, 'utf8'));

const DESTRUCTIVE_RE = /删除|停用|归档|重启|热更新|创建|新建|保存|提交|中止|终止|释放|清理|退役|退出|注销|确认|delete|remove|retire|abort|reset|logout|sign\s*out|submit|create|save/i;

const SEED_ROUTES = [
  '/',
  '/execution/plan-runs',
  '/orchestration/plans',
  '/devices',
  '/hosts',
  '/projects',
  '/test-suites',
];

const report = {
  baseUrl,
  slowMs,
  startedAt: new Date().toISOString(),
  routesChecked: [],
  errors: [],
  warnings: [],
};

function addFinding(level, route, kind, detail) {
  const entry = { route, kind, detail };
  report[level === 'error' ? 'errors' : 'warnings'].push(entry);
}

async function waitSettled(page, ms = 350) {
  await page.waitForLoadState('networkidle', { timeout: 5000 }).catch(() => {});
  await page.waitForTimeout(ms);
}

async function discoverRoutes(page) {
  const hrefs = await page.evaluate(() => {
    const links = Array.from(document.querySelectorAll('nav a[href], aside a[href]'));
    return links
      .map((a) => a.getAttribute('href') || '')
      .filter((h) => h.startsWith('/') && !h.startsWith('//'));
  });
  return Array.from(new Set([...SEED_ROUTES, ...hrefs]));
}

async function checkLayout(page, route, vp) {
  await page.setViewportSize(vp);
  await page.waitForTimeout(150);
  const metrics = await page.evaluate(() => {
    const docOverflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
    const bodyTextLen = (document.body.innerText || '').trim().length;
    const hasErrorBoundary = /something went wrong|渲染出错|application error/i.test(document.body.innerText || '');
    return { docOverflow, bodyTextLen, hasErrorBoundary };
  });
  if (metrics.docOverflow > 0) {
    addFinding('error', route, 'horizontal_overflow', `viewport=${vp.width}x${vp.height} overflow=${metrics.docOverflow}px`);
    await page.screenshot({ path: path.join(outDir, `overflow_${route.replace(/\W+/g, '_')}_${vp.width}.png`) });
  }
  if (metrics.bodyTextLen < 10 || metrics.hasErrorBoundary) {
    addFinding('error', route, 'broken_or_blank_render', `viewport=${vp.width}x${vp.height} bodyTextLen=${metrics.bodyTextLen}`);
  }
}

async function probeSilentClicks(page, route) {
  await page.setViewportSize({ width: 1440, height: 900 });
  const candidates = await page.evaluate((destructivePattern) => {
    const re = new RegExp(destructivePattern, 'i');
    const els = Array.from(document.querySelectorAll('main [role="tab"], main button:not([disabled])'));
    return els
      .filter((el) => {
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) return false;
        const label = (el.innerText || el.getAttribute('aria-label') || '').trim();
        if (!label || re.test(label)) return false;
        if (el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true') return false;
        return true;
      })
      .slice(0, 6)
      .map((el, idx) => {
        el.setAttribute('data-ux-probe-idx', String(idx));
        return {
          idx,
          label: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 40),
          role: el.getAttribute('role') || el.tagName.toLowerCase(),
        };
      });
  }, DESTRUCTIVE_RE.source);

  for (const item of candidates) {
    const locator = page.locator(`[data-ux-probe-idx="${item.idx}"]`).first();
    if ((await locator.count()) === 0) continue;

    let requestsFired = 0;
    const onReq = (req) => {
      if (req.url().includes('/api/')) requestsFired += 1;
    };
    page.on('request', onReq);

    const before = await page.evaluate(() => ({
      url: location.href,
      textLen: (document.body.innerText || '').length,
      dialogs: document.querySelectorAll('[role="dialog"], [role="menu"], [data-radix-popper-content-wrapper]').length,
      probeAttr: document.activeElement?.outerHTML?.slice(0, 60) || '',
    }));

    await locator.click({ timeout: 2000 }).catch(() => {});
    await page.waitForTimeout(450);

    const after = await page.evaluate(() => ({
      url: location.href,
      textLen: (document.body.innerText || '').length,
      dialogs: document.querySelectorAll('[role="dialog"], [role="menu"], [data-radix-popper-content-wrapper]').length,
    }));

    page.off('request', onReq);

    const changed =
      before.url !== after.url ||
      before.textLen !== after.textLen ||
      before.dialogs !== after.dialogs ||
      requestsFired > 0;

    if (!changed) {
      addFinding('warning', route, 'silent_click', `control="${item.label}" (${item.role}) produced no URL/DOM/dialog/API change`);
    }

    // Close any opened popover/dialog and return to the route if navigated away
    if (after.dialogs > before.dialogs) {
      await page.keyboard.press('Escape').catch(() => {});
      await page.waitForTimeout(150);
    }
    if (new URL(after.url).pathname !== route) {
      await page.goto(`${baseUrl}${route}`, { waitUntil: 'networkidle' }).catch(() => {});
      await waitSettled(page, 200);
      break; // DOM indices invalidated after navigation
    }
  }
}

async function probeRoundTripAndReload(page, route) {
  await page.goto(`${baseUrl}${route}`, { waitUntil: 'networkidle' });
  await waitSettled(page, 250);

  // Switch a non-active tab if available to test URL/reload persistence
  const tabs = page.locator('main [role="tab"]');
  if ((await tabs.count()) >= 2) {
    const secondTab = tabs.nth(1);
    const label = ((await secondTab.innerText().catch(() => '')) || '').trim();
    if (label && !DESTRUCTIVE_RE.test(label)) {
      await secondTab.click().catch(() => {});
      await waitSettled(page, 250);
      const urlWithFilter = page.url();
      if (new URL(urlWithFilter).search) {
        await page.reload({ waitUntil: 'networkidle' });
        await waitSettled(page, 200);
        if (page.url() !== urlWithFilter) {
          addFinding('warning', route, 'reload_lost_query', `before=${urlWithFilter} after=${page.url()}`);
        }
      }
    }
  }

  // Test clickable list row -> detail -> in-app back button round-trip
  const row = page.locator('main tbody tr[role="button"], main [data-testid$="-card"][role="button"]').first();
  if ((await row.count()) > 0) {
    const beforeListUrl = page.url();
    await row.click().catch(() => {});
    await waitSettled(page, 350);
    const detailUrl = page.url();
    if (detailUrl !== beforeListUrl) {
      const backBtn = page
        .locator('button:has-text("返回"), a:has-text("返回"), nav[aria-label*="breadcrumb" i] a, [aria-label*="返回"]')
        .first();
      if ((await backBtn.count()) > 0) {
        await backBtn.click().catch(() => {});
        await waitSettled(page, 300);
        const afterBackUrl = page.url();
        if (afterBackUrl === detailUrl) {
          addFinding('warning', route, 'back_button_stuck', `detail=${detailUrl} stayed unchanged after clicking back`);
        } else if (new URL(beforeListUrl).search && afterBackUrl !== beforeListUrl) {
          addFinding('warning', route, 'back_lost_query', `expected=${beforeListUrl} actual=${afterBackUrl}`);
        }
      }
    }
  }
}

async function probeSlowNetworkFastSwitch(page, route) {
  await page.route('**/api/v1/**', async (routeHandler) => {
    if (routeHandler.request().method() === 'GET') {
      await new Promise((r) => setTimeout(r, slowMs));
    }
    await routeHandler.continue().catch(() => {});
  });

  try {
    await page.goto(`${baseUrl}${route}`, { waitUntil: 'domcontentloaded' });
    await page.waitForTimeout(300);
    const tabs = page.locator('main [role="tab"]');
    const tabCount = await tabs.count();
    if (tabCount >= 3) {
      await tabs.nth(1).click().catch(() => {});
      await page.waitForTimeout(80);
      await tabs.nth(2).click().catch(() => {});
      await page.waitForTimeout(80);
      await tabs.nth(0).click().catch(() => {});
      await waitSettled(page, slowMs + 300);
      const selected = await tabs.nth(0).getAttribute('aria-selected').catch(() => null);
      if (selected !== null && selected !== 'true') {
        addFinding('warning', route, 'fast_switch_race', `expected first tab selected after fast-switch under ${slowMs}ms latency, got aria-selected=${selected}`);
      }
    }
  } finally {
    await page.unroute('**/api/v1/**');
  }
}

const browser = await chromium.launch({ executablePath: chromiumPath, headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });

  let currentRoute = '/login';
  page.on('pageerror', (err) => {
    addFinding('error', currentRoute, 'pageerror', String(err?.message || err));
  });
  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      const txt = msg.text();
      if (!txt.includes('favicon')) {
        addFinding('warning', currentRoute, 'console_error', txt.slice(0, 240));
      }
    }
  });
  page.on('response', (res) => {
    if (res.status() >= 500 && res.url().includes('/api/')) {
      addFinding('error', currentRoute, 'http_5xx', `${res.status()} ${res.url()}`);
    }
  });

  // Login to stp-ui-review
  await page.goto(`${baseUrl}/devices`, { waitUntil: 'networkidle' });
  await page.getByLabel('用户名').fill('ui-review-admin');
  await page.getByLabel('密码', { exact: true }).fill(creds.admin);
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await page.getByRole('heading', { name: '物理设备', exact: true }).waitFor({ timeout: 15000 });

  const routes = await discoverRoutes(page);
  for (const route of routes) {
    currentRoute = route;
    report.routesChecked.push(route);
    await page.goto(`${baseUrl}${route}`, { waitUntil: 'networkidle' }).catch(() => {});
    await waitSettled(page, 250);

    await checkLayout(page, route, { width: 1440, height: 900 });
    await checkLayout(page, route, { width: 1280, height: 800 });
    await probeSilentClicks(page, route);
    await probeRoundTripAndReload(page, route);
  }

  // Run slow-network fast-switch chaos pass on key interactive list routes
  for (const route of ['/execution/plan-runs', '/devices', '/orchestration/plans']) {
    currentRoute = `${route} (slow:${slowMs}ms)`;
    await probeSlowNetworkFastSwitch(page, route);
  }

  report.finishedAt = new Date().toISOString();
  const reportPath = path.join(outDir, 'ux_probe_report.json');
  fs.writeFileSync(reportPath, JSON.stringify(report, null, 2));

  console.log(
    JSON.stringify(
      {
        routesChecked: report.routesChecked.length,
        errors: report.errors.length,
        warnings: report.warnings.length,
        reportPath,
      },
      null,
      2,
    ),
  );
  if (report.errors.length > 0) {
    console.error('UX_CRAWLER_ERRORS:', JSON.stringify(report.errors, null, 2));
    process.exitCode = 1;
  }
} finally {
  await browser.close();
}
