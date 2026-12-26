// Exercise the actual JavaScript rendered by Flask, with a fake media element and HTTP server.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(0, 'utf8');

class Element {
    constructor(properties = {}) { Object.assign(this, properties); this.listeners = {}; this.style = {}; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    fire(name, event) { return this.listeners[name]?.(event); }
}

async function run() {
    const compatibilityTest = process.argv.includes('--compatible');
    const media = new Element({currentTime: 0, duration: NaN, readyState: 0, networkState: 3, paused: true});
    media.pause = () => { media.paused = true; media.fire('pause'); };
    media.load = () => { media.readyState = 0; media.currentTime = 0; media.fire('pause'); };
    const button = new Element();
    const status = new Element();
    const compatibleButton = new Element();
    const compatibilityStatus = new Element();
    const speed = new Element({value:'1', options: [{value:'1'}, {value:'1.25'}, {value:'1.5'}]});
    const document = new Element({
        querySelectorAll: () => [],
        getElementById: name => ({'video-player': media, 'completion-button': button, 'save-status': status,
            'playback-speed': speed, 'compatible-button': compatibilityTest ? compatibleButton : null,
            'compatibility-status': compatibilityStatus}[name] ?? null)
    });
    const navigations = [];
    const preferences = new Map([['offlineu-playback-speed', '1.25']]);
    const window = new Element({location: {assign: url => navigations.push(url)}, localStorage: {
        getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value)
    }});
    const calls = [];
    const preparationCalls = [];
    let completed = true, seconds = 45, failNext = false, holdNext = false, release;
    let interval;
    vm.runInNewContext(source, {
        document, window, console,
        setTimeout: () => {}, // allow the queue to settle before the navigation deadline
        setInterval: (callback, timeout) => { assert.equal(timeout, 15000); interval = callback; },
        fetch: async (url, options) => {
            if (compatibilityTest && url.endsWith('/api/compatible-video')) {
                const body = JSON.parse(options.body);
                assert.equal(body.lesson_path, 'Module 1/01 - Intro.mp4');
                preparationCalls.push(body);
                const data = body.retry ? {state:'ready', url:'/compatible/Intro.mp4'} : {state:'failed'};
                return {ok: body.retry, json: async () => data};
            }
            assert.equal(url, '/courses/Course%20A/api/progress');
            const body = JSON.parse(options.body);
            assert.equal(body.lesson_path, 'Module 1/01 - Intro.mp4');
            assert.equal(options.keepalive, true);
            calls.push(body);
            if (holdNext) { holdNext = false; await new Promise(resolve => { release = resolve; }); }
            if (failNext) { failNext = false; return {ok:false, status:500}; }
            if ('completed' in body) completed = body.completed;
            if ('progress_seconds' in body) seconds = body.progress_seconds;
            return {ok: true, json: async () => ({completed, progress_seconds: seconds})};
        }
    });
    const flush = () => new Promise(resolve => setImmediate(resolve));
    assert.equal(preparationCalls.length, 0, 'transient NETWORK_NO_SOURCE must not start conversion');
    assert.equal(media.playbackRate, 1.25, 'restores browser playback preference');
    speed.value = '1.5'; speed.fire('change');
    assert.equal(media.playbackRate, 1.5);
    assert.equal(preferences.get('offlineu-playback-speed'), '1.5');
    assert.equal(media.currentTime, 0, 'must wait for metadata');
    media.duration = process.argv.includes('--finished') ? 45.8 : 180; media.readyState = 1;
    media.fire('loadedmetadata');
    if (process.argv.includes('--finished')) {
        assert.equal(media.currentTime, 0, 'finished fractional-duration media should restart at zero');
        return;
    }
    assert.equal(media.currentTime, 45, 'restore persisted playback after metadata');
    media.fire('seeked'); await flush();
    assert.equal(calls.length, 0, 'restoring position does not overwrite progress');
    assert.match(button.textContent, /^Completed/);
    if (compatibilityTest) {
        media.paused = false; media.fire('play');
        media.currentTime = 62;
        media.fire('error'); await flush();
        assert.equal(preparationCalls.length, 1, 'native decode error starts preparation');
        assert.equal(preparationCalls[0].retry, false);
        assert.equal(compatibleButton.hidden, false);
        assert.match(compatibleButton.textContent, /Retry/);
        compatibleButton.fire('click'); await flush();
        assert.equal(preparationCalls[1].retry, true);
        assert.equal(media.src, '/compatible/Intro.mp4');
        assert.equal(seconds, 62, 'switching source saves previous position');
        media.readyState = 1; media.fire('loadedmetadata'); media.fire('seeked'); await flush();
        assert.equal(media.currentTime, 62, 'compatible source resumes at previous position');
        assert.equal(seconds, 62, 'loading compatible source does not save zero');
        assert.equal(completed, true, 'switching source does not change completion');
        return;
    }
    media.paused = false; media.fire('play');
    media.currentTime = 60; interval(); await flush();
    assert.equal(calls.at(-1).progress_seconds, 60);
    assert.equal('completed' in calls.at(-1), false, 'periodic save never uncompletes');
    media.currentTime = 20; media.fire('seeked'); await flush();
    assert.equal(seconds, 20, 'backward seeks persist');
    media.paused = true; media.currentTime = 23; media.fire('pause'); await flush();
    assert.equal(seconds, 23, 'pause saves current position');
    await button.fire('click');
    assert.equal(completed, false);
    assert.equal(seconds, 23, 'completion toggle preserves playback');
    failNext = true;
    await button.fire('click');
    assert.equal(completed, false);
    assert.equal(button.textContent, 'Mark as completed', 'failed request must not show false success');
    media.currentTime = 180; await media.fire('ended');
    assert.equal(completed, true);
    assert.equal(seconds, 180);
    // A failed save on pause retries even when media is paused.
    failNext = true;
    media.currentTime = 27; media.fire('pause'); await flush();
    assert.equal(seconds, 180);
    interval(); await flush();
    assert.equal(seconds, 27);
    // A pending autosave must not race the final save during ordinary navigation.
    holdNext = true;
    media.currentTime = 28; media.fire('seeked'); await flush();
    media.currentTime = 29;
    const next = document.fire('click', {button: 0, preventDefault() {},
        target: {closest: () => ({href: '/next'})}});
    await flush();
    assert.deepEqual(navigations, []);
    release(); await next;
    assert.equal(seconds, 29);
    assert.deepEqual(navigations, ['/next']);
    holdNext = true;
    media.currentTime = 30; media.fire('seeked'); await flush();
    media.currentTime = 31; window.fire('pagehide'); await flush();
    assert.equal(calls.at(-1).progress_seconds, 30, 'unload must not race an older in-flight save');
    release(); await flush();
    assert.equal(seconds, 31, 'navigation/unload saves final position in order');
}

run().catch(error => { console.error(error); process.exitCode = 1; });
