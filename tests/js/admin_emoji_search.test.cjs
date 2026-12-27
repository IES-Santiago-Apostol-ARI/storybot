/**
 * Behavioural tests for the /admin emoji search.
 *
 * The page has three emoji pickers (story form, card registration, promote
 * modal). filterEmojis/renderEmojiGrid used to target
 * document.querySelector('.emoji-grid'), which always resolves to the first
 * grid on the page — the story one — so searching in the card or promote
 * picker painted results into the story picker and left its own picker
 * untouched. These tests load the real script.js under node's vm against a
 * minimal simulated page (the three pickers in index.html order) and drive
 * them the way a user would: open, search, pick, switch tabs, reopen.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SCRIPT_PATH = path.join(__dirname, '..', '..', 'static', 'admin', 'script.js');

const CATEGORIES = [
    'Animales', 'Personajes', 'Lugares', 'Comida',
    'Clima', 'Actividades', 'Emociones', 'Objetos',
];

// --- Minimal DOM -----------------------------------------------------------

class ClassList {
    constructor() { this.set = new Set(); }
    add(...c) { c.forEach((x) => this.set.add(x)); }
    remove(...c) { c.forEach((x) => this.set.delete(x)); }
    contains(c) { return this.set.has(c); }
}

class El {
    constructor(tag, attrs = {}) {
        this.tagName = tag.toUpperCase();
        this.id = attrs.id || '';
        this.classList = new ClassList();
        (attrs.class || '').split(/\s+/).filter(Boolean).forEach((c) => this.classList.add(c));
        this.dataset = attrs.dataset || {};
        this.children = [];
        this.parentNode = null;
        this.textContent = '';
        this.value = '';
        this.onclick = null;
        this._listeners = {};
        this._innerHTML = '';
    }
    get innerHTML() { return this._innerHTML; }
    set innerHTML(v) { this._innerHTML = v; if (v === '') this.children = []; }
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
    addEventListener(type, fn) { (this._listeners[type] = this._listeners[type] || []).push(fn); }
    dispatch(type) {
        const event = { target: this };
        (this._listeners[type] || []).forEach((fn) => fn(event));
    }
    contains(el) {
        let node = el;
        while (node) {
            if (node === this) return true;
            node = node.parentNode;
        }
        return false;
    }
    focus() {}
    querySelector(sel) { return this._collect(sel, true)[0] || null; }
    querySelectorAll(sel) { return this._collect(sel, false); }
    _collect(sel, firstOnly) {
        const out = [];
        const walk = (el) => {
            for (const child of el.children) {
                if (matches(child, sel)) {
                    out.push(child);
                    if (firstOnly) return true;
                }
                if (walk(child)) return true;
            }
            return false;
        };
        walk(this);
        return out;
    }
}

/** Supports the simple selectors the admin script uses: tag, .class, #id. */
function matches(el, sel) {
    const tokens = sel.match(/[.#]?[\w-]+/g) || [];
    for (const token of tokens) {
        if (token.startsWith('.')) {
            if (!el.classList.contains(token.slice(1))) return false;
        } else if (token.startsWith('#')) {
            if (el.id !== token.slice(1)) return false;
        } else if (el.tagName !== token.toUpperCase()) {
            return false;
        }
    }
    return true;
}

function buildPicker(pickerId, triggerId, inputId) {
    const wrapper = new El('div', { class: 'emoji-input-wrapper' });
    const input = new El('input', { id: inputId });
    const trigger = new El('button', { class: 'emoji-trigger-btn', id: triggerId });
    const picker = new El('div', { class: 'emoji-picker hidden', id: pickerId });
    const search = new El('input', { class: 'emoji-search' });
    const categories = new El('div', { class: 'emoji-categories' });
    CATEGORIES.forEach((name, i) => {
        categories.appendChild(new El('button', {
            class: i === 0 ? 'emoji-category-tab active' : 'emoji-category-tab',
            dataset: { category: name },
        }));
    });
    const grid = new El('div', { class: 'emoji-grid' });
    picker.appendChild(search);
    picker.appendChild(categories);
    picker.appendChild(grid);
    wrapper.appendChild(input);
    wrapper.appendChild(trigger);
    wrapper.appendChild(picker);
    return { wrapper, input, trigger, picker, search, grid };
}

function buildPage() {
    const body = new El('body');
    // Order matters: document.querySelector('.emoji-grid') must find the
    // story picker's grid first, exactly like index.html does.
    const story = buildPicker('emoji-picker', '', 'emoji');
    const card = buildPicker('card-emoji-picker', 'card-emoji-trigger', 'card-emoji-param');
    const promote = buildPicker('promote-emoji-picker', 'promote-emoji-trigger', 'promote-emoji');
    [story, card, promote].forEach((p) => body.appendChild(p.wrapper));

    const document = {
        body,
        createElement: (tag) => new El(tag),
        getElementById: (id) => body.querySelector('#' + id),
        querySelector: (sel) => body.querySelector(sel),
        querySelectorAll: (sel) => body.querySelectorAll(sel),
        addEventListener: () => {},
    };
    return { document, body, story, card, promote };
}

// --- Loading the real script.js --------------------------------------------

function loadAdminPage() {
    const page = buildPage();
    const window = { addEventListener: () => {}, aiEnabled: false };
    const sandbox = {
        document: page.document,
        window,
        console,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        fetch: () => Promise.reject(new Error('network disabled in tests')),
        AbortController,
        EventSource: class EventSourceStub {
            constructor() { this.readyState = 0; }
            addEventListener() {}
            close() {}
        },
        navigator: {},
        location: { href: 'http://localhost/admin/' },
    };
    window.document = page.document;
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(SCRIPT_PATH, 'utf8'), sandbox, { filename: 'script.js' });

    // Wire the three pickers the way DOMContentLoaded does.
    sandbox.initEmojiPicker();
    sandbox.initCardEmojiPicker();
    sandbox.initPromoteEmojiPicker();

    return { sandbox, ...page };
}

// --- Driving helpers --------------------------------------------------------

function typeSearch(searchEl, term) {
    searchEl.value = term;
    searchEl.dispatch('input');
}

function clickTab(pickerEl, category) {
    const tab = pickerEl.querySelectorAll('.emoji-category-tab')
        .find((t) => t.dataset.category === category);
    assert.ok(tab, `no tab for category ${category}`);
    tab.onclick();
}

function gridEmojis(pickerEl) {
    return pickerEl.querySelector('.emoji-grid').children.map((b) => b.textContent);
}

function clickEmoji(pickerEl, emoji) {
    const button = pickerEl.querySelector('.emoji-grid').children
        .find((b) => b.textContent === emoji);
    assert.ok(button, `no ${emoji} button in the grid`);
    button.onclick();
}

function activeTabCategory(pickerEl) {
    const tab = pickerEl.querySelectorAll('.emoji-category-tab')
        .find((t) => t.classList.contains('active'));
    return tab ? tab.dataset.category : null;
}

function categoryEmojis(sandbox, name) {
    // Copy into this realm: deepStrictEqual compares prototypes, and arrays
    // created inside the vm context have a different Array.prototype.
    return Array.from(vm.runInContext(`emojiCategories[${JSON.stringify(name)}]`, sandbox));
}

// --- Card picker ("Registrar tarjeta") --------------------------------------

test('card: searching dragon fills the card grid and only the card grid', () => {
    const { card, story, promote } = loadAdminPage();
    card.trigger.onclick();
    typeSearch(card.search, 'dragon');

    assert.ok(gridEmojis(card.picker).includes('🐉'),
        'the dragon result must appear in the card picker grid');
    assert.deepStrictEqual(gridEmojis(story.picker), [],
        'the story grid must not change');
    assert.deepStrictEqual(gridEmojis(promote.picker), [],
        'the promote grid must not change');
});

test('card: picking a result fills the card field, closes the picker, leaves #emoji alone', () => {
    const { sandbox, card } = loadAdminPage();
    card.trigger.onclick();
    typeSearch(card.search, 'dragon');
    clickEmoji(card.picker, '🐉');

    assert.strictEqual(card.input.value, '🐉', 'the card field must be filled');
    assert.ok(card.picker.classList.contains('hidden'), 'the card picker must close');
    assert.strictEqual(sandbox.document.getElementById('emoji').value, '',
        'the story emoji field must not be touched');
});

test('card: clearing the search restores the active tab, even a non-default one', () => {
    const { sandbox, card } = loadAdminPage();
    card.trigger.onclick();
    clickTab(card.picker, 'Lugares');
    typeSearch(card.search, 'dragon');
    assert.ok(gridEmojis(card.picker).includes('🐉'),
        'the search result must appear in the card grid before clearing');
    typeSearch(card.search, '');

    assert.deepStrictEqual(gridEmojis(card.picker), categoryEmojis(sandbox, 'Lugares'),
        'clearing the search must show the full active tab (Lugares)');
});

test('card: closing and reopening after a search resets the search and shows the full active tab', () => {
    const { sandbox, card } = loadAdminPage();
    card.trigger.onclick();
    clickTab(card.picker, 'Lugares');
    typeSearch(card.search, 'dragon');
    card.trigger.onclick(); // close
    card.trigger.onclick(); // reopen

    assert.strictEqual(card.search.value, '', 'the search box must be empty again');
    assert.deepStrictEqual(gridEmojis(card.picker), categoryEmojis(sandbox, 'Lugares'),
        'the full active tab must be shown again');
});

// --- Promote picker ("Promover historia") ------------------------------------

test('promote: searching dragon fills the promote grid and only the promote grid', () => {
    const { card, story, promote } = loadAdminPage();
    promote.trigger.onclick();
    typeSearch(promote.search, 'dragon');

    assert.ok(gridEmojis(promote.picker).includes('🐉'),
        'the dragon result must appear in the promote picker grid');
    assert.deepStrictEqual(gridEmojis(story.picker), [],
        'the story grid must not change');
    assert.deepStrictEqual(gridEmojis(card.picker), [],
        'the card grid must not change');
});

test('promote: picking a result fills the promote field, closes the picker, leaves #emoji alone', () => {
    const { sandbox, promote } = loadAdminPage();
    promote.trigger.onclick();
    typeSearch(promote.search, 'dragon');
    clickEmoji(promote.picker, '🐉');

    assert.strictEqual(promote.input.value, '🐉', 'the promote field must be filled');
    assert.ok(promote.picker.classList.contains('hidden'), 'the promote picker must close');
    assert.strictEqual(sandbox.document.getElementById('emoji').value, '',
        'the story emoji field must not be touched');
});

test('promote: clearing the search restores the active tab, even a non-default one', () => {
    const { sandbox, promote } = loadAdminPage();
    promote.trigger.onclick();
    clickTab(promote.picker, 'Comida');
    typeSearch(promote.search, 'dragon');
    assert.ok(gridEmojis(promote.picker).includes('🐉'),
        'the search result must appear in the promote grid before clearing');
    typeSearch(promote.search, '');

    assert.deepStrictEqual(gridEmojis(promote.picker), categoryEmojis(sandbox, 'Comida'),
        'clearing the search must show the full active tab (Comida)');
});

test('promote: closing and reopening after a search resets the search and shows the full active tab', () => {
    const { sandbox, promote } = loadAdminPage();
    promote.trigger.onclick();
    clickTab(promote.picker, 'Comida');
    typeSearch(promote.search, 'dragon');
    promote.trigger.onclick(); // close
    promote.trigger.onclick(); // reopen

    assert.strictEqual(promote.search.value, '', 'the search box must be empty again');
    assert.deepStrictEqual(gridEmojis(promote.picker), categoryEmojis(sandbox, 'Comida'),
        'the full active tab must be shown again');
});

// --- Story picker (regression guard) -----------------------------------------

test('story: searching and picking still inserts into #emoji', () => {
    const { sandbox, story } = loadAdminPage();
    story.trigger.onclick();
    typeSearch(story.search, 'dragon');
    clickEmoji(story.picker, '🐉');

    assert.strictEqual(sandbox.document.getElementById('emoji').value, '🐉',
        'the story emoji field must receive the picked emoji');
    assert.ok(story.picker.classList.contains('hidden'), 'the story picker must close');
});

test('story: switching tabs does not alter the other pickers\' tabs', () => {
    const { sandbox, story, card, promote } = loadAdminPage();
    story.trigger.onclick();
    clickTab(story.picker, 'Lugares');

    assert.strictEqual(activeTabCategory(story.picker), 'Lugares');
    assert.deepStrictEqual(gridEmojis(story.picker), categoryEmojis(sandbox, 'Lugares'));
    assert.strictEqual(activeTabCategory(card.picker), 'Animales',
        'the card picker tabs must keep their own active state');
    assert.strictEqual(activeTabCategory(promote.picker), 'Animales',
        'the promote picker tabs must keep their own active state');
});
