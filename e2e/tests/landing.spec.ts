import { expect, test, type Locator } from '@playwright/test';

const links = [
  ['Join with a code', '/quiz/play/join/'],
  ['Host a game', '/quiz/play/host/'],
  ['Rejoin', '/quiz/play/rejoin/'],
  ['Browse sample questions', '/quiz/gallery/'],
  ['Explore the question gallery', '/quiz/gallery/'],
  ['Game results & analytics', '/quiz/analytics/'],
] as const;

async function expectHeroCrop(art: Locator, crop: 'desktop' | 'mobile') {
  await expect.poll(() => art.evaluate((img: HTMLImageElement) =>
    img.complete && img.naturalWidth > 0 && img.naturalHeight > 0 ? img.currentSrc : '',
  )).toMatch(new RegExp(`landing-overlook-${crop}[^/]*\\.webp$`));
}

test('the homepage offers the direct play, gallery, and analytics routes', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Trivia that clicks together.');
  for (const [name, path] of links) {
    await expect(page.getByRole('link', { name, exact: true })).toHaveAttribute('href', path);
  }
  const account = page.getByRole('navigation', { name: 'Account' });
  await expect(account.getByRole('link', { name: 'Sign In' })).toBeVisible();
  await expect(account.getByRole('link', { name: 'Sign Up' })).toBeVisible();
  await expect(account.getByRole('link', { name: 'My Games' })).toHaveCount(0);

  const art = page.locator('.hero-art img');
  const crop = (page.viewportSize()?.width ?? 0) >= 768 ? 'desktop' : 'mobile';
  await expectHeroCrop(art, crop);
});

test('the homepage fits at 320px and uses the small hero crop', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await page.goto('/');
  const art = page.locator('.hero-art img');
  await expectHeroCrop(art, 'mobile');
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
  await expect(page.getByRole('link', { name: 'Join with a code' })).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('link', { name: 'Browse sample questions' })).toBeInViewport({ ratio: 1 });
});

test('the hero switches crops when resizing across the tablet breakpoint', async ({ page }) => {
  await page.setViewportSize({ width: 767, height: 900 });
  await page.goto('/');
  const art = page.locator('.hero-art img');
  await expectHeroCrop(art, 'mobile');
  await page.setViewportSize({ width: 768, height: 900 });
  await expectHeroCrop(art, 'desktop');
  await page.setViewportSize({ width: 767, height: 900 });
  await expectHeroCrop(art, 'mobile');
});

test.describe('without JavaScript', () => {
  test.use({ javaScriptEnabled: false, reducedMotion: 'reduce' });

  test('the skip link, sample answer, and Join link work from the keyboard', async ({ page }) => {
    await page.goto('/');
    const skip = page.getByRole('link', { name: 'Skip to main content' });
    await page.keyboard.press('Tab');
    await expect(skip).toBeFocused();
    await expect(skip).toBeInViewport({ ratio: 1 });
    await expect(skip).toHaveCSS('outline-style', 'solid');
    await page.keyboard.press('Enter');
    await expect(page.getByRole('main')).toBeFocused();

    const join = page.getByRole('link', { name: 'Join with a code' });
    await page.keyboard.press('Tab');
    await expect(join).toBeFocused();
    for (const name of ['Host a game', 'Rejoin', 'Browse sample questions']) {
      await page.keyboard.press('Tab');
      await expect(page.getByRole('link', { name, exact: true })).toBeFocused();
    }
    await page.keyboard.press('Tab');
    const reveal = page.getByText('Reveal the answer', { exact: true });
    await expect(reveal).toBeFocused();
    await expect(reveal).toHaveCSS('outline-style', 'solid');
    const answer = page.getByText('Poison Ivy → Ivy League');
    await expect(answer).toBeHidden();
    await page.keyboard.press('Enter');
    await expect(answer).toBeVisible();
    await page.keyboard.press('Space');
    await expect(answer).toBeHidden();
    await page.keyboard.press('Tab');
    await expect(page.getByRole('link', { name: 'Explore the question gallery' })).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(page.getByRole('link', { name: 'Game results & analytics' })).toBeFocused();
    await join.focus();
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/\/quiz\/play\/join\/$/);
  });
});
