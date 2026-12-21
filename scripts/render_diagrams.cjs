const path = require('node:path');
const { pathToFileURL } = require('node:url');

const REPO_ROOT = path.resolve(__dirname, '..');
const DIAGRAMS_DIR = path.join(REPO_ROOT, 'docs', 'diagrams');
const ASSETS_DIR = path.join(REPO_ROOT, 'docs', 'assets');

const DIAGRAMS = [
  '01-harness-overview',
  '02-anti-polling-and-hooks',
  '03-runtime-and-build-pool',
];

const THEMES = ['light', 'dark'];

module.exports = async ({ page }) => {
  const fs = require('node:fs');
  fs.mkdirSync(ASSETS_DIR, { recursive: true });

  await page.setViewportSize({ width: 1520, height: 1000 });
  const browser = page.context().browser();
  const context = await browser.newContext({
    viewport: { width: 1520, height: 1000 },
    deviceScaleFactor: 2,
  });

  try {
    const hiResPage = await context.newPage();

    for (const name of DIAGRAMS) {
      const htmlPath = path.join(DIAGRAMS_DIR, `${name}.html`);
      const fileUrl = pathToFileURL(htmlPath).href;
      await hiResPage.goto(fileUrl, { waitUntil: 'load' });
      await hiResPage.evaluate(() => document.fonts.ready);

      for (const theme of THEMES) {
        await hiResPage.evaluate((t) => {
          document.documentElement.setAttribute('data-theme', t);
        }, theme);
        // Allow theme styles and SVG paints to flush cleanly
        await hiResPage.waitForTimeout(120);

        const root = hiResPage.locator('#canvas-root');
        await root.waitFor({ state: 'visible' });
        const dims = await hiResPage.evaluate(() => {
          const el = document.querySelector('#canvas-root');
          const r = el.getBoundingClientRect();
          return {
            width: Math.ceil(r.width + 64),
            height: Math.ceil(r.height + 64),
          };
        });
        await hiResPage.setViewportSize(dims);
        await hiResPage.waitForTimeout(80);

        const box = await root.boundingBox();
        if (!box) {
          throw new Error(`Missing #canvas-root bounding box for ${name} (${theme})`);
        }

        const outPath = path.join(ASSETS_DIR, `${name}-${theme}.png`);
        await hiResPage.screenshot({
          path: outPath,
          fullPage: true,
          clip: {
            x: Math.max(0, Math.floor(box.x - 16)),
            y: Math.max(0, Math.floor(box.y - 16)),
            width: Math.ceil(box.width + 32),
            height: Math.ceil(box.height + 32),
          },
        });
        console.log(`rendered: ${path.relative(REPO_ROOT, outPath)} (${Math.round(box.width)}x${Math.round(box.height)} @2x)`);
      }
    }
  } finally {
    await context.close();
  }
};
