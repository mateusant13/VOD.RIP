/** Instrument-only Playwright config: one worker, already-started spare-port
 *  servers, no webServer spawn.  PORT/UI_PORT select the API and Vite ports. */
import { defineConfig } from '@playwright/test';

const UI_PORT = process.env.UI_PORT || '5174';
process.env.UI_URL = `http://localhost:${UI_PORT}`;

export default defineConfig({
  testDir: './tests',
  timeout: 90_000,
  workers: 1,
  reporter: [['list']],
  use: {
    baseURL: `http://localhost:${UI_PORT}`,
    headless: true,
    screenshot: 'off',
    trace: 'off',
  },
  projects: [{
    name: 'chromium',
    use: {
      browserName: 'chromium',
      launchOptions: {
        executablePath: process.env.CHROME_PATH
          || 'C:/Users/Administrador/AppData/Local/ms-playwright/chromium-1243/chrome-win64/chrome.exe',
        args: ['--no-sandbox', '--disable-setuid-sandbox'],
      },
    },
  }],
});
