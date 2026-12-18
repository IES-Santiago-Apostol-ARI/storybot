// State machine
const STATES = {
    IDLE: 'idle',
    COLLECTING: 'collecting',
    PLAYING: 'playing',
    THANKYOU: 'thankyou'
};

let currentState = STATES.IDLE;
let stories = [];
let currentStory = null;
let nfcEventSource = null;
let progressAnimationId = null;
let isPaused = false;
let collectingParams = []; // Parameter chips displayed during collection
let lastGenerationParams = []; // Preserved params for D-09 chip preservation + collage
const audioElement = document.getElementById('story-audio');

window.aiEnabled = false; // KSK-01 / D-04: fail-closed initial value

// KSK-01 / D-01: fetch /api/capabilities with 1500ms timeout, fail-closed on failure.
// Returns true on a clean 2xx response (window.aiEnabled is authoritative after that),
// false on any network/timeout/non-2xx failure so the caller can retry.
async function fetchCapabilitiesOnce() {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 1500);
    try {
        const response = await fetch('/api/capabilities', { signal: controller.signal });
        if (!response.ok) throw new Error('non-2xx');
        const data = await response.json();
        window.aiEnabled = data.ai_enabled === true;
        return true;
    } catch (err) {
        window.aiEnabled = false;
        console.warn('Capability fetch failed; running in non-AI mode:', err && err.message);
        return false;
    } finally {
        clearTimeout(timeoutId);
    }
}

// Self-heal the boot race: on a keyboard-less kiosk the page never reloads, so a single
// fail-closed fetch (D-02) would wedge window.aiEnabled=false forever if the request lost
// the race against backend startup. A clean 2xx is authoritative and stops retrying (a
// genuine non-AI device legitimately reports ai_enabled=false); only network/timeout/
// non-2xx failures keep retrying with backoff.
async function fetchCapabilities() {
    if (await fetchCapabilitiesOnce()) return;
    let delay = 2000;
    const maxDelay = 30000;
    const retry = async () => {
        if (await fetchCapabilitiesOnce()) return;
        delay = Math.min(delay * 2, maxDelay);
        setTimeout(retry, delay);
    };
    setTimeout(retry, delay);
}

// UI Sound system
let uiAudioContext = null;
const soundBuffers = {};
const UI_SOUND_VOLUME = 0.3; // Keep sounds quiet

// Phase 16 D-04: pre-rendered bridge clips. Names match files preloaded below.
const BRIDGE_SOUND_NAMES = ['bridge_00', 'bridge_01', 'bridge_02', 'bridge_03', 'bridge_04'];

// Phase 16 D-06: buffered cover URL for THANKYOU swap. Reset per generation.
let bufferedCoverUrl = null;

/**
 * Initialize UI audio context and preload sounds
 * Must be called after user gesture due to autoplay policy
 */
async function initUISounds() {
    if (uiAudioContext) return; // Already initialized

    try {
        uiAudioContext = new (window.AudioContext || window.webkitAudioContext)();

        // Resume if suspended (browser autoplay policy)
        if (uiAudioContext.state === 'suspended') {
            await uiAudioContext.resume();
        }

        // Preload sound files
        await Promise.all([
            loadSound('tap', '/children/assets/tap.mp3'),
            loadSound('chime', '/children/assets/chime.mp3'),
            // Phase 16 D-04: bridge clips for 3s threshold audio (D-02)
            loadSound('bridge_00', '/children/assets/bridge/00.wav').catch(() => null),
            loadSound('bridge_01', '/children/assets/bridge/01.wav').catch(() => null),
            loadSound('bridge_02', '/children/assets/bridge/02.wav').catch(() => null),
            loadSound('bridge_03', '/children/assets/bridge/03.wav').catch(() => null),
            loadSound('bridge_04', '/children/assets/bridge/04.wav').catch(() => null),
        ]);

        console.log('UI sounds initialized');
    } catch (err) {
        console.warn('UI sound initialization failed:', err);
    }
}

/**
 * Load a sound file into the buffer
 */
async function loadSound(name, url) {
    try {
        const response = await fetch(url);
        if (!response.ok) throw new Error(`Failed to fetch ${url}`);
        const arrayBuffer = await response.arrayBuffer();
        soundBuffers[name] = await uiAudioContext.decodeAudioData(arrayBuffer);
    } catch (err) {
        console.warn(`Failed to load sound ${name}:`, err);
    }
}

/**
 * Play a UI sound effect
 * @param {string} name - Sound name ('tap' or 'chime')
 * @param {number} volume - Volume multiplier (0-1), defaults to UI_SOUND_VOLUME
 */
function playUISound(name, volume = UI_SOUND_VOLUME) {
    if (!uiAudioContext || !soundBuffers[name]) return;

    try {
        // Resume context if suspended
        if (uiAudioContext.state === 'suspended') {
            uiAudioContext.resume();
        }

        const source = uiAudioContext.createBufferSource();
        const gainNode = uiAudioContext.createGain();

        source.buffer = soundBuffers[name];
        gainNode.gain.value = volume;

        source.connect(gainNode);
        gainNode.connect(uiAudioContext.destination);
        source.start(0);
    } catch (err) {
        console.warn(`Failed to play sound ${name}:`, err);
    }
}

/**
 * Play a bridge audio clip at full volume. Returns the AudioBufferSourceNode
 * so the caller can .stop(0) it when narration arrives (D-03).
 * @param {string} name - Sound name (e.g. 'bridge_00')
 * @returns {AudioBufferSourceNode|null}
 */
function playBridgeSound(name) {
    if (!uiAudioContext || !soundBuffers[name]) return null;
    try {
        if (uiAudioContext.state === 'suspended') {
            uiAudioContext.resume();
        }
        const source = uiAudioContext.createBufferSource();
        const gainNode = uiAudioContext.createGain();
        source.buffer = soundBuffers[name];
        gainNode.gain.value = 1.0;
        source.connect(gainNode);
        gainNode.connect(uiAudioContext.destination);
        source.start(0);
        return source;
    } catch (err) {
        console.warn('Failed to play bridge sound', name, err);
        return null;
    }
}

function transitionTo(newState, story = null) {
    const previousState = currentState;
    currentState = newState;
    currentStory = story;

    // Get all pages
    const pages = document.querySelectorAll('.page');

    // First, set turning-out on current visible page
    pages.forEach(page => {
        if (page.classList.contains('page-visible')) {
            page.classList.remove('page-visible');
            page.classList.add('page-turning-out');
        }
    });

    // After a brief delay, hide the turned page and show new one
    setTimeout(() => {
        // Hide all screens first
        document.querySelectorAll('[data-screen]').forEach(screen => {
            screen.classList.add('hidden');
        });

        pages.forEach(page => {
            page.classList.remove('page-turning-out', 'page-visible');
            page.classList.add('page-hidden');
        });

        // COLLECTING reuses the idle page/screen (parameter-display lives there)
        const pageKey = newState === STATES.COLLECTING ? STATES.IDLE : newState;
        const screenKey = pageKey;

        // Show the new page
        const newPage = document.querySelector(`[data-page="${pageKey}"]`);
        if (newPage) {
            newPage.classList.remove('page-hidden');
            newPage.classList.add('page-visible');
        }

        // Show the target screen (remove hidden class)
        const targetScreen = document.querySelector(`[data-screen="${screenKey}"]`);
        if (targetScreen) {
            targetScreen.classList.remove('hidden');
        }

        // Add playing class to screen-playing when in PLAYING state
        if (newState === STATES.PLAYING) {
            const playingScreen = document.querySelector('.screen-playing');
            if (playingScreen) {
                playingScreen.classList.add('playing');
            }
        } else {
            const playingScreen = document.querySelector('.screen-playing');
            if (playingScreen) {
                playingScreen.classList.remove('playing');
            }
        }

        // State-specific logic
        switch (newState) {
            case STATES.COLLECTING:
                signalLEDState('idle');
                stopProgressTracking();
                break;
            case STATES.IDLE:
                // Back at idle nothing can still be generating: release the
                // in-flight generation so the GO card keeps working. Any path
                // that drops to idle mid-generation (audio failure, a
                // pre-recorded story, the interrupt button) used to strand
                // _generationActive=true and kill the GO card for good.
                cancelGeneration();

                // Phase 16 D-06: reset cover buffer for next generation.
                bufferedCoverUrl = null;

                // Phase 16 D-09: preserve parameter chips after generated story.
                if (lastGenerationParams.length > 0) {
                    collectingParams = [...lastGenerationParams];
                    lastGenerationParams = [];
                    renderParameterChips();
                    document.getElementById('parameter-display').classList.add('visible');
                } else {
                    clearParameterDisplay();
                }

                // Reset pause state
                isPaused = false;
                document.querySelector('.pause-overlay')?.classList.add('hidden');
                document.querySelector('.pause-overlay')?.classList.remove('visible', 'resuming');
                document.querySelector('.screen-playing')?.classList.remove('paused');

                signalLEDState('idle');
                stopProgressTracking();
                break;
            case STATES.PLAYING:
                signalLEDState('playback', {
                    nfc_uid: story?.nfc_uid ?? null,
                    story_id: story?.id ?? null,
                });
                showPlaybackScreen(story);
                if (!story.generated) playAudio(story);
                startProgressTracking();
                break;
            case STATES.THANKYOU:
                // Reset pause state
                isPaused = false;
                document.querySelector('.pause-overlay')?.classList.add('hidden');
                document.querySelector('.pause-overlay')?.classList.remove('visible', 'resuming');
                document.querySelector('.screen-playing')?.classList.remove('paused');

                // Phase 16 D-06: apply buffered cover swap at THANKYOU transition.
                if (bufferedCoverUrl) {
                    applyCoverSwap(bufferedCoverUrl);
                }

                signalLEDState('ended', { story_id: currentStory?.id ?? null });
                stopProgressTracking();
                // A story card tapped on this screen starts a new story; don't
                // yank it back to idle when the timer fires.
                setTimeout(() => {
                    if (currentState === STATES.THANKYOU) transitionTo(STATES.IDLE);
                }, 4000);
                break;
        }
    }, 100); // Small delay for the page-turning-out animation to start
}

// Story grid rendering
let lastStoriesJson = null;
async function loadStories() {
    try {
        const response = await fetch('/api/stories');
        const data = await response.json();
        // Polled while idle: skip the re-render (and its animations) when nothing changed.
        const json = JSON.stringify(data.stories);
        if (json === lastStoriesJson) return;
        lastStoriesJson = json;
        stories = data.stories;
        renderStoryGrid();
    } catch (err) {
        console.error('Failed to load stories:', err);
    }
}

// Scale story cards to fill the free grid space: few stories = big
// emojis, many = the original size (scale 1 is the floor). Flex-wrap
// packs whole rows, so pick the largest scale whose wrapped rows fit
// the grid both horizontally and vertically (1024x600 kiosk display).
function updateCardScale(grid) {
    const MAX_SCALE = 2.5;
    const CARD = 140;      // largest card variant at scale 1
    const GAP = 24;        // --space-lg at scale 1 (scales with the cards)
    const PADDING = 64;    // grid padding (--space-xl) on both sides
    const ROW_OFFSET = 16; // worst-case organic margin-top per row
    const count = Math.max(stories.length, 1);
    const availW = (grid.clientWidth || window.innerWidth) - PADDING;
    const availH = (grid.clientHeight || window.innerHeight) - PADDING;
    let best = 0;
    for (let cols = 1; cols <= count; cols++) {
        const rows = Math.ceil(count / cols);
        const scaleW = availW / (cols * CARD + (cols - 1) * GAP);
        const scaleH = (availH - rows * ROW_OFFSET) / (rows * CARD + (rows - 1) * GAP);
        best = Math.max(best, Math.min(scaleW, scaleH));
    }
    const scale = Math.min(Math.max(best, 1), MAX_SCALE);
    grid.style.setProperty('--card-scale', scale.toFixed(3));
}

window.addEventListener('resize', () => {
    const grid = document.querySelector('.story-grid');
    if (grid && stories.length > 0) updateCardScale(grid);
});

function renderStoryGrid() {
    const grid = document.querySelector('.story-grid');
    const emptyState = document.getElementById('empty-state');

    grid.innerHTML = '';

    if (stories.length === 0) {
        // Show empty state, hide grid
        if (emptyState) emptyState.classList.remove('hidden');
        grid.style.display = 'none';
        return;
    }

    // Hide empty state, show grid
    if (emptyState) emptyState.classList.add('hidden');
    grid.style.display = ''; // Reset to CSS default (flex)
    updateCardScale(grid);

    stories.forEach((story, index) => {
        const card = document.createElement('div');
        card.className = 'story-card';
        card.style.backgroundColor = story.led_color + '40'; // 25% opacity
        card.style.setProperty('--card-index', index); // For staggered animation
        card.setAttribute('aria-label', story.title);
        card.textContent = story.emoji;
        card.onclick = () => playStory(story);
        grid.appendChild(card);
    });
}

function playStory(story) {
    // A pre-recorded story cancels any parameter collection in progress: its
    // chips don't apply to it, and COLLECTING would otherwise make the guard
    // below swallow the tap and leave the kiosk stuck.
    if (currentState === STATES.COLLECTING) {
        lastGenerationParams = [];
        transitionTo(STATES.IDLE);
    }

    // A new story replaces the one on screen, paused or not: a 3-year-old
    // reads a silently ignored card as a broken robot. Dropping to IDLE also
    // cancels a generated story's stream and resets the pause overlay.
    if (currentState === STATES.PLAYING || currentState === STATES.THANKYOU) {
        audioElement.pause();
        cancelPendingPlayback(); // Cancel any pending playback from previous story
        lastGenerationParams = [];
        transitionTo(STATES.IDLE);
    }

    if (currentState !== STATES.IDLE) return;

    // Chips preserved after a generated story (D-09) don't survive a
    // pre-recorded one either.
    clearParameterDisplay();

    // Immediately mark as playing to prevent duplicate NFC events
    currentState = STATES.PLAYING;

    // Play tap sound immediately for feedback
    playUISound('tap');

    // Ensure audio is unlocked before playing
    unlockAudio();

    // Add a small delay to ensure audio context is ready
    setTimeout(() => {
        transitionTo(STATES.PLAYING, story);
    }, 100);
}

// Parameter display functions
function renderParameterChips() {
    const container = document.getElementById('parameter-chips');
    container.innerHTML = '';
    collectingParams.forEach((param, i) => {
        const chip = document.createElement('span');
        chip.className = 'parameter-chip';
        chip.textContent = `${param.emoji} ${param.label}`;
        chip.style.animationDelay = `${i * 50}ms`;
        container.appendChild(chip);
    });
}

function clearParameterDisplay() {
    collectingParams = [];
    const display = document.getElementById('parameter-display');
    if (display) {
        display.classList.remove('visible');
    }
    const container = document.getElementById('parameter-chips');
    if (container) {
        container.innerHTML = '';
    }
}

function showThinkingOverlay() {
    const overlay = document.getElementById('thinking-overlay');
    if (overlay) {
        overlay.classList.add('visible');
        setTimeout(() => {
            overlay.classList.remove('visible');
            if (currentState === STATES.COLLECTING) {
                transitionTo(STATES.IDLE);
            }
        }, 2000);
    }
}

// Phase 16 D-06: replace the placeholder (chip-collage / cover-emoji) with the real cover URL.
function applyCoverSwap(url) {
    if (!url) return;
    const img = document.querySelector('.cover-image');
    const emoji = document.querySelector('.cover-emoji');
    const collage = document.getElementById('cover-chip-collage');
    if (img) {
        img.src = url;
        img.style.display = '';
    }
    if (emoji) emoji.style.display = 'none';
    if (collage) collage.hidden = true;
}

// Playback functions
function showPlaybackScreen(story) {
    const container = document.querySelector('[data-screen="playing"]');
    container.style.setProperty('--story-color', story.led_color);

    const cover = container.querySelector('.cover-image');
    const emoji = container.querySelector('.cover-emoji');
    const collage = document.getElementById('cover-chip-collage');

    if (story.cover_image) {
        cover.src = `/static/stories/${story.id}/${story.cover_image}`;
        cover.style.display = 'block';
        emoji.style.display = 'none';
        if (collage) collage.hidden = true;
    } else if (story && story.generated && !bufferedCoverUrl) {
        // Phase 16 D-07: chip-collage placeholder for generated stories before cover_ready.
        cover.style.display = 'none';
        emoji.style.display = 'none';
        if (collage) {
            collage.innerHTML = '';
            const params = lastGenerationParams.length > 0 ? lastGenerationParams : collectingParams;
            for (const p of (params || [])) {
                const chip = document.createElement('span');
                chip.className = 'parameter-chip';
                chip.textContent = (p && (p.label || p.value)) || '';
                collage.appendChild(chip);
            }
            collage.hidden = false;
        }
    } else {
        cover.style.display = 'none';
        emoji.style.display = 'block';
        emoji.textContent = story.emoji;
        if (collage) collage.hidden = true;
    }
}

// Audio element with Bluetooth wakeup compensation
let audioPreloadTimeout = null;
let audioCanplayListener = null;
let wakeupAudioElement = null;
let currentPlaybackToken = 0; // Token to track the current playback request
const BLUETOOTH_WAKEUP_DELAY_MS = 4000; // 4 seconds for BT speaker wakeup
const WAKEUP_TONE_URL = '/children/assets/chime.mp3'; // Short tone to wake up BT speaker

function cancelPendingPlayback() {
    // Cancel any pending timeout
    if (audioPreloadTimeout) {
        clearTimeout(audioPreloadTimeout);
        audioPreloadTimeout = null;
    }
    
    // Remove any pending canplaythrough listener
    if (audioCanplayListener) {
        audioElement.removeEventListener('canplaythrough', audioCanplayListener);
        audioCanplayListener = null;
    }
    
    // Stop any wakeup tone
    if (wakeupAudioElement) {
        wakeupAudioElement.pause();
        wakeupAudioElement.src = '';
        wakeupAudioElement = null;
    }
}

function playAudio(story) {
    // Increment token to cancel any previous playback request
    currentPlaybackToken++;
    const myToken = currentPlaybackToken;
    
    const audioPath = `/static/stories/${story.id}/${story.audio_file}`;
    console.log('Playing audio:', audioPath);
    console.log('Audio element:', audioElement);
    console.log('Audio src before:', audioElement.src);

    // Cancel any pending playback from previous request
    cancelPendingPlayback();

    // Reset audio element
    audioElement.currentTime = 0;
    audioElement.src = audioPath;

    console.log('Audio src after:', audioElement.src);
    console.log('Audio readyState:', audioElement.readyState);

    // Start Bluetooth wakeup tone immediately to wake up the speaker
    // This sends actual audio samples to the speaker, triggering its wake-up
    wakeupAudioElement = new Audio(WAKEUP_TONE_URL);
    wakeupAudioElement.volume = 0.0; // Silent, but sends audio stream to wake BT
    wakeupAudioElement.loop = true; // Loop during the wait period
    
    const startWakeupTone = () => {
        const playPromise = wakeupAudioElement.play();
        if (playPromise !== undefined) {
            playPromise.catch(err => {
                console.warn('Wakeup tone play failed (may be autoplay blocked):', err);
                // Continue anyway - the audio element will still be created
            });
        }
    };

    // Preload audio and wait for Bluetooth speaker to wake up
    // The Bluetooth speaker needs 3-4 seconds to "wake up" before it can
    // play audio properly. We start a wakeup tone immediately and wait
    // for both audio readiness and Bluetooth wakeup.
    
    const startPlayback = () => {
        // Check if this playback request is still valid
        if (myToken !== currentPlaybackToken) {
            console.log('Playback request cancelled (token mismatch)');
            return;
        }
        
        // Stop the wakeup tone before starting actual playback
        if (wakeupAudioElement) {
            wakeupAudioElement.pause();
            wakeupAudioElement.src = '';
            wakeupAudioElement = null;
        }
        
        // Check if paused before starting
        if (isPaused) {
            console.log('Playback cancelled: paused state');
            return;
        }
        
        // Try to play with better error handling
        const playPromise = audioElement.play();

        if (playPromise !== undefined) {
            playPromise.then(() => {
                // Check token again after play() succeeds
                if (myToken !== currentPlaybackToken) {
                    console.log('Playback completed but request was cancelled');
                    audioElement.pause();
                    return;
                }
                console.log('Audio playback started successfully');
            }).catch(err => {
                console.error('Playback failed:', err);
                console.error('Error name:', err.name);
                console.error('Error message:', err.message);

                // If it's a permission error, the user needs to interact first
                if (err.name === 'NotAllowedError') {
                    console.error('Autoplay prevented - user interaction required');
                }

                transitionTo(STATES.IDLE);
            });
        }
    };

    // Start wakeup tone immediately (sends audio samples to wake BT speaker)
    startWakeupTone();

    // Check if audio is already loaded enough to play
    if (audioElement.readyState >= 3) {
        // Audio is ready, but we still need to wait for Bluetooth wakeup
        console.log('Audio ready, waiting for Bluetooth speaker wakeup...');
        audioPreloadTimeout = setTimeout(startPlayback, BLUETOOTH_WAKEUP_DELAY_MS);
    } else {
        // Wait for audio to be ready, then add Bluetooth wakeup delay
        audioCanplayListener = () => {
            console.log('Audio canplaythrough, waiting for Bluetooth wakeup...');
            audioPreloadTimeout = setTimeout(startPlayback, BLUETOOTH_WAKEUP_DELAY_MS);
            audioElement.removeEventListener('canplaythrough', audioCanplayListener);
            audioCanplayListener = null;
        };
        audioElement.addEventListener('canplaythrough', audioCanplayListener, { once: true });
    }
}

// Audio ended event handler
function handleAudioEnded() {
    // Clear any pending Bluetooth wakeup timeout
    if (audioPreloadTimeout) {
        clearTimeout(audioPreloadTimeout);
        audioPreloadTimeout = null;
    }
    
    // During generation playback, the audio queue controls THANKYOU transitions
    if (generationAudioQueue.isActive()) return;

    console.log('Audio ended, transitioning to thank you');

    // Play chime sound for completion
    playUISound('chime');

    transitionTo(STATES.THANKYOU);
}

audioElement.addEventListener('ended', handleAudioEnded);

// Also handle audio errors
audioElement.addEventListener('error', (e) => {
    console.error('Audio error event:', e);
    console.error('Audio element error code:', audioElement.error);
    console.error('Audio element src:', audioElement.src);
    console.error('Audio element networkState:', audioElement.networkState);

    // Translate error code to message
    const errorMessages = {
        1: 'MEDIA_ERR_ABORTED - User aborted the audio',
        2: 'MEDIA_ERR_NETWORK - Network error occurred',
        3: 'MEDIA_ERR_DECODE - Audio decoding failed',
        4: 'MEDIA_ERR_SRC_NOT_SUPPORTED - Audio format not supported'
    };

    console.error('Error description:', errorMessages[audioElement.error?.code] || 'Unknown error');

    transitionTo(STATES.IDLE);
});

// Log when audio can play through
audioElement.addEventListener('canplaythrough', () => {
    console.log('Audio can play through - fully loaded');
});

// Log when audio starts playing
audioElement.addEventListener('play', () => {
    console.log('Audio play event fired');
});

// LED semantic signaling (Phase 33 D-04): the kiosk no longer animates the
// strip itself. Each playback transition emits exactly ONE semantic POST to
// /api/system/led/state; the engine owns breathing / pause-hold / fade
// server-side (sole-writer invariant restored). The browser passes a story
// identifier so the backend resolves led_color (D-03).
async function signalLEDState(state, opts = {}) {
    try {
        await fetch('/api/system/led/state', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ state, ...opts })
        });
    } catch (err) {
        console.error('LED state signal failed:', err);
    }
}

// Pause/Resume functions
function togglePause() {
    if (currentState !== STATES.PLAYING) return;

    playUISound('tap'); // Sound feedback for both pause and resume

    if (isPaused) {
        resumePlayback();
    } else {
        pausePlayback();
    }
    isPaused = !isPaused;
}

function pausePlayback() {
    // Pause audio immediately (no fade per user decision)
    audioElement.pause();
    
    // Cancel any pending playback (Bluetooth wakeup timeout, etc.)
    cancelPendingPlayback();

    // Show pause icon
    const pauseOverlay = document.querySelector('.pause-overlay');
    pauseOverlay.classList.remove('hidden', 'resuming');
    pauseOverlay.classList.add('visible');

    // Freeze animations via CSS class
    document.querySelector('.screen-playing').classList.add('paused');

    // D-04: signal the engine to freeze the breath (authoritative pause,
    // _paused flag on PLAYBACK — D-12).
    signalLEDState('pause');
}

function resumePlayback() {
    // Check if audio ended while paused
    if (audioElement.ended) {
        isPaused = false;
        transitionTo(STATES.THANKYOU);
        return;
    }

    // Resume audio
    audioElement.play();

    // Bounce-then-fade the pause icon
    const pauseOverlay = document.querySelector('.pause-overlay');
    pauseOverlay.classList.remove('visible');
    pauseOverlay.classList.add('resuming');

    // After animation, hide completely
    setTimeout(() => {
        pauseOverlay.classList.remove('resuming');
        pauseOverlay.classList.add('hidden');
    }, 400);

    // Unfreeze animations
    document.querySelector('.screen-playing').classList.remove('paused');

    // D-04: signal the engine to resume the breath (re-anchor _phase0, D-12).
    signalLEDState('resume');
}

// Progress tracking
function startProgressTracking() {
    const character = document.getElementById('progress-character');
    if (!character) return;

    function updateProgress() {
        if (audioElement.duration > 0) {
            const progress = audioElement.currentTime / audioElement.duration;
            // Move from 20px to (window.innerWidth - 170px): 150px robot + 20px margin
            const maxX = window.innerWidth - 170;
            const x = 20 + (progress * (maxX - 20));
            character.style.left = x + 'px';
        }
        if (!audioElement.paused && !audioElement.ended) {
            progressAnimationId = requestAnimationFrame(updateProgress);
        }
    }

    // Reset position
    character.style.left = '20px';

    // Start tracking when audio plays
    audioElement.addEventListener('play', function onPlay() {
        progressAnimationId = requestAnimationFrame(updateProgress);
    }, { once: true });

    // Also start immediately if already playing
    if (!audioElement.paused) {
        progressAnimationId = requestAnimationFrame(updateProgress);
    }
}

function stopProgressTracking() {
    if (progressAnimationId) {
        cancelAnimationFrame(progressAnimationId);
        progressAnimationId = null;
    }
    // Reset character position
    const character = document.getElementById('progress-character');
    if (character) {
        character.style.left = '20px';
    }
}

// NFC listener
// The card handler is a named function so the stream can be rebuilt on
// reconnect without re-nesting ~100 lines inside the options object.
async function handleNfcCardEvent(event) {
    try {
        const data = JSON.parse(event.data);
        const { uid, card_type } = data;

        // Story card retap to pause/resume (existing behavior)
        if (card_type === 'story' && currentState === STATES.PLAYING && currentStory?.nfc_uid === uid) {
            togglePause();
            return;
        }

        // Parameter card — toggle in the collection: tapping the same card
        // (same uid) a second time removes it instead of duplicating it.
        if (card_type === 'parameter') {
            if (!window.aiEnabled) { playUISound('tap'); return; }
            if (currentState !== STATES.IDLE && currentState !== STATES.COLLECTING) return;

            playUISound('tap');
            const already = uid ? collectingParams.findIndex(p => p.uid === uid) : -1;
            if (already !== -1) {
                collectingParams.splice(already, 1);
                if (collectingParams.length === 0) {
                    clearParameterDisplay();
                    if (currentState === STATES.COLLECTING) {
                        transitionTo(STATES.IDLE);
                    }
                    return;
                }
                renderParameterChips();
                return;
            }

            collectingParams.push({
                uid,
                emoji: data.emoji || '🏷️',
                label: data.label || data.value || '',
                category: data.category || '',
                value: data.value || '',
            });
            renderParameterChips();
            document.getElementById('parameter-display').classList.add('visible');

            if (currentState === STATES.IDLE) {
                transitionTo(STATES.COLLECTING);
            }
            return;
        }

        // Go card — trigger generation with collected params, or show thinking if empty
        if (card_type === 'go') {
            if (!window.aiEnabled) { playUISound('tap'); return; }
            if (collectingParams.length === 0) {
                clearParameterDisplay();
                showThinkingOverlay();
            } else {
                // Phase 16 D-01: copy the just-collected chips into the thinking overlay so
                // the child sees their choices while the AI is composing.
                const thinkingChipsEl = document.getElementById('thinking-chips');
                if (thinkingChipsEl) {
                    thinkingChipsEl.innerHTML = '';
                    for (const p of collectingParams) {
                        const chip = document.createElement('span');
                        chip.className = 'parameter-chip';
                        chip.textContent = (p && (p.label || p.value)) || '';
                        thinkingChipsEl.appendChild(chip);
                    }
                }
                const params = [...collectingParams];
                lastGenerationParams = [...collectingParams];
                clearParameterDisplay();
                playUISound('tap');
                unlockAudio();
                startGeneration(params.map(p => ({ category: p.category, value: p.value })));
            }
            return;
        }

        // Story card — play normally, clear any collection
        if (card_type === 'story') {
            clearParameterDisplay();
            lastGenerationParams = [];

            // Any state: playStory replaces a story already on screen.
            const response = await fetch(`/api/stories/nfc/${encodeURIComponent(uid)}`);
            if (response.ok) {
                const story = await response.json();
                playStory(story);
            }
            return;
        }

        // Unknown card — clear collection, return to idle
        if (card_type === 'unknown') {
            clearParameterDisplay();
            if (currentState !== STATES.IDLE) {
                transitionTo(STATES.IDLE);
            }
            return;
        }

        // Legacy fallback (no card_type field)
        if (currentState === STATES.PLAYING && currentStory?.nfc_uid === uid) {
            togglePause();
            return;
        }

        if (currentState !== STATES.IDLE) return;

        const response = await fetch(`/api/stories/nfc/${encodeURIComponent(uid)}`);
        if (response.ok) {
            const story = await response.json();
            playStory(story);
        }
    } catch (err) {
        console.error('NFC lookup failed:', err);
    }
}

function startNFCListener() {
    // A bare EventSource gives up permanently when the server answers with
    // an HTTP error — nginx returns 502 for the seconds a storybot restart
    // takes, and the kiosk then ignores every tap. See /shared/sse.js.
    nfcEventSource = createReconnectingEventSource('/api/nfc/read', {
        listeners: { card: handleNfcCardEvent },
    });
}

// System event listener — physical GPIO buttons (interrupt / image) pushed
// from the server via /api/system/events (drains app.state.kiosk_events).
let systemEventSource = null;
function startSystemEventListener() {
    // Reconnecting for the same reason as the NFC stream: both die together
    // on a backend restart, taking the GPIO buttons down with them.
    systemEventSource = createReconnectingEventSource('/api/system/events', {
        listeners: {
            // Interrupt button: stop the playing story, return to the main page.
            interrupt: () => {
                // Stop browser-side audio (story playback lives on #story-audio).
                audioElement.pause();
                audioElement.currentTime = 0;
                isPaused = false;
                transitionTo(STATES.IDLE);
            },

            // Image button: show the freshly generated cover on the kiosk.
            image: (event) => {
                try {
                    const { url } = JSON.parse(event.data);
                    if (url) applyCoverSwap(url);
                } catch (err) {
                    console.error('system image event parse failed:', err);
                }
            },
        },
    });
}

// Audio unlock mechanism - must be called after user gesture
let audioUnlocked = false;

function unlockAudio() {
    if (audioUnlocked) return;

    console.log('Attempting to unlock audio...');

    // Create a silent audio file to unlock audio context
    const silentAudio = new Audio('data:audio/wav;base64,UklGRjIAAABXQVZFZm10IBIAAAABAAEAQB8AAEAfAAABAAgAAABmYWN0BAAAAAAAAABkYXRhAAAAAA==');

    const playPromise = silentAudio.play();

    if (playPromise !== undefined) {
        playPromise.then(() => {
            console.log('Audio unlocked successfully');
            audioUnlocked = true;
            silentAudio.pause();
            silentAudio.src = '';

            // Initialize UI sounds now that we have user gesture
            initUISounds();
        }).catch(err => {
            console.warn('Audio unlock failed:', err);
        });
    }
}

// Hidden maintenance gesture: holding one finger still on the top-left corner
// reloads the kiosk. Firefox --kiosk has no reload button or touch gesture, and
// a 3 s hold in a corner is something a small child won't do by accident.
const RELOAD_GESTURE_ZONE_PX = 80;
const RELOAD_GESTURE_HOLD_MS = 3000;

function createReloadGesture({
    zonePx = RELOAD_GESTURE_ZONE_PX,
    holdMs = RELOAD_GESTURE_HOLD_MS,
    onTrigger,
}) {
    let timer = null;
    let pointerId = null;

    const inZone = (e) => e.clientX <= zonePx && e.clientY <= zonePx;

    function cancel() {
        clearTimeout(timer);
        timer = null;
        pointerId = null;
    }

    return {
        down(e) {
            // Only the first finger counts; extra touches elsewhere are ignored.
            if (timer !== null || !inZone(e)) return;
            pointerId = e.pointerId;
            timer = setTimeout(() => {
                cancel();
                onTrigger();
            }, holdMs);
        },
        move(e) {
            if (e.pointerId === pointerId && !inZone(e)) cancel();
        },
        up(e) {
            if (e.pointerId === pointerId) cancel();
        },
    };
}

function installReloadGesture() {
    const gesture = createReloadGesture({ onTrigger: () => location.reload() });
    // Capture phase so page handlers that preventDefault can't swallow it.
    const opts = { capture: true, passive: true };
    window.addEventListener('pointerdown', gesture.down, opts);
    window.addEventListener('pointermove', gesture.move, opts);
    window.addEventListener('pointerup', gesture.up, opts);
    window.addEventListener('pointercancel', gesture.up, opts);
}

// Initialization
document.addEventListener('DOMContentLoaded', async () => {
    installReloadGesture();

    // Initialize page states
    document.querySelectorAll('.page').forEach(page => {
        if (page.dataset.page === 'idle') {
            page.classList.add('page-visible');
        } else {
            page.classList.add('page-hidden');
        }
    });

    // KSK-01 / D-06: discover AI capability before any NFC events can arrive
    await fetchCapabilities();
    loadStories();
    // The list was fetched only once, so stories added/removed from /admin never
    // showed up. Re-poll while idle (not mid-story, where the grid isn't shown).
    setInterval(() => {
        if (currentState === STATES.IDLE) loadStories();
    }, 10000);
    startNFCListener();
    startSystemEventListener();

    // Add pause/resume tap handler to playback container
    // Add both click (mouse) and touchstart (touchscreen kiosk) handlers
    const playbackContainer = document.querySelector('.playback-container');
    playbackContainer.addEventListener('click', togglePause);
    playbackContainer.addEventListener('touchstart', (e) => {
        e.preventDefault(); // Prevent the 300ms delayed click from also firing
        togglePause();
    }, { passive: false });

    // Unlock audio on first user interaction (touch/click)
    const unlockEvents = ['click', 'touchstart', 'keydown'];
    unlockEvents.forEach(eventType => {
        document.body.addEventListener(eventType, () => {
            unlockAudio();
        }, { once: true });
    });
});

// --- Generation audio queue ---
const generationAudioQueue = (() => {
    let pendingUrls = [];
    let streamComplete = false;
    let currentlyPlaying = false;
    let onCompleteCallback = null;
    let started = false;

    function reset() {
        pendingUrls = [];
        streamComplete = false;
        currentlyPlaying = false;
        onCompleteCallback = null;
        started = false;
    }

    // Arm the queue for a new generation. Only while armed does isActive()
    // report the queue as busy, so an idle queue never blocks the pre-recorded
    // playback path's THANKYOU transition.
    function begin() {
        reset();
        started = true;
    }

    function enqueue(url) {
        pendingUrls.push(url);
        if (!currentlyPlaying) _playNext();
    }

    function _fireComplete() {
        // Fire-once: markStreamComplete is called on audio_complete AND again
        // at stream end (fallback), so the THANKYOU transition must not fire twice.
        if (!onCompleteCallback) return;
        const cb = onCompleteCallback;
        onCompleteCallback = null;
        cb();
    }

    function markStreamComplete() {
        streamComplete = true;
        if (pendingUrls.length === 0 && !currentlyPlaying) {
            _fireComplete();
        }
    }

    function onComplete(cb) {
        onCompleteCallback = cb;
    }

    function isActive() {
        return started && (currentlyPlaying || pendingUrls.length > 0 || !streamComplete);
    }

    function _playNext() {
        if (pendingUrls.length === 0) return;
        const url = pendingUrls.shift();
        currentlyPlaying = true;
        audioElement.src = url;
        audioElement.currentTime = 0;
        audioElement.play().catch(err => {
            console.error('Queue playback failed:', err);
            currentlyPlaying = false;
            _onSegmentEnded();
        });
        audioElement.addEventListener('ended', _onSegmentEnded, { once: true });
    }

    function _onSegmentEnded() {
        if (pendingUrls.length > 0) {
            _playNext();
        } else {
            currentlyPlaying = false;
            if (streamComplete) {
                _fireComplete();
            }
        }
    }

    return { reset, begin, enqueue, markStreamComplete, onComplete, isActive };
})();

// --- SSE generation consumer ---
let _generationActive = false;
let _generationAbort = null;

// A generation that never reaches generationAudioQueue.onComplete — the child
// taps a pre-recorded story mid-generation, or presses the interrupt button —
// used to leave _generationActive stuck true, and every later GO card returned
// on the guard in startGeneration. The kiosk still drew and cleared the chips,
// so it looked alive while unable to generate anything ever again.
function cancelGeneration() {
    if (!_generationActive) return;
    if (_generationAbort) {
        try { _generationAbort.abort(); } catch (_) { /* already settled */ }
    }
    _generationAbort = null;
    generationAudioQueue.reset();
    const overlay = document.getElementById('thinking-overlay');
    if (overlay) overlay.classList.remove('visible');
    _generationActive = false;
}

async function startGeneration(parameters) {
    if (_generationActive) return;
    _generationActive = true;
    _generationAbort = new AbortController();

    generationAudioQueue.begin();

    // Phase 16 D-06: reset cover buffer for this generation.
    bufferedCoverUrl = null;

    // Phase 16 D-02 / D-03: 3-second bridge-audio gate.
    let bridgeNode = null;
    let bridgeFired = false;
    const bridgeTimer = setTimeout(() => {
        if (firstAudioReceived) return;
        bridgeFired = true;
        const idx = Math.floor(Math.random() * BRIDGE_SOUND_NAMES.length);
        bridgeNode = playBridgeSound(BRIDGE_SOUND_NAMES[idx]);
    }, 3000);

    const cancelBridge = () => {
        clearTimeout(bridgeTimer);
        if (bridgeNode) {
            try { bridgeNode.stop(0); } catch (_) { /* node may have ended */ }
            bridgeNode = null;
        }
    };

    // Diagnostic: cover round-trip timer (read manually on Jetson per VERIFICATION.md).
    console.time('cover-roundtrip');

    generationAudioQueue.onComplete(() => {
        _generationActive = false;
        _generationAbort = null;
        transitionTo(STATES.THANKYOU);
    });

    const syntheticStory = {
        id: 'generated-' + Date.now(),
        title: 'Historia generada',
        emoji: '🤖',
        led_color: '#7C3AED',
        cover_image: null,
        audio_file: null,
        nfc_uid: null,
        generated: true,
    };
    transitionTo(STATES.PLAYING, syntheticStory);

    // Show thinking overlay (JS-controlled — no auto-hide timeout)
    const overlay = document.getElementById('thinking-overlay');
    if (overlay) overlay.classList.add('visible');

    let firstAudioReceived = false;
    console.time('first-audio-latency');

    try {
        const response = await fetch('/api/generate/story', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ parameters }),
            signal: _generationAbort.signal,
        });

        if (!response.ok) {
            throw new Error(`Generation request failed: ${response.status}`);
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        while (true) {
            const { done, value } = await reader.read();
            if (done) break;

            buffer += decoder.decode(value, { stream: true });
            const parts = buffer.split('\n\n');
            buffer = parts.pop();

            for (const part of parts) {
                for (const line of part.split('\n')) {
                    if (!line.startsWith('data: ')) continue;
                    let event;
                    try { event = JSON.parse(line.slice(6)); } catch { continue; }

                    if (event.audio_ready) {
                        if (event.audio_ready.error) {
                            console.warn('TTS synth failed for segment', event.audio_ready.index, event.audio_ready.error);
                        } else if (event.audio_ready.url) {
                            generationAudioQueue.enqueue(event.audio_ready.url);
                            if (!firstAudioReceived) {
                                cancelBridge();        // Phase 16 D-03: stop bridge clip the instant narration arrives.
                                firstAudioReceived = true;
                                if (overlay) overlay.classList.remove('visible');
                                console.timeEnd('first-audio-latency');
                            }
                        }
                    } else if (event.cover_ready) {
                        // Phase 16 D-06: buffer until THANKYOU. Don't swap during PLAYING.
                        bufferedCoverUrl = event.cover_ready.preview_url || null;
                        try { console.timeEnd('cover-roundtrip'); } catch (_) {}
                        // Late arrival: playback already finished (queue idle, still in
                        // PLAYING) or the THANKYOU transition already ran with a null
                        // buffer — the cover elements stay on screen through THANKYOU,
                        // so apply now instead of dropping the cover.
                        if (bufferedCoverUrl && !generationAudioQueue.isActive()
                            && (currentState === STATES.PLAYING || currentState === STATES.THANKYOU)) {
                            applyCoverSwap(bufferedCoverUrl);
                        }
                    } else if (event.cover_failed) {
                        // Phase 16 D-08: silent. Leave bufferedCoverUrl null → chip-collage stays through THANKYOU.
                    } else if (event.audio_complete) {
                        // All audio segments are in (the {"text": null, "done": true}
                        // sentinel arrives EARLIER, before the flushed tail — it must
                        // not end this loop). Mark the queue complete and KEEP READING:
                        // cover_ready/cover_failed arrive 60-120s later on this stream.
                        cancelBridge();
                        generationAudioQueue.markStreamComplete();
                    } else if (event.error && event.done) {
                        cancelBridge();
                        console.error('Generation error:', event.error);
                        generationAudioQueue.reset();
                        if (overlay) overlay.classList.remove('visible');
                        _generationActive = false;
                        _generationAbort = null;
                        transitionTo(STATES.IDLE);
                        return;
                    }
                }
            }
        }

        // Stream ended without sentinel — mark complete
        generationAudioQueue.markStreamComplete();
    } catch (err) {
        cancelBridge();
        if (!_generationActive) return;  // cancelGeneration() already cleaned up
        console.error('Generation fetch error:', err);
        generationAudioQueue.reset();
        if (overlay) overlay.classList.remove('visible');
        _generationActive = false;
        _generationAbort = null;
        transitionTo(STATES.IDLE);
    }
}

// Clean up on page unload — release the engine back to idle.
window.addEventListener('beforeunload', () => {
    signalLEDState('idle');
});
