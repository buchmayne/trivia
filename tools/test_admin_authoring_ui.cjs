// DOM-contract tests only; these do not verify browser layout or native inlines.
// Run: node --test tools/test_admin_authoring_ui.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const vm = require('node:vm');

function events(target = {}) {
    const listeners = {};
    target.addEventListener = (name, callback) => {
        (listeners[name] ||= []).push(callback);
    };
    target.emit = (name, detail = {}) => {
        for (const callback of listeners[name] || []) callback(detail);
    };
    return target;
}

function run(script, context) {
    vm.runInNewContext(readFileSync(resolve(__dirname, '../static/js', script), 'utf8'), context);
}

function rankingForm(type = 'Open ended') {
    const selector = events({ options: [{ text: type }], selectedIndex: 0 });
    const rows = [];
    const document = events({
        getElementById: () => selector,
        querySelectorAll: query => {
            assert.equal(query, '#answers-group .form-row.field-correct_rank');
            return rows;
        },
    });
    const addRow = (hasError = false) => {
        const row = { hidden: false, value: '3', querySelector: () => hasError ? {} : null };
        rows.push(row);
        return row;
    };
    return { selector, rows, document, addRow };
}

test('ordinary stacked answers hide ranking fields without clearing values', () => {
    const form = rankingForm();
    const row = form.addRow();
    run('conditional_fields.js', { document: form.document });
    form.document.emit('DOMContentLoaded');
    assert.equal(row.hidden, true);
    assert.equal(row.value, '3');
    form.selector.options[0].text = ' Ranking ';
    form.selector.emit('change');
    assert.equal(row.hidden, false);
});

test('ranking fields update for native dynamically added answers', () => {
    const form = rankingForm();
    run('conditional_fields.js', { document: form.document });
    form.document.emit('DOMContentLoaded');
    const row = form.addRow();
    form.document.emit('formset:added');
    assert.equal(row.hidden, true);
    form.selector.options[0].text = 'Ranking';
    form.selector.emit('change');
    const next = form.addRow();
    form.document.emit('formset:added');
    assert.equal(next.hidden, false);
    assert.equal(row.hidden, false);
});

test('validation errors keep ranking fields visible on other question types', () => {
    const form = rankingForm();
    const row = form.addRow(true);
    run('conditional_fields.js', { document: form.document });
    form.document.emit('DOMContentLoaded');
    assert.equal(row.hidden, false);
});

test('ranking behavior tolerates a read-only question editor', () => {
    const document = events({ getElementById: () => null });
    run('conditional_fields.js', { document });
    assert.doesNotThrow(() => document.emit('DOMContentLoaded'));
});

function mediaForm() {
    const revoked = [];
    let sequence = 0;
    const document = events({
        contains: field => field.connected,
        createElement: tag => ({ tag, setAttribute(name, value) { this[name] = value; } }),
    });
    const URL = {
        createObjectURL: () => `blob:preview-${++sequence}`,
        revokeObjectURL: url => revoked.push(url),
    };
    run('admin_media.js', { document, URL });
    const addUpload = (type = 'image') => {
        const container = {
            preview: null,
            querySelector() { return this.preview; },
            appendChild(preview) {
                this.preview = preview;
                preview.remove = () => { this.preview = null; };
            },
        };
        const field = {
            connected: true,
            dataset: { authoringMedia: type },
            files: [{ name: type }],
            matches: selector => selector === 'input[type="file"][data-authoring-media]',
            closest: () => container,
        };
        return { field, container };
    };
    return { document, revoked, addUpload };
}

test('delegated image previews support widgets added after script initialization', () => {
    const form = mediaForm();
    const { field, container } = form.addUpload();
    form.document.emit('change', { target: field });
    assert.equal(container.preview.tag, 'img');
    assert.equal(container.preview.alt, 'Selected image preview');
    assert.equal(container.preview.src, 'blob:preview-1');
});

test('replacing and clearing an upload releases the prior preview URL', () => {
    const form = mediaForm();
    const { field, container } = form.addUpload();
    form.document.emit('change', { target: field });
    form.document.emit('change', { target: field });
    assert.deepEqual(form.revoked, ['blob:preview-1']);
    assert.equal(container.preview.src, 'blob:preview-2');
    field.files = [];
    form.document.emit('change', { target: field });
    assert.equal(container.preview, null);
    assert.deepEqual(form.revoked, ['blob:preview-1', 'blob:preview-2']);
});

test('video previews retain controls and release resources when an inline is removed', () => {
    const form = mediaForm();
    const { field, container } = form.addUpload('video');
    form.document.emit('change', { target: field });
    assert.equal(container.preview.tag, 'video');
    assert.equal(container.preview.controls, true);
    assert.equal(container.preview['aria-label'], 'Selected video preview');
    field.connected = false;
    form.document.emit('formset:removed');
    assert.deepEqual(form.revoked, ['blob:preview-1']);
});

test('media delegation ignores unrelated form changes', () => {
    const form = mediaForm();
    assert.doesNotThrow(() => form.document.emit('change', { target: { matches: () => false } }));
});
