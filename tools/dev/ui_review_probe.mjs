#!/usr/bin/env node
/**
 * Reusable Playwright UI probe for stp-ui-review (http://stp-ui-review.localhost:15179).
 *
 * Verifies:
 *   1. Zero horizontal overflow (`docOverflow === 0`) at both 1440x900 and 1280x800.
 *   2. Same-row primary filter controls (FilterSearchInput / SearchableSelect) keep aligned heights.
 *   3. Round-trip quick-view switching on /devices (`全部视角 -> 需关注 -> 全部视角`).
 *   4. ThemeToggle live switching & optional multi-theme × light/dark matrix sweep.
 *   5. Captures screenshots of /, /hosts, /devices, and /plan-runs.
 *
 * Usage:
 *   node tools/dev/ui_review_probe.mjs [--out-dir /tmp/ui-review-probe]
 *   node tools/dev/ui_review_probe.mjs --themes all --modes light,dark --out-dir /tmp/ui-review-themes
 *   node tools/dev/ui_review_probe.mjs --themes precision,cockpit --modes light
 */
import { createRequire } from 'node:module';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);
const playwrightPath = process.env.PLAYWRIGHT_CORE_PATH
  || '/home/debian13/.npm/_npx/e41f203b7505f1fb/node_modules/playwright-core';
const chromiumPath = process.env.CHROMIUM_PATH
  || '/home/debian13/.cache/ms-playwright/chromium-1237/chrome-linux64/chrome';

const ALL_THEMES = ['precision', 'cockpit', 'studio', 'obsidian'];
const ALL_MODES = ['light', 'dark'];

function getFlagValue(flag) {
  const idx = process.argv.indexOf(flag);
  return idx >= 0 && process.argv[idx + 1] ? process.argv[idx + 1] : null;
}

function parseListFlag(raw, allowed, fallback) {
  if (!raw) return fallback;
  if (raw.trim().toLowerCase() === 'all') return [...allowed];
  const items = raw
    .split(',')
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  const invalid = items.filter((item) => !allowed.includes(item));
  if (invalid.length > 0) {
    throw new Error(`Unsupported value(s): ${invalid.join(', ')} (allowed: ${allowed.join(', ')})`);
  }
  return items.length > 0 ? items : fallback;
}

const outDir = getFlagValue('--out-dir') || '/tmp/ui-review-probe';
const themes = parseListFlag(getFlagValue('--themes'), ALL_THEMES, ['precision']);
const modes = parseListFlag(getFlagValue('--modes'), ALL_MODES, ['light']);
const isMatrixRun = themes.length > 1 || modes.length > 1;

fs.mkdirSync(outDir, { recursive: true });

const baseUrl = process.env.UI_REVIEW_BASE_URL || 'http://stp-ui-review.localhost:15179';
const credsPath = path.join(os.homedir(), '.local/state/stp-ui-review/stack/credentials.json');
const creds = JSON.parse(fs.readFileSync(credsPath, 'utf8'));

const { chromium } = require(playwrightPath);
const browser = await chromium.launch({ executablePath: chromiumPath, headless: true });

try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });

  await page.goto(`${baseUrl}/devices`, { waitUntil: 'networkidle' });
  await page.getByLabel('用户名').fill('ui-review-admin');
  await page.getByLabel('密码', { exact: true }).fill(creds.admin);
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await page.getByRole('heading', { name: '物理设备', exact: true }).waitFor({ timeout: 15000 });

  const routes = [
    ...(isMatrixRun
      ? [{ name: 'dashboard', path: '/', waitText: '运行概览', controlSelectors: [] }]
      : []),
    { name: 'hosts', path: '/hosts', waitText: '主机集群', controlSelectors: ['[data-testid="host-health-filter"]'] },
    {
      name: 'devices',
      path: '/devices',
      waitText: '物理设备',
      controlSelectors: [
        '#device-search',
        '[data-testid="device-project-filter"]',
        '[data-testid="device-host-filter"]',
        '[data-testid="device-model-filter"]',
        '[data-testid="device-product-filter"]',
        '[data-testid="device-version-filter"]',
      ],
    },
    { name: 'plan_runs', path: '/plan-runs', waitText: '执行记录', controlSelectors: ['[data-testid="plan-run-project-filter"]'] },
  ];

  const failures = [];
  const viewports = [
    { width: 1440, height: 900 },
    { width: 1280, height: 800 },
  ];

  async function applyAppearance(themePreset, mode) {
    await page.evaluate(
      ({ preset, m }) => {
        localStorage.setItem('stp.themePreset', preset);
        localStorage.setItem('stp.theme', m);
        document.documentElement.dataset.uiTheme = preset;
        document.documentElement.classList.toggle('dark', m === 'dark');
        document.documentElement.style.colorScheme = m;
      },
      { preset: themePreset, m: mode },
    );
  }

  for (const themePreset of themes) {
    for (const mode of modes) {
      await applyAppearance(themePreset, mode);
      const comboTag = `${themePreset}/${mode}`;

      for (const vp of viewports) {
        await page.setViewportSize(vp);
        for (const r of routes) {
          await page.goto(`${baseUrl}${r.path}`, { waitUntil: 'networkidle' });
          await page.waitForSelector(`text=${r.waitText}`);
          await page.waitForTimeout(250);

          const metrics = await page.evaluate((selectors) => {
            const overflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
            const heights = selectors
              .map((sel) => {
                const el = document.querySelector(sel);
                return el ? { sel, height: Math.round(el.getBoundingClientRect().height) } : null;
              })
              .filter(Boolean);
            return {
              overflow,
              heights,
              activeTheme: document.documentElement.dataset.uiTheme || '',
              isDark: document.documentElement.classList.contains('dark'),
            };
          }, r.controlSelectors);

          if (metrics.activeTheme !== themePreset || metrics.isDark !== (mode === 'dark')) {
            failures.push(
              `${comboTag} ${r.name}@${vp.width}x${vp.height}: appearance mismatch (theme=${metrics.activeTheme}, dark=${metrics.isDark})`,
            );
          }
          if (metrics.overflow > 0) {
            failures.push(`${comboTag} ${r.name}@${vp.width}x${vp.height}: docOverflow=${metrics.overflow}`);
          }
          if (metrics.heights.length > 1) {
            const hs = metrics.heights.map((h) => h.height);
            const delta = Math.max(...hs) - Math.min(...hs);
            if (delta > 2) {
              failures.push(
                `${comboTag} ${r.name}@${vp.width}x${vp.height}: control height mismatch ${JSON.stringify(metrics.heights)}`,
              );
            }
          }
          if (vp.width === 1440) {
            const filename = isMatrixRun
              ? `${themePreset}_${mode}_${r.name}_1440.png`
              : `${r.name}_1440.png`;
            await page.screenshot({ path: path.join(outDir, filename) });
          }
        }
      }
    }
  }

  // Verify live ThemeToggle menu interaction on /devices (precision -> cockpit -> precision)
  await applyAppearance('precision', 'light');
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`${baseUrl}/devices`, { waitUntil: 'networkidle' });
  const toggleBtn = page.getByTestId('theme-toggle-trigger');
  if (await toggleBtn.count()) {
    await toggleBtn.click();
    await page.getByTestId('theme-preset-cockpit').click();
    const switchedTheme = await page.evaluate(() => document.documentElement.dataset.uiTheme);
    if (switchedTheme !== 'cockpit') {
      failures.push(`ThemeToggle live switch failed: expected cockpit, got ${switchedTheme}`);
    }
    await toggleBtn.click();
    await page.getByTestId('theme-preset-precision').click();
  }

  // Round-trip quick-view check on /devices
  await page.getByRole('tab', { name: /需关注/ }).click();
  await page.getByRole('tab', { name: /全部视角/ }).click();
  const allSelected = await page.getByRole('tab', { name: /全部视角/ }).getAttribute('aria-selected');
  if (allSelected !== 'true') {
    failures.push(`devices round-trip failed: 全部视角 aria-selected=${allSelected}`);
  }

  if (failures.length > 0) {
    console.error('UI_REVIEW_PROBE_FAILED:', JSON.stringify(failures, null, 2));
    process.exitCode = 1;
  } else {
    console.log(
      'UI_REVIEW_PROBE_OK:',
      JSON.stringify({ outDir, themes, modes, viewports: ['1440x900', '1280x800'] }),
    );
  }
} finally {
  await browser.close();
}
