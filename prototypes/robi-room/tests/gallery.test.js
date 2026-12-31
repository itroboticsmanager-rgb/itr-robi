// Галерея бере лише те, що віддає пристрій зі свого кешу: адреса з іншого
// місця — це вже не наш файл, і кіоск її не показує.
import test from 'node:test';
import assert from 'node:assert/strict';
import { captionAt, mediaOf, mediaSummary, parseCaptions } from '../src/gallery.js';

test('обкладинка йде першою, далі галерея в порядку CRM', () => {
  const node = {
    image: '/media/content/level-1',
    media: [
      { kind: 'video', url: '/media/content/level-1/m/0', poster: '/media/content/level-1/m/0/poster' },
      { kind: 'image', url: '/media/content/level-1/m/1', poster: '' },
    ],
  };
  assert.deepEqual(mediaOf(node), [
    { kind: 'image', url: '/media/content/level-1', poster: '' },
    { kind: 'video', url: '/media/content/level-1/m/0', poster: '/media/content/level-1/m/0/poster' },
    { kind: 'image', url: '/media/content/level-1/m/1', poster: '' },
  ]);
});

test('чужі адреси й невідомі типи не потрапляють у галерею', () => {
  const node = {
    image: 'https://evil.example/x.jpg',
    media: [
      { kind: 'video', url: 'https://cdn.example/v.mp4' },
      { kind: 'gif', url: '/media/content/a/m/0' },
      { kind: 'video', url: '/media/content/a/m/1', poster: 'javascript:alert(1)' },
      null,
    ],
  };
  assert.deepEqual(mediaOf(node), [{ kind: 'video', url: '/media/content/a/m/1', poster: '' }]);
  assert.deepEqual(mediaOf({}), []);
  assert.deepEqual(mediaOf({ media: 'x' }), []);
});

test('субтитри читаються з WebVTT і SRT, розмітка лишається поза екраном', () => {
  const vtt = 'WEBVTT\n\n1\n00:01.000 --> 00:02.500\n<b>Збираємо</b>\nробота\n\n00:00:03.000 --> 00:00:04.000\nПрограмуємо';
  const cues = parseCaptions(vtt);
  assert.deepEqual(cues, [
    { start: 1, end: 2.5, text: 'Збираємо\nробота' },
    { start: 3, end: 4, text: 'Програмуємо' },
  ]);
  assert.deepEqual(parseCaptions('1\r\n00:00:01,000 --> 00:00:02,000\r\nSRT\r\n'), [{ start: 1, end: 2, text: 'SRT' }]);
  assert.equal(captionAt(cues, 1), 'Збираємо\nробота');
  assert.equal(captionAt(cues, 2.7), '');
  assert.equal(captionAt(undefined, 1), '');
  assert.deepEqual(parseCaptions('не субтитри'), []);
  assert.deepEqual(parseCaptions(null), []);
});

test('кнопка субтитрів потрібна лише відео, в якого вони є', () => {
  const captions = 'WEBVTT\n\n00:00.000 --> 00:01.000\nПривіт';
  const url = '/media/content/a/m/0';
  assert.equal(mediaOf({ media: [{ kind: 'video', url, captions }] })[0].cues.length, 1);
  assert.equal('cues' in mediaOf({ media: [{ kind: 'video', url, captions: 'x' }] })[0], false);
  assert.equal('cues' in mediaOf({ media: [{ kind: 'image', url, captions }] })[0], false);
});

test('підпис галереї рахує відео й фото окремо', () => {
  const v = { kind: 'video' }, p = { kind: 'image' };
  assert.equal(mediaSummary([v, p, p]), '1 відео · 2 фото');
  assert.equal(mediaSummary([p]), '1 фото');
  assert.equal(mediaSummary([v, v]), '2 відео');
});
