export default async function run(page, ui) {
  await page.waitForTimeout(1000);
  const snap = await ui.snapshot();
  await page.screenshot({ path: '/tmp/s3dash.png', fullPage: true });
  return { snap: snap.slice(0, 1200) };
}
