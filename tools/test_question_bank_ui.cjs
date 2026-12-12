// Small DOM-contract tests; these do not replace real-browser verification.
// Run: node --test tools/test_question_bank_ui.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const vm = require('node:vm');

function element(value = '') {
    const listeners = {};
    return {
        get value() { return value; },
        set value(next) { value = String(next); },
        textContent: '', disabled: false,
        addEventListener(name, callback) { listeners[name] = callback; },
        emit(name) { return listeners[name](); },
    };
}

function load(script, elements, fetch) {
    const document = {
        addEventListener(name, callback) { this.ready = callback; },
        getElementById(id) { return elements[id]; },
    };
    vm.runInNewContext(readFileSync(resolve(__dirname, '../static/js', script), 'utf8'), {
        document, fetch, console,
    });
    document.ready();
}

function questionForm(game = '', number = '', round = '') {
    const elements = {
        id_game: element(game), id_question_number: element(number),
        id_game_round: element(round), 'question-round-ids': element(),
    };
    elements['question-round-ids'].textContent = JSON.stringify({ 1: 51, 2: 52, 3: 53 });
    return elements;
}

const flush = () => new Promise(setImmediate);
const response = number => ({ ok: true, json: async () => ({ next_number: number }) });

test('bank questions clear and disable position fields without fetching', () => {
    const elements = questionForm('', '7', '51');
    load('question_admin.js', elements, () => assert.fail('Bank must not fetch a game slot'));
    assert.equal(elements.id_question_number.value, '');
    assert.equal(elements.id_game_round.value, '');
    assert.equal(elements.id_question_number.disabled, true);
    assert.equal(elements.id_game_round.disabled, true);
});

test('assigned questions keep their existing position on page load', () => {
    const elements = questionForm('42', '7', '51');
    load('question_admin.js', elements, () => assert.fail('Existing position must stay put'));
    assert.equal(elements.id_question_number.value, '7');
    assert.equal(elements.id_game_round.value, '51');
});

test('new assignment suggests a slot and resolves actual round IDs', async () => {
    const elements = questionForm('42');
    load('question_admin.js', elements, async url => {
        assert.equal(url, '/quiz/next-question/42/');
        return response(11);
    });
    await flush();
    assert.equal(elements.id_question_number.value, '11');
    assert.equal(elements.id_game_round.value, '52');
    assert.equal(elements.id_question_number.disabled, false);
});

test('game changes discard old position but do not overwrite manual input', async () => {
    let finish;
    const elements = questionForm('42', '7', '51');
    load('question_admin.js', elements, () => new Promise(resolve => { finish = resolve; }));
    elements.id_game.value = '99';
    const update = elements.id_game.emit('change');
    assert.equal(elements.id_question_number.value, '');
    elements.id_question_number.value = '18';
    elements.id_question_number.emit('input');
    finish(response(1));
    await update;
    assert.equal(elements.id_question_number.value, '18');
    assert.equal(elements.id_game_round.value, '52');
    elements.id_game.value = '';
    await elements.id_game.emit('change');
    assert.equal(elements.id_question_number.disabled, true);
    assert.equal(elements.id_question_number.value, '');
});

test('a stale suggestion cannot overwrite the latest game selection', async () => {
    const pending = [];
    const elements = questionForm();
    load('question_admin.js', elements, () => new Promise(resolve => pending.push(resolve)));
    elements.id_game.value = '42';
    const first = elements.id_game.emit('change');
    elements.id_game.value = '99';
    const second = elements.id_game.emit('change');
    pending[1](response(2));
    await second;
    pending[0](response(8));
    await first;
    assert.equal(elements.id_question_number.value, '2');
});

test('assignment confirmation previews the round for the selected number', () => {
    const elements = {
        id_question_number: element('1'), 'assignment-round': element(),
        'assignment-round-names': element(),
    };
    elements['assignment-round-names'].textContent = JSON.stringify({
        1: 'First round', 2: 'Second round', 3: 'Final round',
    });
    load('question_bank_assignment.js', elements);
    assert.equal(elements['assignment-round'].textContent, 'First round');
    elements.id_question_number.value = '20';
    elements.id_question_number.emit('input');
    assert.equal(elements['assignment-round'].textContent, 'Final round');
    elements.id_question_number.value = '0';
    elements.id_question_number.emit('input');
    assert.equal(elements['assignment-round'].textContent, 'Enter a positive question number');
});
