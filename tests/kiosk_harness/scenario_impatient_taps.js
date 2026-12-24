// Impatient taps and unknown cards must not cut a story: an unknown card
// while PLAYING is ignored, screen taps before the first audio or between
// generated sentences do nothing, abandoning a generation stops the audio,
// and an AbortError from play() is an interruption, not a failure.
//
// Prints one JSON line with the kiosk state after each step.
const vm = require('vm');

// --- Give #story-audio a believable <audio> BEFORE script.js loads: the
// script registers its 'ended'/'error' listeners at load time. ---
const { getEl } = require('./dom.js');
const audio = getEl('story-audio');
audio.paused = true;
audio.ended = false;
audio.src = '';
audio.currentTime = 0;
audio.duration = 10;
audio.readyState = 4;

const listeners = new Map(); // type -> [{fn, once}]
let playCalls = 0;
let playImpl = null; // optional override: (el) => Promise

audio.addEventListener = (type, fn, opts) => {
  const list = listeners.get(type) || [];
  if (list.some((l) => l.fn === fn)) return; // never duplicate the same function
  list.push({ fn, once: !!(opts && opts.once) });
  listeners.set(type, list);
};
audio.removeEventListener = (type, fn) => {
  const list = listeners.get(type) || [];
  listeners.set(type, list.filter((l) => l.fn !== fn));
};
audio.play = () => {
  playCalls += 1;
  if (playImpl) return playImpl(audio);
  audio.paused = false;
  audio.ended = false;
  return Promise.resolve();
};
audio.pause = () => {
  audio.paused = true;
};

function fire(type) {
  const list = (listeners.get(type) || []).slice();
  for (const l of list) {
    if (l.once) audio.removeEventListener(type, l.fn);
    l.fn({ type });
  }
}

// Finish the sentence on air by hand: the real <audio> fires 'ended'.
function finishSentence() {
  audio.paused = true;
  audio.ended = true;
  fire('ended');
}

const { sandbox, calls } = require('./load.js');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const STORY_A = { id: 'story-a', nfc_uid: '04:AA:AA:AA', audio_file: 'audio.mp3', emoji: '🐻', led_color: '#ff0000' };
const STORY_B = { id: 'story-b', nfc_uid: '04:BB:BB:BB', audio_file: 'audio.mp3', emoji: '🐸', led_color: '#00ff00' };
const STORIES = { [STORY_A.nfc_uid]: STORY_A, [STORY_B.nfc_uid]: STORY_B };
// A distinct parameter uid per generation phase: dropping to IDLE restores
// the last generation's chips (D-09), and re-tapping the same uid would
// toggle the restored chip off instead of collecting a new one.
const PARAM_UIDS = ['23:C4:FB:01', '23:C4:FB:02', '23:C4:FB:03', '23:C4:FB:04', '23:C4:FB:05', '23:C4:FB:06', '23:C4:FB:07', '23:C4:FB:08'];
let paramUidIdx = 0;

// --- SSE simulation for /api/generate/story: the scenario pushes events. ---
const baseFetch = sandbox.fetch;
let genSignal = null;
let genPush = null;
sandbox.fetch = async (url, opts) => {
  const u = String(url);
  if (u.startsWith('/api/generate/story')) {
    calls.generation.push(opts ? JSON.parse(opts.body) : null);
    genSignal = opts && opts.signal;
    let waiting = null;
    const enc = new TextEncoder();
    genPush = (obj) => {
      if (!waiting) return;
      const w = waiting;
      waiting = null;
      w({ done: false, value: enc.encode('data: ' + JSON.stringify(obj) + '\n\n') });
    };
    return {
      ok: true,
      body: { getReader: () => ({ read: () => new Promise((resolve) => { waiting = resolve; }) }) },
    };
  }
  const m = u.match(/^\/api\/stories\/nfc\/(.+)$/);
  if (m) {
    calls.fetch.push({ url: u, method: 'GET' });
    const story = STORIES[decodeURIComponent(m[1])];
    return story ? { ok: true, json: async () => story } : { ok: false, json: async () => ({}) };
  }
  return baseFetch(url, opts);
};

const tap = async (p) => {
  try { await sandbox.handleNfcCardEvent({ data: JSON.stringify(p) }); } catch (_) { /* stub gaps */ }
};
const storyTap = (s) => tap({ uid: s.nfc_uid, card_type: 'story' });
const unknownTap = () => tap({ uid: '04:FF:FF:FF', card_type: 'unknown' });
const paramTap = () => tap({ uid: PARAM_UIDS[paramUidIdx++ % PARAM_UIDS.length], card_type: 'parameter', category: 'lugar', value: 'bosque', emoji: '🌳', label: 'bosque' });
const goTap = () => tap({ uid: '27:CB:B9:7A', card_type: 'go' });
const touch = () => sandbox.togglePause(); // a screen tap on the playback container

const snap = () => ({
  state: vm.runInContext('currentState', sandbox),
  story: vm.runInContext('currentStory && currentStory.id', sandbox),
  paused: vm.runInContext('isPaused', sandbox),
  audioPaused: audio.paused,
  src: audio.src,
});

async function startGeneration() {
  await paramTap();
  await sleep(200);
  await goTap();
  await sleep(300); // transitionTo(PLAYING) delay
}

(async () => {
  sandbox.window.aiEnabled = true;
  await sleep(60);
  const out = {};

  // a. Unknown card while a recorded story is playing: ignored entirely.
  await storyTap(STORY_A);
  await sleep(300);
  await unknownTap();
  await sleep(150);
  out.a = snap();

  // c. Unknown card in COLLECTING: clears the chips and returns to IDLE.
  sandbox.transitionTo('idle');
  await sleep(200);
  await paramTap();
  await sleep(200);
  await unknownTap();
  await sleep(200);
  out.c = { state: snap().state, chips: getEl('parameter-chips').children.length };

  // b. Unknown card while the AI is composing: ignored, request not aborted.
  await paramTap();
  await sleep(200);
  await goTap();
  await sleep(300);
  await unknownTap();
  await sleep(150);
  out.b = { state: snap().state, aborted: !!(genSignal && genSignal.aborted) };
  // Abandon this generation (interrupt-button style) before the next phase.
  sandbox.transitionTo('idle');
  await sleep(200);

  // d. Two taps before the first audio, the <audio> ended from a previous
  // story: no pause; then the first generated sentence arrives and sounds.
  audio.ended = true;
  audio.paused = true;
  await startGeneration();
  await touch();
  await touch();
  await sleep(50);
  out.d_taps = snap();
  genPush({ audio_ready: { index: 0, url: '/gen/seg0.mp3' } });
  await sleep(100);
  out.d_audio = snap();

  // e. Two taps between two sentences: no pause; the second arrives and
  // sounds; when everything is done -> THANKYOU.
  finishSentence();
  await sleep(50);
  await touch();
  await touch();
  await sleep(50);
  out.e_taps = snap();
  genPush({ audio_ready: { index: 1, url: '/gen/seg1.mp3' } });
  await sleep(100);
  out.e_second = snap();
  genPush({ audio_complete: {} });
  finishSentence();
  await sleep(250);
  out.e_end = snap();

  // f. A single tap between two sentences: no pause, the next sounds.
  sandbox.transitionTo('idle');
  await sleep(200);
  await startGeneration();
  genPush({ audio_ready: { index: 0, url: '/gen/f0.mp3' } });
  await sleep(100);
  finishSentence();
  await sleep(50);
  await touch();
  await sleep(50);
  out.f_tap = snap();
  genPush({ audio_ready: { index: 1, url: '/gen/f1.mp3' } });
  await sleep(100);
  out.f_next = snap();
  genPush({ audio_complete: {} });
  finishSentence();
  await sleep(250);
  sandbox.transitionTo('idle');
  await sleep(150);

  // g. Pause mid-sentence: another sentence arrives but does NOT sound; on
  // resume the same sentence continues, then the other one.
  await startGeneration();
  genPush({ audio_ready: { index: 0, url: '/gen/g0.mp3' } });
  await sleep(100);
  await touch(); // pause mid-sentence
  await sleep(50);
  out.g_paused = snap();
  genPush({ audio_ready: { index: 1, url: '/gen/g1.mp3' } });
  await sleep(100);
  out.g_queued = snap();
  await touch(); // resume
  await sleep(100);
  out.g_resumed = snap();
  finishSentence(); // g0 ends -> g1 starts
  await sleep(100);
  out.g_next = snap();
  genPush({ audio_complete: {} });
  finishSentence();
  await sleep(250);
  sandbox.transitionTo('idle');
  await sleep(150);

  // h. Generation fails with {"error": "X", "done": true} while a sentence
  // is on air: IDLE and the audio stopped.
  await startGeneration();
  genPush({ audio_ready: { index: 0, url: '/gen/h0.mp3' } });
  await sleep(100);
  genPush({ error: 'X', done: true });
  await sleep(250);
  out.h = snap();

  // i. Drop to IDLE mid-sentence: audio stopped; afterwards a recorded
  // story plays whole.
  await startGeneration();
  genPush({ audio_ready: { index: 0, url: '/gen/i0.mp3' } });
  await sleep(100);
  sandbox.transitionTo('idle'); // cancelGeneration() path
  await sleep(250);
  out.i_idle = snap();
  await storyTap(STORY_A);
  await sleep(300);
  out.i_story = snap();
  finishSentence(); // recorded story ends -> THANKYOU
  await sleep(250);
  out.i_end = snap();
  sandbox.transitionTo('idle');
  await sleep(150);

  // j. play() rejected with AbortError on a recorded story: NOT idle.
  // With another error: idle.
  playImpl = () => Promise.reject(Object.assign(new Error('interrupted'), { name: 'AbortError' }));
  await storyTap(STORY_A);
  await sleep(350);
  out.j_abort = snap();
  playImpl = () => Promise.reject(Object.assign(new Error('decode failure'), { name: 'MediaError' }));
  await storyTap(STORY_B);
  await sleep(350);
  out.j_error = snap();
  playImpl = null;

  // k. play() rejected with AbortError on a generated sentence: the queue
  // does not skip to the next one.
  await paramTap();
  await sleep(200);
  await goTap();
  await sleep(300);
  playCalls = 0;
  playImpl = () => Promise.reject(Object.assign(new Error('interrupted'), { name: 'AbortError' }));
  genPush({ audio_ready: { index: 0, url: '/gen/k0.mp3' } });
  await sleep(100); // _playNext -> play() rejects with AbortError
  genPush({ audio_ready: { index: 1, url: '/gen/k1.mp3' } });
  await sleep(100);
  out.k = { src: audio.src, playCalls }; // still k0, play() called once
  playImpl = null;
  finishSentence(); // the queue moves on to the pending sentence
  await sleep(100);
  out.k_next = { src: audio.src, audioPaused: audio.paused };
  genPush({ audio_complete: {} });
  finishSentence();
  await sleep(250);
  sandbox.transitionTo('idle');
  await sleep(150);

  // l. A recorded story pauses and resumes with its card, as today.
  await storyTap(STORY_A);
  await sleep(300);
  await storyTap(STORY_A); // retap -> pause
  await sleep(50);
  out.l_paused = snap();
  await storyTap(STORY_A); // retap -> resume
  await sleep(50);
  out.l_resumed = snap();

  // m. Something outside the kiosk pauses the audio (the speaker's own
  // button): a tap brings it back, on recorded and on generated stories.
  audio.paused = true;
  touch();
  out.m_recorded = snap();
  sandbox.transitionTo('idle');
  await sleep(200);
  await startGeneration();
  genPush({ audio_ready: { index: 0, url: '/gen/m0.mp3' } });
  await sleep(100);
  audio.paused = true;
  touch();
  out.m_generated = snap();

  // n. A sentence abandoned halfway must not come back when the child taps
  // while the next story is being composed.
  sandbox.transitionTo('idle');
  await sleep(200);
  await startGeneration();
  touch();
  out.n = snap();

  process.stdout.write(JSON.stringify(out) + '\n');
  process.exit(0);
})();
