// Приховане меню персоналу (D-071): утримання лише в лівому верхньому куті.
import test from 'node:test';
import assert from 'node:assert/strict';
import { HOLD_MS, inCorner } from '../src/service-menu.js';

test('кут для утримання — лише лівий верхній', () => {
  assert.equal(inCorner(10, 10), true);
  assert.equal(inCorner(96, 96), true);
  assert.equal(inCorner(97, 10), false);
  assert.equal(inCorner(10, 400), false);
});

test('утримання достатньо довге, щоб не відкритись випадково', () => {
  assert.ok(HOLD_MS >= 2500);
});
