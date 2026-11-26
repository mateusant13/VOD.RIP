import { defineConfig } from '@playwright/test';

process.env.UI_URL = 'http://localhost:5173';
const CHROME = 'C:/Users/Administrador/AppData/Local/ms-playwright/chromium-1243/chrome-win64/chrome.exe';

export default defineConfig({
  testDir: 'C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/e2e/tests',
  testMatch: 'platform-badge.spec.ts',
  timeout: 90_000,
  expect: { timeout: 10_000 },
  outputDir: './trace-out',
  use: { baseURL: 'http://localhost:5173', headless: true, screenshot: 'only-on-failure', trace: 'on' },
  projects: [
    { name: 'chromium', use: { browserName: 'chromium', launchOptions: { executablePath: CHROME, args: ['--no-sandbox'] } } },
  ],
});
