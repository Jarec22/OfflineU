// Real Chromium media and responsive layout checks against the disposable image.
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const base = process.env.OFFLINEU_SMOKE_URL;
assert(base, 'OFFLINEU_SMOKE_URL is required');

async function checkWidth(page) {
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1),
        `Horizontal overflow at ${page.url()}`);
}
async function waitForMedia(page) {
    await page.waitForFunction(() => {
        const video = document.querySelector('video');
        return video && video.readyState >= 1 && Number.isFinite(video.duration);
    });
}
function saveResponse(page, fields) {
    return page.waitForResponse(response => {
        if (!response.url().endsWith('/api/progress') || !response.ok()) return false;
        const data = response.request().postDataJSON();
        return Object.entries(fields).every(([key, value]) => data[key] === value);
    });
}
async function main() {
    const browser = await chromium.launch();
    try {
        const mobile = await browser.newContext({viewport: {width: 360, height: 800}, isMobile: true, hasTouch: true});
        const page = await mobile.newPage();
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        await page.goto(base);
        assert.equal(await page.locator('.course').count(), 2);
        await checkWidth(page);
        await page.getByRole('link', {name: 'Course A', exact: true}).click();
        await page.getByRole('button', {name: /Module 1/}).click();
        await page.getByRole('button', {name: /Day 1/}).click();
        await checkWidth(page);
        await page.getByRole('link', {name: /Intro/}).click();
        await waitForMedia(page);
        await checkWidth(page);
        const video = page.locator('video');
        await video.evaluate(async element => { element.muted = true; await element.play(); });
        await page.waitForFunction(() => document.querySelector('video').currentTime > 0.3);
        await video.evaluate(element => element.pause());
        const saved = saveResponse(page, {progress_seconds: 12});
        await video.evaluate(element => { element.currentTime = 12; });
        await saved;
        const completed = saveResponse(page, {completed: true});
        await page.getByRole('button', {name: 'Mark as completed'}).click();
        await completed;
        await page.getByRole('button', {name: /Mark incomplete/}).waitFor();
        await page.getByRole('link', {name: 'Next →'}).click();
        await page.getByText('Browser smoke notes', {exact: true}).waitFor();
        await checkWidth(page);
        await page.goBack();
        await waitForMedia(page);
        await page.waitForFunction(() => Math.abs(document.querySelector('video').currentTime - 12) < 0.5);
        await page.getByRole('link', {name: 'Next →'}).click();
        await page.getByText('Browser smoke notes', {exact: true}).waitFor();
        await page.getByRole('link', {name: '← Previous'}).click();
        await waitForMedia(page);
        await page.waitForFunction(() => Math.abs(document.querySelector('video').currentTime - 12) < 0.5);
        await page.getByRole('button', {name: /Mark incomplete/}).waitFor();
        await page.getByRole('link', {name: '← Back to Course'}).click();
        assert.match(await page.locator('#stats').innerText(), /1\/2/);
        await page.getByRole('link', {name: '← Course Library'}).click();
        await checkWidth(page);
        const cardA = page.locator('.course').filter({has: page.getByRole('link', {name:'Course A', exact:true})});
        assert.match(await cardA.innerText(), /1 \/ 2 lessons completed/);
        await cardA.getByRole('link', {name: 'Continue'}).click();
        await waitForMedia(page);
        await page.waitForFunction(() => Math.abs(document.querySelector('video').currentTime - 12) < 0.5);

        // Separate desktop tab with the same relative filename must have independent state.
        const desktop = await browser.newPage({viewport: {width: 1280, height: 800}});
        desktop.on('pageerror', error => errors.push(error.message));
        await desktop.goto(base);
        await desktop.getByRole('link', {name: 'Course B', exact: true}).click();
        await desktop.getByRole('button', {name: /Module 1/}).click();
        await desktop.getByRole('button', {name: /Day 1/}).click();
        await desktop.getByRole('link', {name: /Intro/}).click();
        await waitForMedia(desktop);
        assert.equal(await desktop.locator('video').evaluate(element => element.currentTime), 0);
        await desktop.getByRole('button', {name: 'Mark as completed'}).waitFor();
        await page.reload();
        await waitForMedia(page);
        await page.waitForFunction(() => Math.abs(document.querySelector('video').currentTime - 12) < 0.5);
        await page.getByRole('button', {name: /Mark incomplete/}).waitFor();
        assert.deepEqual(errors, []);
        console.log('Chromium smoke passed: playback, seek, resume, completion, navigation, course isolation, and mobile overflow.');
    } finally {
        await browser.close();
    }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
