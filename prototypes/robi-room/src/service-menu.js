// Приховане меню персоналу на стійці (D-071).
//
// Відкривається утриманням пальця 3 с у лівому верхньому куті екрана, далі —
// шкільний PIN викладача (той самий, що на ноутбуках і планшетах класу,
// задає адмін у CRM). PIN перевіряє служба, сторінка хешу не бачить; після
// входу служба дає короткий ключ сеансу, і кожна дія меню його пред'являє.
//
// Меню свідомо маленьке: вимкнути екран (стійка лишається ввімкненою —
// через неї працюють принтери), повернути екран до розкладу, перезапустити
// кіоск, подивитися, чи стійка на зв'язку.

import { element } from './icons.js';

export const HOLD_MS = 3000;
const CORNER_PX = 96;
const MOVE_SLOP_PX = 24;
const IDLE_CLOSE_MS = 60_000;
const PIN_LENGTH = 6;

const REASONS = {
  wrong_pin: 'Неправильний PIN.',
  locked: 'Забагато спроб. Спробуйте за 5 хвилин.',
  pin_not_set: 'PIN ще не задано. Його задає адмін у CRM: «Система школи → Пристрої».',
  session: 'Сеанс завершився. Введіть PIN ще раз.',
};

/** Чи потрапляє дотик у кут, де починається утримання. */
export function inCorner(x, y) {
  return x <= CORNER_PX && y <= CORNER_PX;
}

export function createServiceMenu(root, { post, canOpen = () => true, onOpenChange = () => {} }) {
  const panel = element('section', 'service-menu'); panel.hidden = true;
  panel.setAttribute('role', 'dialog'); panel.setAttribute('aria-modal', 'true');
  panel.setAttribute('aria-label', 'Меню персоналу');
  const card = element('div', 'service-card');
  panel.append(card);
  root.append(panel);

  let session = '', idleTimer = 0, pin = '', busy = false, confirmRestart = 0;

  // -- утримання в куті ------------------------------------------------------
  let hold = null, swallowClick = false;
  addEventListener('pointerdown', event => {
    if (!panel.hidden || !event.isPrimary || !inCorner(event.clientX, event.clientY) || !canOpen()) return;
    const start = { x: event.clientX, y: event.clientY, id: event.pointerId };
    start.timer = setTimeout(() => { hold = null; swallowClick = true; open(); }, HOLD_MS);
    hold = start;
  }, { capture: true, passive: true });
  const cancelHold = event => {
    if (!hold || (event.pointerId !== undefined && event.pointerId !== hold.id)) return;
    if (event.type === 'pointermove' && Math.hypot(event.clientX - hold.x, event.clientY - hold.y) < MOVE_SLOP_PX) return;
    clearTimeout(hold.timer); hold = null;
  };
  for (const type of ['pointerup', 'pointercancel', 'pointermove']) addEventListener(type, cancelHold, { capture: true, passive: true });
  // Після утримання палець відпускається над кнопкою під кутом: цей клік — не її.
  addEventListener('click', event => {
    if (!swallowClick) return;
    swallowClick = false;
    if (panel.contains(event.target)) return;
    event.preventDefault(); event.stopPropagation();
  }, { capture: true });

  panel.addEventListener('pointerdown', () => bumpIdle(), { passive: true });

  function bumpIdle() {
    clearTimeout(idleTimer);
    idleTimer = setTimeout(close, IDLE_CLOSE_MS);
  }

  function open() {
    session = ''; pin = ''; confirmRestart = 0;
    panel.hidden = false; onOpenChange(true);
    showPin('');
    bumpIdle();
  }

  function close() {
    clearTimeout(idleTimer);
    if (panel.hidden) return;
    if (session) void post({ action: 'service', op: 'logout', session });
    session = ''; pin = '';
    panel.hidden = true; card.replaceChildren(); onOpenChange(false);
  }

  // -- PIN -------------------------------------------------------------------
  function showPin(message) {
    const title = element('h1', 'service-title', 'Меню персоналу');
    const hint = element('p', 'service-hint', 'Введіть PIN викладача');
    const dots = element('div', 'pin-dots');
    dots.setAttribute('aria-label', `Введено ${pin.length} з ${PIN_LENGTH} цифр`);
    for (let i = 0; i < PIN_LENGTH; i++) dots.append(element('span', i < pin.length ? 'pin-dot filled' : 'pin-dot'));
    const error = element('p', 'service-error', message); error.hidden = !message; error.setAttribute('role', 'alert');
    const pad = element('div', 'pin-pad');
    for (const key of ['1', '2', '3', '4', '5', '6', '7', '8', '9', 'back', '0', 'cancel']) {
      const label = key === 'back' ? '⌫' : key === 'cancel' ? 'Скасувати' : key;
      const button = element('button', key.length === 1 ? 'pin-key' : 'pin-key pin-key-aux', label);
      button.type = 'button';
      if (key === 'back') button.setAttribute('aria-label', 'Стерти цифру');
      button.disabled = busy;
      button.addEventListener('click', () => pressKey(key));
      pad.append(button);
    }
    card.replaceChildren(title, hint, dots, error, pad);
  }

  async function pressKey(key) {
    if (busy) return;
    if (key === 'cancel') return close();
    if (key === 'back') { pin = pin.slice(0, -1); return showPin(''); }
    if (pin.length >= PIN_LENGTH) return;
    pin += key;
    showPin('');
    if (pin.length < PIN_LENGTH) return;
    busy = true; showPin('');
    const result = await post({ action: 'service_login', pin });
    busy = false; pin = '';
    if (result?.ok && result.session) { session = result.session; showMenu(result.status ?? {}, ''); }
    else showPin(REASONS[result?.reason] ?? 'Стійка не відповіла. Спробуйте ще раз.');
  }

  // -- меню ------------------------------------------------------------------
  function showMenu(status, message) {
    const title = element('h1', 'service-title', 'Меню персоналу');
    const facts = element('dl', 'service-facts');
    const row = (term, value) => facts.append(element('dt', '', term), element('dd', '', value));
    row('Зв’язок із CRM', status.crm === null || status.crm === undefined ? 'не налаштовано' : status.crm ? 'є' : 'немає');
    row('Принтери', status.printers ? 'через цю стійку' : 'вимкнено');
    row('Екран', screenText(status));
    if (status.release) row('Версія', status.release);
    const note = element('p', 'service-hint', message); note.hidden = !message; note.setAttribute('role', 'status');

    const actions = element('div', 'service-actions');
    const button = (label, cls, handler) => {
      const b = element('button', cls, label); b.type = 'button'; b.disabled = busy;
      b.addEventListener('click', handler); actions.append(b); return b;
    };
    button('Вимкнути екран', 'primary-button', () => run('screen_off'));
    if (status.screen && status.screen !== 'auto') button('Екран — за розкладом', 'secondary-button', () => run('screen_auto'));
    const restart = button(confirmRestart ? 'Точно перезапустити?' : 'Перезапустити кіоск', 'secondary-button', () => {
      if (!confirmRestart) { confirmRestart = setTimeout(() => { confirmRestart = 0; void refresh(); }, 4000); showMenu(status, ''); return; }
      clearTimeout(confirmRestart); confirmRestart = 0; run('restart');
    });
    if (confirmRestart) restart.classList.add('danger');
    button('Закрити', 'secondary-button', close);
    const foot = element('p', 'service-foot', 'Стійка лишається ввімкненою: через неї працюють 3D-принтери й зв’язок із CRM. Чорний екран будить дотик.');
    card.replaceChildren(title, facts, note, actions, foot);
  }

  async function refresh() {
    if (!session) return;
    const result = await post({ action: 'service', op: 'status', session });
    if (result?.ok) showMenu(result.status ?? {}, '');
    else if (result?.reason === 'session') { session = ''; showPin(REASONS.session); }
  }

  async function run(op) {
    if (busy || !session) return;
    busy = true;
    const result = await post({ action: 'service', op, session });
    busy = false;
    if (result?.ok) {
      session = '';   // дія закриває сеанс на стійці
      close();
      return;
    }
    if (result?.reason === 'session') { session = ''; showPin(REASONS.session); return; }
    void refresh();
  }

  return { get open() { return !panel.hidden; }, close };
}

function screenText(status) {
  if (status.screen === 'off') return 'вимкнено вручну';
  if (status.screen === 'on') return 'увімкнено вручну';
  if (status.screen_by_schedule) return 'вимкнено за розкладом';
  return status.open_now === false ? 'за розкладом (зараз неробочі години)' : 'за розкладом';
}
