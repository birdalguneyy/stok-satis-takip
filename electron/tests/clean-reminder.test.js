'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {due, complete, snooze} = require('../clean');

test('cleaning reminder accepts a staff confirmation without requiring footage', () => {
  const now = Date.parse('2026-12-22T12:00:15+03:00');
  const rounds = {};
  const [reminder] = due(now, ['09:00', '12:00', '18:50'], rounds);
  assert.equal(reminder.name, 'Öğle');
  const round = rounds[reminder.id];
  snooze(round, now);
  assert.deepEqual(due(now + 1000, ['09:00', '12:00', '18:50'], rounds), []);
  assert.equal(due(now + 15 * 60000, ['09:00', '12:00', '18:50'], rounds).length, 1);
  round.accepted = {at: now + 15 * 60000};
  assert.equal(complete(round), true);
  assert.deepEqual(due(now + 15 * 60000, ['09:00', '12:00', '18:50'], rounds), []);
});
