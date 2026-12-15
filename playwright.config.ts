import { defineConfig } from '@playwright/test';
import { randomBytes } from 'node:crypto';

const token = process.env.COLAB_TEST_TOKEN ??= randomBytes(24).toString('hex');
const baseURL = 'http://127.0.0.1:18764';
export default defineConfig({
  testDir: './ui-tests', workers: 1, timeout: 45000,
  use: {baseURL, extraHTTPHeaders: {Authorization: 'token ' + token}, screenshot: 'only-on-failure'},
  webServer: {
    command: '.venv/bin/python -m tests.lab', url: baseURL + '/api',
    env: {COLAB_TEST_TOKEN: token}, reuseExistingServer: false, stderr: 'pipe', timeout: 10000,
    gracefulShutdown: {signal: 'SIGTERM', timeout: 10000}
  }
});
