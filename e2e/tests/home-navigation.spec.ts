import { expect, test, type Page } from '@playwright/test';

async function openWithHomeLink(page: Page, path: string) {
  const response = await page.goto(path);
  expect(response?.status()).toBe(200);

  const home = page.getByRole('link', { name: 'Home', exact: true });
  await expect(home).toHaveAttribute('href', '/');
  await expect(home).toBeInViewport({ ratio: 1 });
  const box = (await home.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(8);
  expect(box.x).toBeLessThanOrEqual(40);
  expect(box.y).toBeLessThanOrEqual(32);
  expect(box.height).toBeGreaterThanOrEqual(44);
  return home;
}

for (const width of [1280, 320]) {
  test.describe(`Home navigation at ${width}px`, () => {
    test.use({ viewport: { width, height: 800 }, isMobile: width === 320, hasTouch: width === 320 });

    for (const path of [
      '/',
      '/quiz/gallery/',
      '/quiz/analytics/',
      '/accounts/login/',
      '/accounts/inactive/',
      '/accounts/signup/',
      '/accounts/password/reset/',
      '/quiz/play/',
      '/quiz/play/host/',
      '/quiz/play/join/',
      '/quiz/play/rejoin/',
    ]) {
      test(`${path} offers a visible, keyboard-first Home link`, async ({ page }) => {
        const home = await openWithHomeLink(page, path);
        if (path === '/') {
          await expect(home).toHaveAttribute('aria-current', 'page');
          await expect(page.getByRole('link', { name: 'Sign Up' })).toBeInViewport({ ratio: 1 });
        }
        if (path === '/accounts/inactive/') {
          await expect(page.getByText('This account is inactive.')).toBeVisible();
          await expect(page.getByRole('link', { name: 'Sign In' })).toHaveAttribute('href', '/accounts/login/');
          await expect(page.getByRole('link', { name: 'Sign Up' })).toHaveAttribute('href', '/accounts/signup/');
        }
        if (path === '/quiz/analytics/') {
          const link = (await home.boundingBox())!;
          const heading = (await page.getByRole('heading', { name: 'Trivia Analytics' }).boundingBox())!;
          expect(link.y + link.height).toBeLessThanOrEqual(heading.y);
        }
        await page.keyboard.press('Tab');
        if (path === '/') {
          await expect(page.getByRole('link', { name: 'Skip to main content' })).toBeFocused();
          await page.keyboard.press('Tab');
        }
        await expect(home).toBeFocused();
        await expect(home).toHaveCSS('outline-style', 'solid');
        await expect(home).toHaveCSS('outline-width', '3px');
        if (path !== '/') {
          await page.keyboard.press('Enter');
          await expect(page).toHaveURL('/');
        }
      });
    }

    test('Home and Gallery are reachable by click or tap', async ({ page }) => {
      await page.goto('/');
      const gallery = page.getByRole('link', { name: 'Browse sample questions' });
      if (width === 320) await gallery.tap();
      else await gallery.click();
      await expect(page).toHaveURL('/quiz/gallery/');
      const home = page.getByRole('link', { name: 'Home', exact: true });
      if (width === 320) await home.tap();
      else await home.click();
      await expect(page).toHaveURL('/');
    });
  });
}

test('wide Home nav keeps its top-left gutter when scrolled', async ({ page }) => {
  await page.setViewportSize({ width: 1920, height: 900 });
  const home = await openWithHomeLink(page, '/');
  const before = (await home.boundingBox())!;
  expect(before.y).toBeGreaterThanOrEqual(8);

  await page.evaluate(() => window.scrollTo({ top: 600, behavior: 'instant' }));
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(0);
  await expect(page.getByRole('banner')).toHaveCSS('background-color', 'rgb(10, 14, 31)');
  await expect(home).toBeInViewport({ ratio: 1 });
  const after = (await home.boundingBox())!;
  expect(after.x).toBe(before.x);
  expect(after.y).toBe(before.y);
  await expect(page.getByRole('link', { name: 'Sign In' })).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('link', { name: 'Sign Up' })).toBeInViewport({ ratio: 1 });
});
