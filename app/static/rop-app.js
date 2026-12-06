"use strict";

/* Дашборд руководителя продаж: вход по ключу, KPI, заявки HITL,
   неоплаченные заказы, диалоги, чат РОПа и логи внешних вызовов. */

const KEY_STORE = "rop.adminKey";
const OPERATOR_STORE = "rop.operatorSecret";
const TENANT_STORE = "overnight_rop_tenant";
const ROP_PREFIX = "rop-";
const AUTO_REFRESH_MS = 10000;
const CHAT_TIMEOUT_MS = 100000;

const STATUS_LABELS = {
  pending_approval: "ожидает решения",
  failed: "с ошибкой",
  executed: "исполнена",
  rejected: "отклонена",
  paid: "оплачен",
  pending_payment: "ждёт оплаты",
  cancelled: "отменён",
};

const RESOLUTION_LABELS = {
  refund: "возврат",
  extra_payment: "доплата",
  no_payment: "без оплаты",
};

const ROLE_LABELS = { user: "Клиент", assistant: "Агент", tool: "Инструмент" };

const UNIT_LABELS = { pi: "шт", sq: "м²", cu: "м³" };

const state = {
  loggedIn: false,
  dashboard: null,
  sessions: [],
  selectedSession: null,
  requestStatus: "pending_approval",
  logs: [],
  logService: "",
  logStatus: "",
  activeTab: "requests",
  autoTimer: null,
  ropSessionId: null,
  ropSessionIds: new Map(),
  chatBusy: false,
  loading: false,
  demoMode: false,
  msStatus: null,
  msError: null,
  requestsSignature: null,
  requests: null,
  /* История возвратов по заказу — внешний вызов REST; кэшируем, чтобы
   * перерисовка списка заявок не дёргала ЮKassa каждый раз. */
  refundsCache: new Map(),
  pendingRefresh: false,
  sessionDetailSignature: null,
  tenants: [],
  tenantsById: {},
  defaultTenantId: null,
  activeTenantId: null,
};

const els = {};

const moneyFmt = new Intl.NumberFormat("ru-RU", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});
const numFmt = new Intl.NumberFormat("ru-RU");
const wholeFmt = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 });

/* ---------- helpers ---------- */

function $(selector, root) {
  return (root || document).querySelector(selector);
}

function el(tag, opts, children) {
  const node = document.createElement(tag);
  const options = opts || {};
  if (options.className) node.className = options.className;
  if (options.text !== undefined && options.text !== null) {
    node.textContent = String(options.text);
  }
  if (options.attrs) {
    Object.entries(options.attrs).forEach(([key, value]) => {
      if (value === undefined || value === null || value === false) return;
      if (key === "value") node.value = value;
      else if (key === "checked") node.checked = Boolean(value);
      else node.setAttribute(key, String(value));
    });
  }
  if (options.on) {
    Object.entries(options.on).forEach(([event, handler]) => {
      node.addEventListener(event, handler);
    });
  }
  const list = Array.isArray(children) ? children : children === undefined ? [] : [children];
  list.forEach((child) => {
    if (child === null || child === undefined || child === false) return;
    if (typeof child === "string" || typeof child === "number") {
      node.appendChild(document.createTextNode(String(child)));
    } else {
      node.appendChild(child);
    }
  });
  return node;
}

function money(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  /* Целые суммы — без копеек: «48 180 ₽» вместо «48 180,00 ₽». */
  const text = Number.isInteger(number)
    ? wholeFmt.format(number)
    : moneyFmt.format(number);
  return `${text} ₽`;
}

function num(value) {
  const number = Number(value);
  return Number.isFinite(number) ? numFmt.format(number) : "—";
}

function pct(ratio) {
  const number = Number(ratio);
  if (!Number.isFinite(number)) return "—";
  const rounded = Math.round(number * 1000) / 10;
  return `${String(rounded).replace(".", ",")}%`;
}

function shortId(value) {
  const text = value === undefined || value === null ? "" : String(value);
  if (!text) return "—";
  /* Длинный UUID нечитаем — оставляем короткий номер. Человеческие
   * идентификаторы (demo-…) показываем целиком. */
  if (/^[0-9a-f]{24,}$/i.test(text)) return text.slice(0, 8);
  return text;
}

/* Номер заказа для РОПа: без служебных префиксов демо-данных.
 * demo-order-paid-0001 → 0001, DEMO-53e0ab75 → 53e0ab75. */
function shortOrder(value) {
  let text = value === undefined || value === null ? "" : String(value);
  if (!text) return "—";
  text = text.replace(/^(?:demo-order-|demo-tiles-|demo-|DEMO-)/, "");
  text = text.replace(/^(?:paid-|pending-)/, "");
  return text || "—";
}

function dash(value) {
  if (value === undefined || value === null) return "—";
  const text = String(value);
  return text.trim() ? text : "—";
}

function statusLabel(status) {
  return STATUS_LABELS[status] || (status ? String(status) : "—");
}

/* Статус заказа с учётом частичной оплаты: «оплачен» при остатке вводит в
 * заблуждение — это депозит. */
function orderStatusLabel(order) {
  const status = String((order && order.status) || "");
  const remaining = Number(order && order.remaining_rub);
  if (status === "paid" && Number.isFinite(remaining) && remaining > 0) {
    return "депозит внесён";
  }
  return statusLabel(status);
}

function unitLabel(unit) {
  const key = String(unit || "");
  return UNIT_LABELS[key] || dash(key);
}

/* Убираем из реплик агента внутренние артикулы и длинные UUID: для РОПа
 * это шум, договорённость должна читаться как разговор. */
function cleanAgentText(text) {
  return String(text == null ? "" : text)
    .replace(/\b[0-9a-f]{32}\b/gi, (uuid) => uuid.slice(0, 8))
    .replace(/\s*\([A-Z]{2,}-[A-Z0-9]+(?:-[A-Z0-9]+)*\)/g, "")
    .replace(/\b(?:DECK|PLANED|BEAM|SCREW|PAINT|ANTISEPTIC|BRUSHING|THERMO|TILE|GLUE|GROUT|LEVEL)-[A-Z0-9]+(?:-[A-Z0-9]+)*\b/g, "")
    .replace(/[ \t]{2,}/g, " ")
    .replace(/[ \t]+([.,;:!?])/g, "$1")
    /* Битые знаки после вырезания артикулов: пробел перед пунктуацией,
     * двойная пунктуация, запятая перед точкой, двойные пробелы. */
    .replace(/\s+([,;:.!?])/g, "$1")
    .replace(/([,;:])\s*([,;:])/g, "$1")
    .replace(/[,;:]\s*\./g, ".")
    .replace(/\s{2,}/g, " ")
    .trim();
}

function fmtDateTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function fmtDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function fmtTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
}

/* Время в московской зоне: резервы и обещания поставки привязаны к МСК. */
function fmtMoscow(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  try {
    return date.toLocaleTimeString("ru-RU", {
      hour: "2-digit",
      minute: "2-digit",
      timeZone: "Europe/Moscow",
    });
  } catch (error) {
    return fmtTime(value);
  }
}

function fmtAge(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  let minutes = Math.max(0, Math.round((Date.now() - date.getTime()) / 60000));
  const days = Math.floor(minutes / 1440);
  minutes -= days * 1440;
  const hours = Math.floor(minutes / 60);
  minutes -= hours * 60;
  if (days > 0) return `${days} д ${hours} ч`;
  if (hours > 0) return `${hours} ч ${minutes} мин`;
  return `${minutes} мин`;
}

function isHttpUrl(value) {
  if (typeof value !== "string") return false;
  try {
    const parsed = new URL(value);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch (error) {
    return false;
  }
}

function linkNode(title, url) {
  return el("a", {
    text: title,
    attrs: { href: url, target: "_blank", rel: "noopener noreferrer" },
  });
}

function safeJson(value, limit) {
  if (value === undefined || value === null) return "—";
  let text;
  try {
    text = JSON.stringify(value);
  } catch (error) {
    text = String(value);
  }
  if (typeof text !== "string") text = String(text);
  return limit && text.length > limit ? `${text.slice(0, limit)}…` : text;
}

/* ---------- toasts & banner ---------- */

function toast(message, kind, detail) {
  if (!els.toasts) return;
  const node = el("div", { className: `toast toast-${kind || "info"}`, text: message });
  if (detail) node.appendChild(el("div", { className: "toast-detail", text: String(detail) }));
  els.toasts.appendChild(node);
  setTimeout(() => {
    node.classList.add("toast-out");
    setTimeout(() => node.remove(), 300);
  }, 5200);
}

function showBanner(text) {
  if (!els.banner) return;
  els.banner.textContent = text;
  els.banner.classList.remove("hidden");
}

function hideBanner() {
  if (!els.banner) return;
  els.banner.classList.add("hidden");
  els.banner.textContent = "";
}

/* ---------- API ---------- */

class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `Ошибка ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

async function parseDetail(response) {
  try {
    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      const data = await response.json();
      if (data && typeof data.detail === "string") return data.detail;
      if (data && data.detail !== undefined) return safeJson(data.detail, 300);
      return safeJson(data, 300);
    }
    const text = await response.text();
    return text.slice(0, 300) || `HTTP ${response.status}`;
  } catch (error) {
    return `HTTP ${response.status}`;
  }
}

async function api(path, opts) {
  const options = opts || {};
  const headers = {};
  const key = sessionStorage.getItem(KEY_STORE);
  if (key) headers["X-Admin-Key"] = key;
  // Необязательный секрет оператора: нужен для сброса/ночного сида, когда
  // на сервере задан APP_OPERATOR_SECRET. Хранится вместе с ключом.
  const operatorSecret = sessionStorage.getItem(OPERATOR_STORE);
  if (operatorSecret) headers["X-Operator-Secret"] = operatorSecret;
  let body;
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }
  const init = { method: options.method || "GET", headers: headers };
  if (body !== undefined) init.body = body;
  if (options.signal) init.signal = options.signal;

  let response;
  try {
    response = await fetch(path, init);
  } catch (error) {
    if (error && error.name === "AbortError") throw error;
    throw new ApiError(0, "нет связи с сервером");
  }

  if (response.status === 401) {
    if (!options.allow401 && !options.noLogout) {
      logout("Сессия истекла — войдите заново.");
      throw new ApiError(401, "неверный ключ менеджера");
    }
    // Без логаута (демо-дашборд, сид/сброс) показываем реальный текст сервера:
    // 401 здесь часто про секрет оператора, а не про ключ менеджера.
    throw new ApiError(401, await parseDetail(response));
  }
  if (response.status === 503) {
    const detail = await parseDetail(response);
    // 503 бывает двух видов: нет ключа администратора на сервере (закрыты
    // все управляющие эндпоинты) и недоступность внешнего сервиса в
    // бизнес-эндпоинте (возвраты, синк платежа). Баннер — только про ключ;
    // остальное вызывающий код показывает тостом из `detail`.
    const adminKeyMissing = /ключ администратора/i.test(detail);
    if (adminKeyMissing) {
      showBanner("На сервере не задан MANAGER_API_KEY — управляющие эндпоинты закрыты.");
    }
    const error = new ApiError(503, detail);
    error.adminKeyMissing = adminKeyMissing;
    throw error;
  }
  if (!response.ok) {
    throw new ApiError(response.status, await parseDetail(response));
  }
  if (response.status === 204) return null;
  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) return response.json();
  return response.text();
}

/* ---------- auth ---------- */

function handleLoadError(error, silent, message) {
  if (!error || error.status === 401) return;
  // Нет ключа на сервере — баннер уже показан в `api`.
  if (error.status === 503 && error.adminKeyMissing) return;
  if (silent) return;
  toast(message, "error", error.detail || error.message);
}

async function attemptLogin(key) {
  let response;
  try {
    response = await fetch(withTenant("/api/rop/dashboard"), { headers: { "X-Admin-Key": key } });
  } catch (error) {
    return { ok: false, message: "Нет связи с сервером — проверьте, что сервер запущен." };
  }
  if (response.status === 200) return { ok: true };
  if (response.status === 401) return { ok: false, message: "Неверный ключ" };
  if (response.status === 503) {
    return {
      ok: false,
      message: "На сервере не задан MANAGER_API_KEY — управляющие эндпоинты закрыты",
    };
  }
  const detail = await parseDetail(response);
  return { ok: false, message: `Не удалось войти (${response.status}): ${detail}` };
}

function showLogin(message) {
  els.app.classList.add("hidden");
  els.loginScreen.classList.remove("hidden");
  if (els.demoBadge) els.demoBadge.classList.add("hidden");
  els.loginError.textContent = message || "";
  els.adminKey.value = "";
  els.adminKey.focus();
}

function enterApp() {
  els.loginScreen.classList.add("hidden");
  els.app.classList.remove("hidden");
  els.loginError.textContent = "";
  state.loggedIn = true;
}

/* Демо-режим: сервер открыл админ-роуты без ключа (APP_DEMO_OPEN_DASHBOARD=1).
   Включаем только после успешной пробы запросом без X-Admin-Key — никаких
   хардкод-ключей в JS и никакого обхода fail-closed при выключенном флаге. */
function enterDemo() {
  state.demoMode = true;
  state.loggedIn = true;
  els.loginScreen.classList.add("hidden");
  els.app.classList.remove("hidden");
  els.loginError.textContent = "";
  if (els.demoBadge) els.demoBadge.classList.remove("hidden");
  // «Выйти» в демо-режиме просто перезагружает страницу (см. bindEvents).
}

async function probeOpenDashboard() {
  // Проба не должна подвешивать вход: медленный ответ не блокирует UI дольше
  // таймаута — по истечении считаем, что демо-режим не подтверждён.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 4000);
  try {
    /* Лёгкий роут вместо тяжёлого дашборда: он тоже закрыт `_require_admin`,
     * поэтому 200 без ключа однозначно означает открытый демо-режим. */
    const response = await fetch("/api/rop/escalations?status=open", {
      headers: { Accept: "application/json" },
      signal: controller.signal,
    });
    // 200 без заголовков = сервер в открытом демо-режиме; 401/503 = обычный
    // вход. Сеть недоступна или таймаут — тоже обычный вход.
    return response.status === 200;
  } catch (error) {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

function logout(message) {
  sessionStorage.removeItem(KEY_STORE);
  sessionStorage.removeItem(OPERATOR_STORE);
  state.loggedIn = false;
  state.dashboard = null;
  state.sessions = [];
  state.selectedSession = null;
  state.logs = [];
  state.ropSessionId = null;
  if (state.ropSessionIds) state.ropSessionIds.clear();
  state.requestsSignature = null;
  state.pendingRefresh = false;
  state.sessionDetailSignature = null;
  stopAutoRefresh();
  if (els.autoRefresh) els.autoRefresh.checked = false;
  hideBanner();
  showLogin(message);
}

/* ---------- KPI ---------- */

function errorCount(byStatus) {
  if (!byStatus || typeof byStatus !== "object") return 0;
  return Object.entries(byStatus).reduce((total, [status, count]) => {
    return status === "ok" ? total : total + (Number(count) || 0);
  }, 0);
}

function renderKpis(dashboard) {
  const data = dashboard || {};
  const funnel = data.funnel || {};
  const stats = data.call_stats || {};
  const errors = errorCount(stats.by_status);
  const pending = Array.isArray(data.pending_hitl) ? data.pending_hitl.length : 0;

  /* Заявки на подтверждение — первое, что ищет РОП утром: где нужно
   * решение человека. Счётчик стоит вместо технической плитки Fallback. */
  const cards = [
    {
      label: "Заявки на решение",
      value: num(pending),
      sub: pending > 0 ? "ждут подтверждения" : "всё решено",
      tone: pending > 0 ? "warn" : "ok",
    },
    { label: "Ждут оплаты", value: num(funnel.pending_orders) },
    {
      label: "Депозиты",
      value: money(funnel.deposits_received_rub),
      sub: "за 24 ч",
    },
    {
      label: "Остаток к оплате",
      value: money(funnel.remaining_due_rub),
      sub: "по оплаченным за 24 ч",
    },
    {
      label: "Активные резервы",
      value:
        state.msStatus && state.msStatus.active_reservations !== undefined
          ? num(state.msStatus.active_reservations)
          : "—",
      sub:
        state.msStatus && state.msStatus.active_reservations !== undefined
          ? "в резерве"
          : "нет данных",
    },
    {
      label: "Ошибки внешних вызовов",
      value: num(errors),
      sub: errors > 0 ? "за 24 ч" : "нет",
      tone: errors > 0 ? "warn" : "ok",
    },
  ];

  els.kpi.replaceChildren(
    ...cards.map((card) =>
      el("div", { className: `kpi ${card.tone || ""}` }, [
        el("div", { className: "kpi-label", text: card.label }),
        el("div", { className: "kpi-value", text: card.value }),
        card.sub ? el("div", { className: "kpi-sub", text: card.sub }) : null,
      ])
    )
  );
}

function renderFunnel(funnel) {
  const data = funnel || {};
  const conversion = data.conversion || {};
  const steps = [
    { label: "Диалоги", value: Number(data.dialogs) || 0, conv: null },
    { label: "Корзина", value: Number(data.with_cart) || 0, conv: conversion.dialog_to_cart },
    { label: "Заказы", value: Number(data.orders) || 0, conv: conversion.dialog_to_order },
    {
      label: "Оплачено",
      value: Number(data.paid_orders) || 0,
      conv: conversion.order_to_paid,
      note: money(data.paid_total_rub),
    },
  ];
  const base = Math.max(...steps.map((step) => step.value), 1);

  const nodes = [];
  steps.forEach((step, index) => {
    if (index > 0) {
      /* Разделитель между строками: стрелка вниз + конверсия шага. */
      nodes.push(
        el("div", { className: "funnel-link" }, [
          el("span", { className: "funnel-arrow" }),
          el("span", { className: "funnel-conv", text: pct(step.conv) }),
        ])
      );
    }
    const width = Math.max(step.value > 0 ? 6 : 0, Math.round((step.value / base) * 100));
    nodes.push(
      el("div", { className: "funnel-step" }, [
        el("div", { className: "funnel-row" }, [
          el("span", { className: "funnel-step-label", text: step.label }),
          el("span", { className: "funnel-step-value", text: num(step.value) }),
        ]),
        step.note
          ? el("div", { className: "funnel-step-note", text: step.note })
          : null,
        el("div", { className: "funnel-track" }, [
          el("div", { className: "funnel-fill", attrs: { style: `width:${width}%` } }),
        ]),
      ])
    );
  });
  els.funnel.replaceChildren(...nodes);
}

/* ---------- МойСклад и быстрые действия РОПа ---------- */

function metricNode(label, value) {
  return el("div", { className: "quick-metric" }, [
    el("div", { className: "quick-metric-label", text: label }),
    el("div", { className: "quick-metric-value", text: value }),
  ]);
}

/* Бейдж состояния — в шапке карточки, рядом со временем обновления. */
function renderMoyskladStatus(data) {
  if (!els.msStatus) return;
  if (!data) {
    els.msStatus.textContent = "";
    els.msStatus.className = "status-pill hidden";
    return;
  }
  let statusText = "Состояние неизвестно";
  let statusClass = "";
  if (!data.configured) {
    statusText = "Не подключён";
  } else if (data.healthy === true) {
    statusText = "Подключён";
    statusClass = "status-paid";
  } else if (data.healthy === false) {
    statusText = "Недоступен";
    statusClass = "status-failed";
  }
  els.msStatus.textContent = statusText;
  els.msStatus.className = `status-pill ${statusClass}`.trim();
}

/* Единое представление статуса МойСклад — и для карточки, и для ответа агента. */
function buildMoyskladView(data) {
  const source = data || {};
  const nodes = [];
  if (source.message && source.healthy !== true) {
    nodes.push(el("p", { className: "muted small", text: String(source.message) }));
  }

  const orders = source.orders || {};
  /* Компактный статус синхронизации: активные резервы уже есть в KPI,
   * «Не настроено» читается как непонятный код — говорим «Не отправлено
   * на склад»: это нормальное состояние, а не ошибка. */
  nodes.push(
    el("div", { className: "quick-totals" }, [
      metricNode("Синхронизировано", num(orders.synced || 0)),
      metricNode("С ошибкой", num(orders.failed || 0)),
      metricNode("Не отправлено на склад", num(orders.not_configured || 0)),
    ])
  );

  /* Поясняем статус честно: при подключённом складе «не отправлено» — это
   * старые заказы, а без склада — нормальный локальный режим. */
  if (Number(orders.not_configured) > 0) {
    nodes.push(
      el("p", {
        className: "muted small",
        text: source.configured
          ? "Заказы, созданные до подключения склада, остались локальными — новые уходят в МойСклад."
          : "Склад не подключён: заказы остаются локальными — это нормально, ошибки нет.",
      })
    );
  }
  if (Number(orders.failed) > 0) {
    nodes.push(
      el("p", {
        className: "small",
        attrs: { style: "color:var(--amber)" },
        text: "Есть заказы с ошибкой отправки на склад.",
      })
    );
  }

  const recent = Array.isArray(source.recent_orders) ? source.recent_orders.slice(0, 3) : [];
  if (recent.length) {
    const table = el("table", { className: "table" });
    /* Номер заказа ведёт прямо в МойСклад: РОП сразу открывает документ. */
    const orderCell = (row) => {
      const title = dash(row.name || row.id);
      if (!row.id) return el("span", { className: "mono", text: title });
      const url = `https://online.moysklad.ru/app/#customerorder/edit?id=${encodeURIComponent(
        row.id
      )}`;
      return el("a", {
        className: "mono",
        text: title,
        attrs: { href: url, target: "_blank", rel: "noopener noreferrer" },
      });
    };
    buildTable(
      table,
      ["Заказ МойСклад", "Сумма", "Дата"],
      recent.map((row) => [orderCell(row), money(row.sum), fmtDateTime(row.moment)])
    );
    nodes.push(el("div", { className: "table-wrap" }, [table]));
  } else if (source.configured) {
    nodes.push(el("p", { className: "muted small", text: "Свежих заказов нет." }));
  }
  return nodes;
}

function renderMoysklad() {
  if (!els.msBody) return;
  if (state.msError) {
    els.msBody.replaceChildren(
      el("p", { className: "muted", text: `МойСклад недоступен: ${state.msError}` })
    );
  } else if (!state.msStatus) {
    els.msBody.replaceChildren(el("p", { className: "muted", text: "Загрузка…" }));
  } else {
    els.msBody.replaceChildren(...buildMoyskladView(state.msStatus));
  }
  renderMoyskladStatus(state.msError ? null : state.msStatus);
  if (els.msTs) {
    els.msTs.textContent = state.msStatus ? `обновлено ${fmtTime(new Date().toISOString())}` : "";
  }
}

async function loadMoyskladStatus(silent) {
  // Статус МойСклад — внешний сервис: ограничиваем ожидание, чтобы его
  // медленность не задерживала отрисовку остального дашборда.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 8000);
  try {
    const data = await api(withTenant("/api/moysklad/status"), { signal: controller.signal });
    state.msStatus = data;
    state.msError = null;
    renderMoysklad();
    if (state.dashboard) renderKpis(state.dashboard);
  } catch (error) {
    if (error && error.name === "AbortError") {
      state.msError = "сервис не ответил вовремя";
    } else {
      state.msError = error.detail || error.message || "не удалось получить статус";
    }
    renderMoysklad();
    handleLoadError(error, silent, "МойСклад недоступен");
  } finally {
    clearTimeout(timer);
  }
}

/* Компактная сводка по структурированному результату инструмента — прямо
 * в чат, без отдельной панели быстрых действий. */
function appendStructuredSummary(response) {
  const trace = response && Array.isArray(response.tool_trace) ? response.tool_trace : [];
  const reconEntry = trace.find((item) => item && item.tool === "reconcile_night_finance");
  if (reconEntry && reconEntry.result && !reconEntry.result.error) {
    const result = reconEntry.result;
    const recon = result.reconciliation || {};
    const totals = recon.totals || {};
    if (result.payments_error || recon.payments_available === false) {
      chatBubble(
        "system",
        `Сверка недоступна: ${
          result.payments_error || "платёжный сервис не отдал список платежей"
        }`
      );
    } else {
      const matched = Array.isArray(recon.matched) ? recon.matched.length : 0;
      const withoutPayment = Array.isArray(recon.local_without_payment)
        ? recon.local_without_payment.length
        : 0;
      const unlinked = Array.isArray(recon.unlinked_payments)
        ? recon.unlinked_payments.length
        : 0;
      const reserves = totals.active_reservations || {};
      chatBubble(
        "system",
        `Сверено: совпало ${num(matched)}, без платежа ${num(withoutPayment)}, ` +
          `платежей без заказа ${num(unlinked)} · депозиты ${money(
            totals.deposits_received_rub
          )} · остаток ${money(totals.remaining_due_rub)} · резервы ${num(
            reserves.count || 0
          )} (${num(reserves.pieces || 0)} шт)`
      );
    }
  }
  const msEntry = trace.find((item) => item && item.tool === "get_moysklad_status");
  if (msEntry && msEntry.result && !msEntry.result.error) {
    const status = msEntry.result;
    const stateText = !status.configured
      ? "не подключён"
      : status.healthy
        ? "подключён"
        : "недоступен";
    chatBubble(
      "system",
      `МойСклад: ${stateText} · активных резервов ${num(status.active_reservations || 0)}`
    );
  }
}

/* ---------- dashboard load ---------- */

async function loadDashboard(silent) {
  let dashboard;
  try {
    dashboard = await api(withTenant("/api/rop/dashboard"));
  } catch (error) {
    handleLoadError(error, silent, "Не удалось загрузить дашборд");
    return;
  }
  state.dashboard = dashboard;
  hideBanner();
  renderKpis(dashboard);
  renderFunnel(dashboard.funnel);
  renderUnpaid(dashboard);
  updateRequestBadge(dashboard.pending_hitl);
  renderEscalations(dashboard.escalations);
  updateEscalationBadge(dashboard.escalations_open);
  if (state.activeTab === "logs") renderStatusCounters();
}

function updateRequestBadge(pending) {
  const count = Array.isArray(pending) ? pending.length : 0;
  if (!els.tabRequestsBadge) return;
  if (count > 0) {
    els.tabRequestsBadge.textContent = `⚠${count}`;
    els.tabRequestsBadge.classList.remove("hidden");
  } else {
    els.tabRequestsBadge.textContent = "";
    els.tabRequestsBadge.classList.add("hidden");
  }
}

/* ---------- escalations ---------- */

/* ---------- tenants ---------- */

/* Понятное имя магазина из публичного `/api/tenants` с мягким откатом на id. */
function tenantLabel(tenantId) {
  const key = String(tenantId || "");
  const item = state.tenantsById[key];
  if (item) return item.brand_name || item.display_name || key;
  return key || "—";
}

/* Добавить `tenant` к URL, сохранив существующую query-строку. */
function withTenant(url) {
  const tenantId = state.activeTenantId;
  if (!tenantId) return url;
  const separator = url.includes("?") ? "&" : "?";
  return `${url}${separator}tenant=${encodeURIComponent(tenantId)}`;
}

async function loadTenants() {
  try {
    const response = await fetch("/api/tenants", {
      headers: { Accept: "application/json" },
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    const list = data && Array.isArray(data.tenants) ? data.tenants : [];
    state.tenants = list;
    state.tenantsById = {};
    list.forEach((tenant) => {
      if (tenant && tenant.tenant_id) state.tenantsById[tenant.tenant_id] = tenant;
    });
    state.defaultTenantId =
      (data && data.default_tenant_id) || (list[0] && list[0].tenant_id) || null;
  } catch (error) {
    state.tenants = [];
    state.tenantsById = {};
    state.defaultTenantId = null;
  }
}

function resolveActiveTenantId() {
  const known = state.tenantsById;
  let fromUrl = null;
  try {
    fromUrl = new URL(window.location.href).searchParams.get("tenant");
  } catch (error) {
    fromUrl = null;
  }
  let stored = null;
  try {
    stored = localStorage.getItem(TENANT_STORE);
  } catch (error) {
    stored = null;
  }
  const candidates = [fromUrl, stored, state.defaultTenantId];
  for (const candidate of candidates) {
    if (candidate && known[candidate]) return candidate;
  }
  const first = state.tenants[0];
  if (first) return first.tenant_id;
  return fromUrl || stored || state.defaultTenantId || null;
}

/* Обновить `?tenant=` в адресной строке, сохранив остальные параметры. */
function updateUrlTenant(tenantId) {
  try {
    const url = new URL(window.location.href);
    if (url.searchParams.get("tenant") === String(tenantId)) return;
    url.searchParams.set("tenant", String(tenantId));
    history.replaceState(null, "", url.toString());
  } catch (error) {
    /* replaceState недоступен — не критично. */
  }
}

function renderTenantSwitch() {
  if (!els.tenantSwitch) return;
  const list = state.tenants;
  if (list.length <= 1) {
    els.tenantSwitch.replaceChildren();
    els.tenantSwitch.classList.add("hidden");
    return;
  }
  els.tenantSwitch.classList.remove("hidden");
  els.tenantSwitch.replaceChildren(
    ...list.map((tenant) => {
      const id = tenant.tenant_id;
      const isActive = id === state.activeTenantId;
      const pill = el("button", {
        className: `tenant-pill${isActive ? " is-active" : ""}`,
        text: tenantLabel(id),
        attrs: {
          type: "button",
          "aria-pressed": isActive ? "true" : "false",
          "data-tenant": id,
          title: tenant.tagline || tenant.display_name || id,
        },
      });
      pill.addEventListener("click", () => switchTenant(id));
      return pill;
    })
  );
}

function renderBrandSub() {
  if (!els.brandSub) return;
  els.brandSub.textContent = state.activeTenantId ? tenantLabel(state.activeTenantId) : "";
}

/* Сброс состояния панели при переключении магазина: данные и диалоги
   разных магазинов не должны смешиваться в одном экране. */
function resetTenantView() {
  state.dashboard = null;
  state.sessions = [];
  state.selectedSession = null;
  state.sessionDetailSignature = null;
  state.msStatus = null;
  state.msError = null;
  state.requestsSignature = null;
  state.requests = null;
  state.refundsCache = new Map();
  state.pendingRefresh = false;
  if (els.chatLog) els.chatLog.replaceChildren();
  if (els.sessionDetail) {
    els.sessionDetail.replaceChildren(
      el("p", { className: "muted", text: "Выберите диалог слева." })
    );
  }
  if (els.sessionList) {
    els.sessionList.replaceChildren(el("p", { className: "muted", text: "Загрузка…" }));
  }
  if (els.kpi) els.kpi.replaceChildren();
  if (els.funnel) els.funnel.replaceChildren();
  if (els.msBody) {
    els.msBody.replaceChildren(el("p", { className: "muted", text: "Загрузка…" }));
  }
}

/* Применить активный магазин: тема, пилюля, URL, подписи, чат-сессия. */
function applyTenant(tenantId) {
  const changed = state.activeTenantId !== tenantId;
  state.activeTenantId = tenantId;

  if (tenantId) {
    document.body.dataset.tenant = tenantId;
    try {
      localStorage.setItem(TENANT_STORE, tenantId);
    } catch (error) {
      /* localStorage недоступен — не критично. */
    }
    updateUrlTenant(tenantId);
  } else {
    delete document.body.dataset.tenant;
  }

  if (changed) {
    // Диалог РОПа у каждого магазина свой: поднимаем сохранённую сессию.
    state.ropSessionId = tenantId ? state.ropSessionIds.get(tenantId) || null : null;
    resetTenantView();
  }

  renderTenantSwitch();
  renderBrandSub();
}

async function switchTenant(tenantId) {
  if (!tenantId || tenantId === state.activeTenantId) return;
  applyTenant(tenantId);
  if (!state.loggedIn) return;
  await initialLoad();
}

function updateEscalationBadge(count) {
  const total = Number(count) || 0;
  if (els.escalationsCount) {
    els.escalationsCount.textContent = total > 0 ? `${num(total)} открыто` : "";
  }
  if (!els.tabEscalationsBadge) return;
  if (total > 0) {
    els.tabEscalationsBadge.textContent = String(total);
    els.tabEscalationsBadge.classList.remove("hidden");
  } else {
    els.tabEscalationsBadge.textContent = "";
    els.tabEscalationsBadge.classList.add("hidden");
  }
}

function renderEscalationCard(item) {
  const card = el("div", { className: "request-card pending" });
  card.appendChild(
    el("div", { className: "request-head" }, [
      el("div", { className: "request-title" }, [
        el("span", { className: "mono", text: `Эскалация ${shortId(item.escalation_id)}` }),
        el("span", { className: "status-pill status-pending_payment", text: "открыта" }),
        el("span", { className: "tag", text: dash(item.reason) }),
      ]),
      el("div", { className: "muted small", text: fmtDateTime(item.created_at) }),
    ])
  );

  card.appendChild(
    el("div", { className: "request-grid" }, [
      requestGridItem(
        "Сессия",
        el("span", { className: "mono small", text: dash(item.session_id) })
      ),
      requestGridItem(
        "Контакт",
        item.client_contact
          ? el("span", { className: "mono small", text: String(item.client_contact) })
          : el("span", { className: "muted", text: "—" })
      ),
      requestGridItem("Магазин", el("span", { text: tenantLabel(item.tenant_id) })),
      requestGridItem("Сводка", el("span", { text: dash(item.summary) })),
    ])
  );

  const closeBtn = el("button", {
    className: "btn btn-success",
    text: "Закрыть",
    attrs: { type: "button" },
  });
  closeBtn.addEventListener("click", () => resolveEscalation(item.escalation_id, closeBtn));
  card.appendChild(el("div", { className: "request-actions" }, [closeBtn]));
  return card;
}

function renderEscalations(list) {
  if (!els.escalationsList) return;
  const items = Array.isArray(list) ? list : [];
  if (!items.length) {
    els.escalationsList.replaceChildren(
      el("p", { className: "muted", text: "Открытых эскалаций нет." })
    );
    return;
  }
  els.escalationsList.replaceChildren(...items.map(renderEscalationCard));
}

async function resolveEscalation(escalationId, button) {
  if (button) button.disabled = true;
  try {
    await api(
      withTenant(
        `/api/rop/escalations/${encodeURIComponent(String(escalationId))}/resolve`
      ),
      { method: "POST", body: { note: "закрыто из панели" } }
    );
    toast("Эскалация закрыта", "success");
    await loadDashboard(true);
  } catch (error) {
    if (error.status === 401) return;
    toast("Не удалось закрыть эскалацию", "error", error.detail || error.message);
    if (button) button.disabled = false;
  }
}

/* ---------- tables ---------- */

function buildTable(table, headers, rows, emptyText) {
  table.replaceChildren();
  const thead = el("thead");
  const headRow = el("tr");
  headers.forEach((header) => headRow.appendChild(el("th", { text: header })));
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = el("tbody");
  if (!rows.length) {
    const emptyRow = el("tr");
    emptyRow.appendChild(
      el("td", {
        className: "empty",
        attrs: { colspan: String(headers.length) },
        text: emptyText || "Нет данных",
      })
    );
    tbody.appendChild(emptyRow);
  } else {
    rows.forEach((cells) => {
      const row = el("tr");
      cells.forEach((cell, index) => {
        row.appendChild(el("td", { className: index === 1 ? "num" : "" }, cell));
      });
      tbody.appendChild(row);
    });
  }
  table.appendChild(tbody);
}

function contactNode(name, contact) {
  const parts = [];
  if (name) parts.push(el("div", { text: String(name) }));
  if (contact) parts.push(el("div", { className: "mono small", text: String(contact) }));
  if (!parts.length) return el("span", { className: "muted", text: "—" });
  return el("div", {}, parts);
}

function paymentModeNode(mode) {
  /* Режим — это условия оплаты, статус — её состояние. Разные тексты,
   * чтобы подряд не висели два одинаковых бейджа «депозит». */
  if (mode === "deposit") return el("span", { className: "tag", text: "депозит от суммы" });
  if (mode === "full") return el("span", { className: "tag", text: "полная оплата" });
  return el("span", { className: "muted", text: "—" });
}

/* Номер заказа в МойСклад: короткий, со ссылкой на документ, если есть id. */
function msSyncNode(order) {
  const status = (order && order.ms_sync_status) || "not_configured";
  if (status === "synced") {
    const label = shortOrder(order.ms_order_name || order.order_id);
    const text = String(label).replace(/^#/, "");
    const msId = order && order.ms_order_id;
    if (msId) {
      const url = `https://online.moysklad.ru/app/#customerorder/edit?id=${encodeURIComponent(
        msId
      )}`;
      return el("a", {
        className: "status-pill status-paid",
        text,
        attrs: { href: url, target: "_blank", rel: "noopener noreferrer" },
      });
    }
    return el("span", { className: "status-pill status-paid", text });
  }
  if (status === "failed") {
    return el("span", {
      className: "status-pill status-sync_failed",
      text: "синхронизация не удалась",
    });
  }
  return el("span", { className: "status-pill", text: "не настроен" });
}

function orderPaymentNode(order) {
  const status = (order && order.status) || "";
  const remaining = Number(order && order.remaining_rub);
  const hasLink = isHttpUrl(order && order.confirmation_url);
  if (status === "paid" && Number.isFinite(remaining) && remaining > 0) {
    /* Ссылка депозитного платежа уже отработана — повторно по ней не
     * заплатить; остаток согласует менеджер. */
    return el("span", { className: "muted", text: "остаток — через менеджера" });
  }
  if (status === "pending_payment") {
    return hasLink
      ? linkNode("страница оплаты", order.confirmation_url)
      : el("span", { className: "muted", text: "страница оплаты" });
  }
  return el("span", { className: "muted", text: "—" });
}

function reservationNode(value) {
  if (!value) return el("span", { className: "muted", text: "—" });
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return el("span", { className: "muted", text: "—" });
  if (date.getTime() < Date.now()) {
    return el("span", {
      className: "status-pill status-sync_failed",
      text: `истёк ${fmtMoscow(value)} МСК`,
    });
  }
  return el("span", {
    className: "status-pill status-pending_payment",
    text: `до ${fmtMoscow(value)} МСК`,
  });
}

/* ---------- unpaid & queue ---------- */

function renderUnpaid(dashboard) {
  const data = dashboard || {};
  const unpaid = Array.isArray(data.unpaid) ? data.unpaid : [];
  const queue = Array.isArray(data.queue) ? data.queue : [];

  els.unpaidCount.textContent = num(unpaid.length);
  els.queueCount.textContent = num(queue.length);

  const unpaidRows = unpaid.map((item) => {
    const reminded = item.reminded;
    const reminderCell = reminded
      ? el("div", { className: "reminded-ok", text: `✅ напомнили ${fmtTime(item.last_reminder_at)}` })
      : el("span", { className: "muted", text: "ещё нет" });
    let payLink = el("span", { className: "muted", text: "—" });
    if (isHttpUrl(item.confirmation_url)) {
      payLink = linkNode("страница оплаты", item.confirmation_url);
    }
    return [
      el("span", { className: "mono", text: shortOrder(item.order_id) }),
      money(item.total_rub),
      contactNode(item.client_name, item.client_contact),
      fmtAge(item.created_at),
      reminderCell,
      payLink,
    ];
  });

  buildTable(
    els.unpaidTable,
    ["Заказ", "Сумма", "Контакт", "Возраст", "Напоминание", "Оплата"],
    unpaidRows
  );

  const queueRows = queue.map((item) => [
    el("span", { className: "mono", text: dash(item.id) }),
    el("span", { className: "mono", text: shortId(item.order_id) }),
    money(item.amount_rub),
    el("span", { className: "log-error", text: dash(item.last_error) }),
  ]);

  /* Пустую карточку сбоев не держим на экране: вместо неё короткая строка
   * внутри неоплаченных — спокойнее и не путается с заказами. */
  if (els.queueCard) els.queueCard.hidden = queue.length === 0;
  if (els.queueInline) els.queueInline.hidden = queue.length > 0;
  if (queue.length) {
    buildTable(els.queueTable, ["ID", "Заказ", "Сумма", "Ошибка"], queueRows);
  }
}

/* ---------- HITL requests ---------- */

function sessionsBySessionId() {
  const map = {};
  (state.sessions || []).forEach((session) => {
    if (session && session.session_id) map[session.session_id] = session;
  });
  return map;
}

function requestGridItem(label, valueNode) {
  return el("div", {}, [
    el("div", { className: "req-label", text: label }),
    el("div", { className: "req-value" }, valueNode),
  ]);
}

function renderRequestCard(request, sessionsMap) {
  const status = request.status || "";
  const session = sessionsMap[request.session_id] || null;
  const clientName = request.client_name || (session && session.client_name) || "";
  const clientContact = request.client_contact || (session && session.client_contact) || "";

  const card = el("div", {
    className: `request-card ${status === "pending_approval" ? "pending" : ""} ${
      status === "failed" ? "failed" : ""
    }`,
  });

  /* Заголовок — только идентификатор заказа и время: статус задаёт сам
   * список, повторять его бейджем и внутренним кодом заявки не нужно. */
  card.appendChild(
    el("div", { className: "request-head" }, [
      el("div", { className: "request-title" }, [
        el("span", { className: "mono", text: `Заказ ${shortOrder(request.order_id)}` }),
      ]),
      el("div", { className: "muted small", text: fmtDateTime(request.created_at) }),
    ])
  );

  const oldTotal = request.old_total_rub;
  const newTotal = request.new_total_rub;
  const delta = request.delta_rub;
  const deltaText =
    delta === undefined || delta === null
      ? "—"
      : `${Number(delta) > 0 ? "+" : ""}${money(delta)}`;

  const paidValue = el("span", { className: "muted", text: "…" });
  const paidItem = requestGridItem("Оплачено", paidValue);
  /* Деньги по заявке считаем отдельно от «изменения суммы заказа»: это
   * реальные деньги клиента — к возврату, к доплате или ничего. */
  const moneyLine = el("div", { className: "muted small" });

  card.appendChild(
    el("div", { className: "request-grid" }, [
      requestGridItem("Клиент", contactNode(clientName, clientContact)),
      requestGridItem("Причина", el("span", { text: dash(request.reason) })),
      requestGridItem(
        "Тип решения",
        el("span", {
          className: "tag",
          text: RESOLUTION_LABELS[request.resolution_type] || dash(request.resolution_type),
        })
      ),
      requestGridItem("Изменение заказа", el("span", { text: deltaText })),
      requestGridItem(
        "Итого по заказу",
        el("span", {}, [
          el("span", { className: "amount-was", text: money(oldTotal) }),
          el("span", { className: "amount-arrow", text: " → " }),
          el("span", { className: "amount-now", text: money(newTotal) }),
        ])
      ),
      paidItem,
    ])
  );
  card.appendChild(moneyLine);

  /* Оплачено берём из самой заявки; к заказу ходим только если поля нет. */
  const applyPaid = (paidRaw) => {
    const paid = Number(paidRaw);
    const known = Number.isFinite(paid);
    paidValue.textContent = known && paid > 0 ? money(paid) : known ? "не оплачен" : "—";
    paidValue.className = "";
    if (!known) {
      moneyLine.textContent = "";
      return;
    }
    const newAmount = Number(newTotal);
    if (!Number.isFinite(newAmount)) {
      moneyLine.textContent = "";
      return;
    }
    const paidAmount = paid > 0 ? paid : 0;
    const refund = Math.max(0, paidAmount - newAmount);
    const topUp = Math.max(0, newAmount - paidAmount);
    if (refund > 0) moneyLine.textContent = `Деньги по заявке: к возврату ${money(refund)}`;
    else if (topUp > 0) moneyLine.textContent = `Деньги по заявке: к доплате ${money(topUp)}`;
    else moneyLine.textContent = "Деньги по заявке: доплата не нужна";
  };

  const composition = requestCompositionNode(request);
  if (composition) {
    card.appendChild(composition);
  }

  if (request.paid_rub !== undefined && request.paid_rub !== null) {
    applyPaid(request.paid_rub);
  } else {
    api(`/api/orders/${encodeURIComponent(request.order_id)}`)
      .then((order) => applyPaid(order && order.paid_rub))
      .catch(() => applyPaid(undefined));
  }

  /* Возвраты по заказу — лениво и молча: для карточки-решения это полезный
   * контекст, но при недоступности сервиса ничего не показываем. */
  if (status === "pending_approval" || status === "failed") {
    loadRequestRefunds(request.order_id, card);
  }

  if (request.last_error) {
    card.appendChild(el("div", { className: "log-error", text: `Ошибка: ${request.last_error}` }));
  }
  if (request.decided_by) {
    const note = request.manager_note ? ` · ${request.manager_note}` : "";
    card.appendChild(
      el("div", {
        className: "muted small",
        text: `Решение: ${request.decided_by}${note}`,
      })
    );
  }

  const actionable = status === "pending_approval" || status === "failed";
  if (actionable) {
    const noteInput = el("input", {
      className: "input manager-note",
      attrs: { type: "text", placeholder: "Комментарий (необязательно)", autocomplete: "off" },
    });
    const approveBtn = el("button", {
      className: "btn btn-success",
      text: "Одобрить",
      attrs: { type: "button" },
    });
    /* «Отклонить» — контурная кнопка: не спорит по весу с основным решением. */
    const rejectBtn = el("button", {
      className: "btn btn-ghost btn-danger-ghost",
      text: "Отклонить",
      attrs: { type: "button" },
    });
    approveBtn.addEventListener("click", () =>
      decideRequest(request, "approve", card, noteInput, [approveBtn, rejectBtn])
    );
    rejectBtn.addEventListener("click", () =>
      decideRequest(request, "reject", card, noteInput, [approveBtn, rejectBtn])
    );

    card.appendChild(
      el("div", { className: "request-actions" }, [
        el("div", { className: "field" }, [noteInput]),
        approveBtn,
        rejectBtn,
      ])
    );
  }

  return card;
}

/* Состав правки: что было в заказе и что останется после решения.
 * Позиции сопоставляются по sku+длина; изменённые/добавленные подсвечены. */
function requestCompositionNode(request) {
  const oldItems = Array.isArray(request.old_items) ? request.old_items : [];
  const newItems = Array.isArray(request.proposed_items) ? request.proposed_items : [];
  if (!oldItems.length && !newItems.length) {
    return null;
  }
  /* Ключ позиции — артикул, длина и родительский артикул: у доски и её
   * покраски артикулы разные, а одинаковые позиции могут повторяться
   * (разные строки одной длины), поэтому сравниваем ещё и порядковый номер. */
  const keyOf = (item) => {
    const line = item.line || {};
    return `${item.sku || line.sku || ""}|${item.length_mm ?? ""}|${
      item.parent_sku || ""
    }`;
  };
  const groupOf = (items) => {
    const groups = new Map();
    items.forEach((item) => {
      const key = keyOf(item);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    });
    return groups;
  };
  const keyedOld = groupOf(oldItems);
  const keyedNew = groupOf(newItems);

  /* Строка изменилась, если у неё поменялось количество или сумма. */
  const sameLine = (a, b) => {
    const lineA = a.line || {};
    const lineB = b.line || {};
    const qtyA = Math.round(Number(lineA.quantity || 0) * 100) / 100;
    const qtyB = Math.round(Number(lineB.quantity || 0) * 100) / 100;
    const sumA = Math.round(Number(lineA.amount || 0) * 100) / 100;
    const sumB = Math.round(Number(lineB.amount || 0) * 100) / 100;
    return qtyA === qtyB && sumA === sumB;
  };

  const lineNode = (item, changed) => {
    const line = item.line || {};
    const name = String(line.description || item.sku || "Позиция");
    const qty = Number(line.quantity);
    const qtyText = Number.isFinite(qty) && qty > 0 ? `${num(qty)} ${unitLabel(line.unit)}` : "";
    const sumText = qtyText ? `${qtyText} · ${money(line.amount)}` : money(line.amount);
    return el("div", { className: `req-item ${changed ? "changed" : "unchanged"}` }, [
      el("span", { className: "req-item-name", text: name }),
      el("span", { className: "req-item-sum", text: sumText }),
    ]);
  };

  const buildColumn = (title, emptyText, side) => {
    const box = el("div", { className: `req-items-col ${side}` });
    box.appendChild(el("div", { className: "req-label", text: title }));
    box.appendChild(el("div", { className: "req-items-hint", text: "Количество · сумма" }));
    const other = side === "old" ? keyedNew : keyedOld;
    const items = side === "old" ? oldItems : newItems;
    if (!items.length) {
      box.appendChild(el("div", { className: "req-item muted", text: emptyText }));
      return box;
    }
    /* Позиции выводим в исходном порядке, а «пару» ищем по ключу и номеру
     * вхождения: так одинаковые строки не схлопываются в одну. */
    const seen = new Map();
    items.forEach((item) => {
      const key = keyOf(item);
      const index = seen.get(key) || 0;
      seen.set(key, index + 1);
      const twin = (other.get(key) || [])[index];
      const changed = !twin || !sameLine(item, twin);
      box.appendChild(lineNode(item, changed));
    });
    return box;
  };

  return el("div", { className: "req-items" }, [
    buildColumn("Было", "пусто", "old"),
    buildColumn("Стало", request.kind === "cancel" ? "отмена заказа" : "пусто", "new"),
  ]);
}

/* Показ возвратов прямо в карточке заявки: тихо, только при наличии данных. */
function renderRequestRefunds(card, items) {
  if (!items.length) return;
  const block = el("div", { className: "req-refunds" }, [
    el("div", { className: "req-refunds-head", text: "Возвраты по заказу" }),
  ]);
  items.forEach((item) => {
    const amount = item && item.amount ? item.amount : {};
    const value = amount && amount.value !== undefined ? amount.value : item && item.value;
    const status = item && item.status ? String(item.status) : "";
    const statusLabel = { succeeded: "исполнен", pending: "в обработке", canceled: "отменён" };
    const parts = [
      fmtDateTime(item && item.created_at),
      value === undefined || value === null ? "—" : money(value),
      statusLabel[status] || status || "—",
    ];
    block.appendChild(
      el("div", { className: "req-refund-line", text: parts.join(" · ") })
    );
  });
  card.appendChild(block);
}

function loadRequestRefunds(orderId, card) {
  /* Уже знаем ответ — рисуем без запроса. null = запрос в полёте. */
  if (state.refundsCache.has(orderId)) {
    const items = state.refundsCache.get(orderId);
    if (Array.isArray(items)) renderRequestRefunds(card, items);
    return;
  }
  state.refundsCache.set(orderId, null);
  api(`/api/orders/${encodeURIComponent(orderId)}/refunds`)
    .then((data) => {
      const items = data && Array.isArray(data.items) ? data.items : [];
      state.refundsCache.set(orderId, items);
      if (items.length) renderRequestRefunds(card, items);
    })
    .catch(() => {
      /* 503/404/409 и прочее — возвратов просто не показываем. */
      state.refundsCache.set(orderId, []);
    });
}

function renderRequests(requests) {
  const list = Array.isArray(requests) ? requests : [];
  state.requests = list;
  const signature = JSON.stringify({ requests: list, sessions: state.sessions });
  if (signature === state.requestsSignature) return;
  state.requestsSignature = signature;
  if (!list.length) {
    els.requestsList.replaceChildren(el("p", { className: "muted", text: "Заявок нет." }));
    return;
  }
  const sessionsMap = sessionsBySessionId();
  els.requestsList.replaceChildren(
    ...list.map((request) => renderRequestCard(request, sessionsMap))
  );
}

/* «Вводом» считаем только фокус внутри карточки заявки на активной вкладке:
   там автообновление перерисовало бы DOM под руками (стирая ввод и фокус).
   Фокус на кнопках/чекбоксах/селектах вне карточки обновление не блокирует —
   иначе после клика по «Автообновлению» или смены статуса догоняющих
   обновлений не было бы вовсе. Чат РОПа живёт по своей логике. */
function isEditingOnActiveTab() {
  if (state.activeTab === "chat") return false;
  const active = document.activeElement;
  if (!active || active === document.body) return false;
  if (!active.closest) return false;
  const card = active.closest(".request-card");
  if (!card) return false;
  const panel = card.closest(".panel");
  return Boolean(panel && panel.classList.contains("active"));
}

async function loadRequests(silent, force) {
  if (silent && !force && isEditingOnActiveTab()) {
    // Пользователь работает с карточкой — откладываем, обновим на focusout.
    state.pendingRefresh = true;
    return;
  }
  state.pendingRefresh = false;
  const status = state.requestStatus;
  const query = status ? `?status=${encodeURIComponent(status)}` : "";
  try {
    const requests = await api(withTenant(`/api/hitl/requests${query}`));
    renderRequests(requests);
  } catch (error) {
    handleLoadError(error, silent, "Не удалось загрузить заявки");
  }
}

async function decideRequest(request, action, card, noteInput, buttons) {
  const managerName = "РОП (панель)";
  buttons.forEach((button) => {
    button.disabled = true;
  });
  try {
    const result = await api(
      `/api/hitl/requests/${encodeURIComponent(request.request_id)}/${action}`,
      {
        method: "POST",
        body: { manager_name: managerName, note: noteInput.value.trim() },
      }
    );
    const label = action === "approve" ? "Заявка одобрена" : "Заявка отклонена";
    toast(label, "success", `статус: ${dash(result && result.status)}`);
    await Promise.all([loadRequests(true, true), loadAudit(true), loadDashboard(true)]);
  } catch (error) {
    if (error.status === 401) return;
    toast(
      action === "approve" ? "Не удалось одобрить заявку" : "Не удалось отклонить заявку",
      "error",
      error.detail || error.message
    );
    buttons.forEach((button) => {
      button.disabled = false;
    });
  }
}

/* ---------- audit ---------- */

function auditDetailsNode(details) {
  const full = safeJson(details);
  const wrap = el("div", { className: "audit-details" });
  if (full.length <= 200) {
    wrap.textContent = full;
    return wrap;
  }
  wrap.appendChild(el("div", { text: `${full.slice(0, 200)}…` }));
  const more = el("details", { className: "audit-details-more" });
  more.appendChild(el("summary", { text: "подробности" }));
  more.appendChild(el("pre", { className: "audit-details-full", text: full }));
  wrap.appendChild(more);
  return wrap;
}

function renderAudit(entries) {
  const list = Array.isArray(entries) ? entries : [];
  const card = document.getElementById("audit-card");
  if (!list.length) {
    if (card) card.hidden = true;
    els.auditList.replaceChildren();
    return;
  }
  if (card) card.hidden = false;
  const rows = list.map((entry) => {
    const hasDetails = entry.details && Object.keys(entry.details).length;
    return el("div", { className: "audit-row" }, [
      el("div", { className: "audit-time", text: fmtDateTime(entry.ts) }),
      el("div", { className: "audit-main" }, [
        el("div", { className: "audit-action", text: `${dash(entry.action)} · ${dash(entry.actor)}` }),
        el("div", {
          className: "small muted",
          text: `заказ ${shortOrder(entry.order_id)} · заявка ${shortId(entry.request_id)}`,
        }),
        hasDetails ? auditDetailsNode(entry.details) : null,
      ]),
    ]);
  });
  els.auditList.replaceChildren(...rows);
}

async function loadAudit(silent) {
  try {
    const entries = await api("/api/hitl/audit?limit=100");
    renderAudit(entries);
  } catch (error) {
    handleLoadError(error, silent, "Не удалось загрузить аудит-лог");
  }
}

/* ---------- sessions ---------- */

function renderSessionList() {
  const sessions = Array.isArray(state.sessions) ? state.sessions : [];
  if (!sessions.length) {
    els.sessionList.replaceChildren(el("p", { className: "muted", text: "Сессий пока нет." }));
    return;
  }
  const nodes = sessions.map((session) => {
    const active = state.selectedSession === session.session_id;
    const button = el("button", {
      className: `session-item${active ? " active" : ""}`,
      attrs: { type: "button" },
      on: { click: () => selectSession(session.session_id) },
    });
    /* Заголовок — человек, а не хэш сессии: РОП ищет клиента. */
    const title = session.client_name || "Без имени";
    button.appendChild(
      el("div", { className: "session-item-top" }, [
        el("span", { className: "session-item-id", text: title }),
        el("span", { className: "muted small", text: fmtDateTime(session.created_at) }),
      ])
    );
    button.appendChild(
      el("div", { className: "session-item-meta" }, [
        session.channel && session.channel !== "widget"
          ? el("span", { text: dashboardChannel(session.channel) })
          : null,
        el("span", { text: `сообщений: ${num(session.messages)}` }),
      ])
    );
    const ordersCount = Number(session.orders_count);
    const moneyText =
      Number.isFinite(ordersCount) && ordersCount > 0
        ? `заказ ${money(session.orders_total_rub)} · оплачено ${money(session.orders_paid_rub)}`
        : `корзина ${money(session.cart_total_rub)}`;
    button.appendChild(el("div", { className: "session-item-money" }, [moneyText]));
    if (session.client_contact) {
      button.appendChild(
        el("div", { className: "session-item-meta" }, [
          el("span", { className: "mono", text: session.client_contact }),
        ])
      );
    }
    return button;
  });
  els.sessionList.replaceChildren(...nodes);
}

function dashboardChannel(channel) {
  return channel === "widget" ? "виджет" : dash(channel);
}

async function loadSessions(silent) {
  try {
    const sessions = await api(withTenant("/api/rop/sessions"));
    state.sessions = Array.isArray(sessions) ? sessions : [];
    renderSessionList();
    /* Имя клиента в заявках зависит от сессий: после их обновления
     * перерисовываем заявки, иначе «—» залипает при гонке загрузки.
     * Во время ввода в карточке не трогаем DOM под руками. */
    if (!isEditingOnActiveTab()) {
      state.requestsSignature = null;
      if (state.requests) renderRequests(state.requests);
    }
  } catch (error) {
    handleLoadError(error, silent, "Не удалось загрузить сессии");
  }
}

function hasTextSelection() {
  const selection = document.getSelection ? document.getSelection() : null;
  return Boolean(selection && selection.toString && selection.toString().trim());
}

function isTypingOnDialogsTab() {
  const active = document.activeElement;
  if (!active || active === document.body) return false;
  const tag = active.tagName;
  return (
    tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || Boolean(active.isContentEditable)
  );
}

/* Обновляем детали выбранного диалога при автообновлении, чтобы новые
   сообщения появлялись без повторного клика. Пропускаем, если пользователь
   выделяет текст или что-то вводит: перерисовка сбила бы их. */
async function refreshSelectedSession(silent) {
  const sessionId = state.selectedSession;
  if (!sessionId) return;
  if (hasTextSelection() || isTypingOnDialogsTab()) return;
  try {
    const detail = await api(withTenant(`/api/rop/sessions/${encodeURIComponent(sessionId)}`));
    if (state.selectedSession !== sessionId) return;
    if (hasTextSelection() || isTypingOnDialogsTab()) return;
    renderSessionDetail(detail);
  } catch (error) {
    handleLoadError(error, silent, "Не удалось загрузить диалог");
  }
}

async function selectSession(sessionId) {
  state.selectedSession = sessionId;
  state.sessionDetailSignature = null;
  renderSessionList();
  els.sessionDetail.replaceChildren(el("p", { className: "muted", text: "Загрузка диалога…" }));
  try {
    const detail = await api(withTenant(`/api/rop/sessions/${encodeURIComponent(sessionId)}`));
    renderSessionDetail(detail);
  } catch (error) {
    if (error.status === 401) return;
    els.sessionDetail.replaceChildren(
      el("p", { className: "muted", text: error.detail || "Не удалось загрузить диалог" })
    );
  }
}

function renderSessionDetail(detail) {
  const data = detail || {};
  const signature = JSON.stringify(data);
  if (signature === state.sessionDetailSignature) return;
  state.sessionDetailSignature = signature;
  const nodes = [];

  nodes.push(
    el("div", { className: "detail-head" }, [
      el("div", { className: "detail-title" }, [
        el("span", { text: data.client_name || "Без имени" }),
      ]),
      el("div", { className: "detail-meta" }, [
        el("span", { text: `создана: ${fmtDateTime(data.created_at)}` }),
        data.client_contact ? el("span", { className: "mono", text: data.client_contact }) : null,
      ]),
    ])
  );

  const messages = Array.isArray(data.messages) ? data.messages : [];
  const messageNodes = messages.filter((message) => {
    /* Вызовы инструментов живут в журнале: в переписке это технический шум. */
    if (message.role === "tool") return false;
    /* Пустой ответ агента — ход «только с вызовом инструмента». */
    return !(
      message.role !== "user" &&
      !String(message.content || "").trim()
    );
  }).map((message) => {
    const role = message.role === "user" ? "user" : "assistant";
    const body = el("div", { className: "msg-body" });
    appendChatText(body, role === "assistant" ? cleanAgentText(message.content) : dash(message.content));
    return el("div", { className: `message ${role}` }, [
      el("div", { className: "msg-role", text: ROLE_LABELS[message.role] || dash(message.role) }),
      body,
    ]);
  });
  nodes.push(
    el("div", { className: "messages" }, messageNodes.length ? messageNodes : [el("p", { className: "muted", text: "Сообщений нет." })])
  );

  const cart = data.cart || {};
  const cartItems = Array.isArray(cart.items) ? cart.items : [];
  const orders = Array.isArray(data.orders) ? data.orders : [];
  /* После оформления заказа корзина дублирует его состав — показываем
   * только заказы. Корзина нужна, пока заказа ещё нет. */
  if (!orders.length) {
    nodes.push(el("h3", { text: "Корзина" }));
    if (!cartItems.length) {
      nodes.push(el("p", { className: "muted", text: "Корзина пуста." }));
    } else {
      const cartTable = el("table", { className: "table" });
      buildTable(
        cartTable,
        ["Позиция", "Кол-во", "Ед.", "Сумма"],
        cartItems.map((item) => {
          const line = item.line || {};
          return [
            dash(line.description || item.sku),
            num(line.quantity),
            unitLabel(line.unit),
            money(line.amount),
          ];
        })
      );
      nodes.push(el("div", { className: "table-wrap" }, [cartTable]));
      nodes.push(el("p", { className: "muted small", text: `Итого по корзине: ${money(cart.total_rub)}` }));
    }
  }

  nodes.push(el("h3", { text: "Заказы" }));
  if (!orders.length) {
    nodes.push(el("p", { className: "muted", text: "Заказов нет." }));
  } else {
    const ordersTable = el("table", { className: "table" });
    buildTable(
      ordersTable,
      ["Заказ", "Статус", "Режим", "Сумма", "Оплачено", "Остаток", "МойСклад", "Резерв до", "Оплата"],
      orders.map((order) => [
        el("span", { className: "mono", text: shortId(order.order_id) }),
        el("span", { className: `status-pill status-${order.status || "unknown"}`, text: orderStatusLabel(order) }),
        paymentModeNode(order.payment_mode),
        money(order.total_rub),
        money(order.paid_rub),
        money(order.remaining_rub),
        msSyncNode(order),
        reservationNode(order.reservation_expires_at),
        orderPaymentNode(order),
      ])
    );
    nodes.push(el("div", { className: "table-wrap" }, [ordersTable]));
  }

  els.sessionDetail.replaceChildren(...nodes);
}

/* ---------- chat ---------- */

/* Лёгкая разметка ответа агента: **жирный**, `код`, маркеры списка и
 * переносы строк. Только DOM API — текст модели не вставляем как HTML. */
function appendChatInline(container, text) {
  String(text == null ? "" : text)
    .split(/(\*\*[^*]+\*\*|`[^`]+`)/g)
    .forEach((part) => {
      if (!part) return;
      const bold = /^\*\*([^*]+)\*\*$/.exec(part);
      const code = /^`([^`]+)`$/.exec(part);
      if (bold) container.appendChild(el("strong", { text: bold[1] }));
      else if (code) container.appendChild(el("code", { text: code[1] }));
      else container.appendChild(document.createTextNode(part));
    });
}

function appendChatText(container, text) {
  String(text == null ? "" : text)
    .split("\n")
    .forEach((line) => {
      const bullet = /^\s*[-*]\s+/.exec(line);
      const row = el("div", { className: bullet ? "md-li" : "md-line" });
      if (bullet) row.appendChild(el("span", { className: "md-bullet", text: "• " }));
      appendChatInline(row, bullet ? line.replace(/^\s*[-*]\s+/, "") : line);
      container.appendChild(row);
    });
}

function chatBubble(role, text) {
  const node = el("div", { className: `chat-bubble ${role}` });
  appendChatText(node, text);
  els.chatLog.appendChild(node);
  els.chatLog.scrollTop = els.chatLog.scrollHeight;
  return node;
}

function appendToolTrace(trace, degraded, steps) {
  const items = Array.isArray(trace) ? trace : [];
  if (degraded) {
    els.chatLog.appendChild(
      el("div", {
        className: "chat-degraded",
        text: "Ответ деградирован: агент остановился по таймауту.",
      })
    );
  }
  if (!items.length) return;
  const details = el("details", { className: "trace" });
  details.appendChild(
    el("summary", { text: `Инструменты: ${items.length} · шагов: ${dash(steps)}` })
  );
  items.forEach((entry) => {
    const result = entry && entry.result;
    const failed = result && typeof result === "object" && result.error;
    const statusText = failed ? "ошибка" : "ok";
    let preview = "";
    if (result !== undefined) {
      preview = safeJson(result, 200);
    }
    details.appendChild(
      el("div", { className: "trace-row" }, [
        el("span", { text: `${dash(entry && entry.tool)} · ${statusText}` }),
        preview ? el("div", { text: preview }) : null,
      ])
    );
  });
  els.chatLog.appendChild(details);
  els.chatLog.scrollTop = els.chatLog.scrollHeight;
}

function setChatBusy(busy) {
  state.chatBusy = busy;
  els.chatSend.disabled = busy;
  els.chatInput.disabled = busy;
}

/* Временный индикатор прямо в ленте чата: три точки + строка статуса.
 * Создаётся один раз, дальше только меняет текст и скроллит ленту. */
let chatProgressNode = null;

function chatProgress(text) {
  if (!els.chatLog) return;
  if (!chatProgressNode || !chatProgressNode.isConnected) {
    const dots = el("span", { className: "typing-dots" }, [
      el("span", { className: "typing-dot" }),
      el("span", { className: "typing-dot" }),
      el("span", { className: "typing-dot" }),
    ]);
    const status = el("span", { className: "chat-progress-text", text: text || "" });
    chatProgressNode = el("div", { className: "chat-bubble assistant chat-progress" }, [
      dots,
      status,
    ]);
    els.chatLog.appendChild(chatProgressNode);
  } else {
    const status = chatProgressNode.querySelector(".chat-progress-text");
    if (status) status.textContent = text || "";
  }
  els.chatLog.scrollTop = els.chatLog.scrollHeight;
}

function clearChatProgress() {
  if (chatProgressNode) {
    chatProgressNode.remove();
    chatProgressNode = null;
  }
}

/* Потоковый запрос к РОПу: читает SSE-кадры и возвращает итоговый ответ.
 * null — эндпоинт недоступен или ответ не потоковый: вызывающий сделает
 * обычный POST /api/rop/chat. */
async function streamRopChat(message, onStatus, externalSignal) {
  const headers = { "Content-Type": "application/json" };
  const key = sessionStorage.getItem(KEY_STORE);
  if (key) headers["X-Admin-Key"] = key;
  const body = { message: message };
  if (state.ropSessionId) body.session_id = state.ropSessionId;
  if (state.activeTenantId) body.tenant = state.activeTenantId;

  /* Внешний AbortController (из sendChat) — чтобы поток и fallback делили
   * один таймаут и не растягивали ожидание на два окна по 100 секунд. */
  const controller = externalSignal ? null : new AbortController();
  const signal = externalSignal || controller.signal;
  const timer = controller ? setTimeout(() => controller.abort(), CHAT_TIMEOUT_MS) : null;

  let response;
  try {
    response = await fetch("/api/rop/chat/stream", {
      method: "POST",
      headers: headers,
      body: JSON.stringify(body),
      signal: signal,
    });
  } catch (error) {
    if (timer) clearTimeout(timer);
    if (error && error.name === "AbortError") throw error;
    return null;
  }

  const contentType = response.headers.get("content-type") || "";
  if (response.status !== 200 || !contentType.includes("text/event-stream")) {
    if (timer) clearTimeout(timer);
    if (response.body) response.body.cancel().catch(() => {});
    return null;
  }
  if (!response.body) {
    if (timer) clearTimeout(timer);
    return null;
  }

  let reader = null;
  try {
    reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let done = null;
    while (true) {
      const { value, done: finished } = await reader.read();
      if (finished) break;
      buffer += decoder.decode(value, { stream: true });
      let boundary = buffer.indexOf("\n\n");
      while (boundary !== -1) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        let eventName = "message";
        let dataText = "";
        frame.split("\n").forEach((line) => {
          if (line.startsWith("event:")) eventName = line.slice(6).trim();
          else if (line.startsWith("data:")) dataText += line.slice(5).trim();
        });
        if (dataText) {
          let payload = null;
          try {
            payload = JSON.parse(dataText);
          } catch (error) {
            payload = null;
          }
          if (payload) {
            if (eventName === "status" && typeof onStatus === "function") {
              onStatus(payload.message || "");
            } else if (eventName === "done") {
              done = payload;
            } else if (eventName === "error") {
              throw { detail: payload.detail || "ошибка агента" };
            }
          }
        }
        boundary = buffer.indexOf("\n\n");
      }
    }
    /* Поток закрылся без кадра done: ответа нет — пусть sendChat перейдёт
     * на обычный запрос, а не рисует «(пустой ответ)». */
    return done;
  } finally {
    if (reader) reader.cancel().catch(() => {});
    if (timer) clearTimeout(timer);
  }
}

/* Показать ответ агента в ленте: текст, при пустом — структурированная
 * сводка, затем трейс инструментов. */
function showChatResponse(response) {
  chatBubble("assistant", (response && response.content) || "(пустой ответ)");
  if (response) {
    /* Если модель уже пересказала итог в ответе, вторая сводка — шум;
     * показываем её только когда текста нет. */
    if (!String(response.content || "").trim()) {
      appendStructuredSummary(response);
    }
    appendToolTrace(response.tool_trace, response.degraded, response.steps);
  }
}

async function sendChat(text) {
  const message = (text || "").trim();
  if (!message || state.chatBusy) return null;
  chatBubble("user", message);
  els.chatInput.value = "";
  setChatBusy(true);

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), CHAT_TIMEOUT_MS);
  const tenantId = state.activeTenantId;
  // Ответ другого магазина не должен попасть в чат уже выбранного: смена
  // магазина во время запроса сбрасывает диалог, а запоздавший ответ — нет.
  const staleTenant = () => tenantId !== state.activeTenantId;
  let response = null;
  chatProgress("Агент обрабатывает запрос…");
  try {
    // Сначала пробуем поток: статусы инструментов видны прямо в ленте.
    const streamed = await streamRopChat(
      message,
      (label) => {
        if (!staleTenant()) chatProgress(label || "Агент обрабатывает запрос…");
      },
      controller.signal
    );

    if (streamed === null) {
      // Поток недоступен — обычный запрос.
      const body = { message: message };
      if (state.ropSessionId) body.session_id = state.ropSessionId;
      if (tenantId) body.tenant = tenantId;
      response = await api("/api/rop/chat", {
        method: "POST",
        body: body,
        signal: controller.signal,
      });
    } else {
      response = streamed;
    }

    if (response && response.session_id) {
      const sessionId = String(response.session_id);
      const normalized = sessionId.startsWith(ROP_PREFIX)
        ? sessionId
        : `${ROP_PREFIX}${sessionId}`;
      if (tenantId) state.ropSessionIds.set(tenantId, normalized);
      if (staleTenant()) return response;
      state.ropSessionId = normalized;
    }
    if (staleTenant()) return response;
    clearChatProgress();
    showChatResponse(response);
  } catch (error) {
    response = null;
    if (staleTenant()) {
      // Магазин переключён — ошибка старого запроса не относится к новому чату.
    } else if (error && error.name === "AbortError") {
      chatBubble("system", "Агент не ответил за 100 секунд — попробуйте ещё раз.");
    } else if (error.status !== 401) {
      chatBubble("system", `Ошибка: ${error.detail || error.message || "агент не ответил"}`);
    }
  } finally {
    clearTimeout(timer);
    clearChatProgress();
    setChatBusy(false);
    els.chatInput.focus();
  }
  return response;
}

/* ---------- external logs ---------- */

function fillSelect(select, values, placeholder, labelFn) {
  const current = select.value;
  select.replaceChildren(el("option", { text: placeholder, attrs: { value: "" } }));
  values.forEach((value) => {
    const label = labelFn ? labelFn(value) : value;
    select.appendChild(el("option", { text: label, attrs: { value: value } }));
  });
  if (values.includes(current)) select.value = current;
}

function renderStatusCounters() {
  const stats = (state.dashboard && state.dashboard.call_stats) || {};
  const byStatus = stats.by_status || {};
  const problems = Object.entries(byStatus).reduce((total, [status, count]) => {
    return status === "ok" ? total : total + (Number(count) || 0);
  }, 0);
  /* Внимание — только на отклонения: счётчик успешных вызовов не нужен. */
  els.statusCounters.replaceChildren(
    el(
      "span",
      { className: `status-counter ${problems > 0 ? "is-error" : "is-ok"}` },
      [
        el("span", { text: problems > 0 ? "Ошибки" : "Ошибок нет" }),
        problems > 0 ? el("strong", { text: num(problems) }) : null,
      ]
    )
  );
}

const LOG_STATUS_LABELS = {
  ok: "успешно",
  error: "ошибка",
  fallback: "резерв",
  timeout: "таймаут",
};

const LOG_SERVICE_LABELS = {
  moysklad: "МойСклад",
  yookassa: "ЮKassa",
  polza: "LLM",
  llm: "LLM",
};

const LOG_TOOL_LABELS = {
  stock_report: "Остатки",
  health_check: "Проверка связи",
  list_recent_orders: "Последние заказы",
  create_payment: "Создание платежа",
  get_payment: "Статус платежа",
  create_refund: "Возврат",
  create_order: "Заказ на складе",
  list_orders: "Список заказов",
};

function logStatusLabel(status) {
  const key = String(status || "");
  return LOG_STATUS_LABELS[key] || (key ? key : "—");
}

function logServiceLabel(service) {
  const key = String(service || "");
  return LOG_SERVICE_LABELS[key] || (key ? key : "—");
}

function logToolLabel(tool) {
  const key = String(tool || "");
  return LOG_TOOL_LABELS[key] || (key ? key : "—");
}

function renderLogs() {
  const showOk = Boolean(els.logShowOk && els.logShowOk.checked);
  const rows = (state.logs || []).filter((call) => {
    if (state.logService && call.service !== state.logService) return false;
    if (state.logStatus && call.status !== state.logStatus) return false;
    /* По умолчанию журнал показывает только отклонения, а не фоновые
     * успешные опросы. */
    if (!showOk && call.status === "ok") return false;
    return true;
  });
  if (!rows.length) {
    const emptyText =
      state.logs.length && !showOk
        ? "Ошибок нет. Успешные вызовы скрыты."
        : "Данных нет";
    buildTable(
      els.logsTable,
      ["Время", "Сервис", "Инструмент", "Статус", "мс", "Ошибка"],
      [],
      emptyText
    );
    return;
  }
  const tableRows = rows.map((call) => [
    fmtDateTime(call.ts),
    logServiceLabel(call.service),
    logToolLabel(call.tool_name),
    el("span", {
      className: `status-pill status-${call.status === "ok" ? "executed" : call.status === "fallback" ? "pending_payment" : "failed"}`,
      text: logStatusLabel(call.status) + (call.fallback_used ? " · резерв" : ""),
    }),
    num(call.latency_ms),
    el("div", { className: "log-error", text: call.error_text ? String(call.error_text) : "" }),
  ]);
  buildTable(
    els.logsTable,
    ["Время", "Сервис", "Инструмент", "Статус", "мс", "Ошибка"],
    tableRows
  );
}

async function loadLogs(silent) {
  try {
    const calls = await api("/api/logs/external?limit=200");
    state.logs = Array.isArray(calls) ? calls : [];
    const services = Array.from(new Set(state.logs.map((call) => call.service).filter(Boolean))).sort();
    const statuses = Array.from(new Set(state.logs.map((call) => call.status).filter(Boolean))).sort();
    fillSelect(els.logService, services, "Все", logServiceLabel);
    fillSelect(els.logStatus, statuses, "Все", logStatusLabel);
    els.logService.value = state.logService;
    els.logStatus.value = state.logStatus;
    if (els.logService.value !== state.logService) state.logService = els.logService.value;
    if (els.logStatus.value !== state.logStatus) state.logStatus = els.logStatus.value;
    renderStatusCounters();
    renderLogs();
  } catch (error) {
    handleLoadError(error, silent, "Не удалось загрузить логи");
  }
}

/* ---------- demo controls ---------- */

function tickSummary(report) {
  const data = report || {};
  const sent = Array.isArray(data.reminders_sent) ? data.reminders_sent.length : 0;
  const errors = Array.isArray(data.poll_errors) ? data.poll_errors.length : 0;
  const parts = [
    `проверено: ${num(data.polled)}`,
    `напоминаний: ${num(sent)}`,
    `ошибок опроса: ${num(errors)}`,
    `таймаут: ${data.timed_out ? "да" : "нет"}`,
  ];
  if (data.poll_fallback) parts.push("резерв: да");
  if (Array.isArray(data.extra_payments_paid) && data.extra_payments_paid.length) {
    parts.push(`доплаты: ${num(data.extra_payments_paid.length)}`);
  }
  if (data.digest_id !== undefined && data.digest_id !== null) {
    parts.push(`сводка: #${data.digest_id}`);
  }
  return parts.join(" · ");
}

async function refreshAfterMutation() {
  await loadDashboard(true);
  await loadMoyskladStatus(true);
  if (state.activeTab === "requests") await loadRequests(true);
  if (state.activeTab === "dialogs") await loadSessions(true);
  if (state.activeTab === "logs") await loadLogs(true);
}

async function runTick(force) {
  try {
    const report = await api("/api/autonomy/tick", {
      method: "POST",
      body: { force_reminders: Boolean(force) },
    });
    toast(force ? "Напоминания отправлены" : "Тик автономности выполнен", "success", tickSummary(report));
    await refreshAfterMutation();
  } catch (error) {
    if (error.status === 401) return;
    toast("Тик не выполнен", "error", error.detail || error.message);
  }
}

/* Операторские действия (сид/сброс) на открытом дашборде: форма входа скрыта,
   а сервер требует секрет оператора. На 401 спрашиваем его один раз, кладём в
   sessionStorage (тот же ключ, что и у формы) и повторяем запрос. Отмена или
   повторный отказ — пробрасываем ошибку с текстом сервера. */
async function withOperatorSecret(action) {
  try {
    return await action();
  } catch (error) {
    if (error.status !== 401 || !state.demoMode) throw error;
    const secret = window.prompt("Секрет оператора");
    if (!secret || !secret.trim()) throw error;
    sessionStorage.setItem(OPERATOR_STORE, secret.trim());
    return await action();
  }
}

async function runNightSeed() {
  try {
    const result = await withOperatorSecret(() =>
      api("/api/demo/reset?seed_night=true", {
        method: "POST",
        noLogout: true,
      })
    );
    const seeded = result && Array.isArray(result.seeded_sessions) ? result.seeded_sessions.length : 0;
    toast("Ночной сид выполнен", "success", `seeded_sessions: ${num(seeded)}`);
    await refreshAfterMutation();
  } catch (error) {
    toast("Ночной сид не выполнен", "error", error.detail || error.message);
  }
}

async function runReset() {
  const confirmed = window.confirm(
    "Сбросить базу к демо-состоянию? Текущие записи будут восстановлены из сида."
  );
  if (!confirmed) return;
  try {
    const result = await withOperatorSecret(() =>
      api("/api/demo/reset", { method: "POST", noLogout: true })
    );
    toast("База сброшена", "success", `status: ${dash(result && result.status)}`);
    state.sessions = [];
    state.selectedSession = null;
    state.logs = [];
    state.ropSessionId = null;
    if (state.ropSessionIds) state.ropSessionIds.clear();
    state.requestsSignature = null;
    state.pendingRefresh = false;
    state.sessionDetailSignature = null;
    await refreshAfterMutation();
  } catch (error) {
    toast("Сброс не выполнен", "error", error.detail || error.message);
  }
}

/* ---------- toolbar & tabs ---------- */

async function handleAction(action) {
  if (action === "seed-night") return runNightSeed();
  if (action === "tick") return runTick(false);
  if (action === "remind-all") return runTick(true);
  if (action === "reset") return runReset();
  if (action === "refresh") {
    await loadDashboard(false);
    await loadMoyskladStatus(false);
    if (state.activeTab === "requests") await loadRequests(false);
    if (state.activeTab === "dialogs") await loadSessions(false);
    if (state.activeTab === "logs") await loadLogs(false);
    return undefined;
  }
  return undefined;
}

function activateTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".tab").forEach((node) => {
    node.classList.toggle("active", node.dataset.tab === tab);
  });
  document.querySelectorAll(".panel").forEach((node) => {
    node.classList.toggle("active", node.dataset.panel === tab);
  });
  if (tab === "requests") {
    loadRequests(true);
    loadAudit(true);
  } else if (tab === "escalations") {
    loadDashboard(true);
  } else if (tab === "unpaid") {
    if (state.dashboard) renderUnpaid(state.dashboard);
  } else if (tab === "dialogs") {
    if (!state.sessions.length) loadSessions(true);
  } else if (tab === "logs") {
    loadLogs(true);
  }
}

function startAutoRefresh() {
  stopAutoRefresh();
  state.autoTimer = setInterval(async () => {
    if (!state.loggedIn) return;
    await loadDashboard(true);
    await loadMoyskladStatus(true);
    if (state.activeTab === "requests") await loadRequests(true);
    if (state.activeTab === "dialogs") {
      await loadSessions(true);
      await refreshSelectedSession(true);
    }
    if (state.activeTab === "logs") await loadLogs(true);
  }, AUTO_REFRESH_MS);
}

function stopAutoRefresh() {
  if (state.autoTimer !== null) {
    clearInterval(state.autoTimer);
    state.autoTimer = null;
  }
}

/* ---------- bootstrap ---------- */

async function initialLoad() {
  // Каркас рисуем сразу, не дожидаясь последовательно статуса МойСклад:
  // дашборд, статус МС, сессии, заявки и аудит грузятся параллельно, а
  // медленный/упавший МС не блокирует остальные блоки (allSettled).
  renderMoysklad();
  if (els.requestsList) {
    els.requestsList.replaceChildren(
      el("p", { className: "muted", text: "Загрузка заявок…" })
    );
  }
  await Promise.allSettled([
    loadDashboard(false),
    loadMoyskladStatus(true),
    loadSessions(true),
    loadRequests(false),
    loadAudit(true),
  ]);
}

function bindEvents() {
  els.loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const key = els.adminKey.value.trim();
    if (!key) {
      els.loginError.textContent = "Введите ключ менеджера";
      return;
    }
    els.loginBtn.disabled = true;
    els.loginError.textContent = "";
    const result = await attemptLogin(key);
    els.loginBtn.disabled = false;
    if (!result.ok) {
      els.loginError.textContent = result.message;
      els.adminKey.focus();
      return;
    }
    sessionStorage.setItem(KEY_STORE, key);
    const operatorSecret = els.operatorSecret ? els.operatorSecret.value.trim() : "";
    if (operatorSecret) {
      sessionStorage.setItem(OPERATOR_STORE, operatorSecret);
      els.operatorSecret.value = "";
    } else {
      sessionStorage.removeItem(OPERATOR_STORE);
    }
    els.adminKey.value = "";
    enterApp();
    await initialLoad();
  });

  els.logoutBtn.addEventListener("click", () => {
    // Демо-стенд: форма входа скрыта, поэтому «Выйти» просто перезагружает
    // страницу (ключей в сессии нет).
    if (state.demoMode) {
      window.location.reload();
      return;
    }
    logout("");
  });

  document.querySelectorAll(".toolbar [data-action]").forEach((button) => {
    button.addEventListener("click", async () => {
      const target = button;
      target.disabled = true;
      try {
        await handleAction(target.dataset.action);
      } finally {
        target.disabled = false;
      }
    });
  });

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => activateTab(tab.dataset.tab));
  });

  els.requestStatus.addEventListener("change", () => {
    state.requestStatus = els.requestStatus.value;
    loadRequests(false);
  });

  // Фокус ушёл из карточки заявки — выполняем отложенное автообновление,
  // если предыдущий тик был пропущен из-за ввода в карточке.
  document.addEventListener("focusout", (event) => {
    const card = event.target && event.target.closest ? event.target.closest(".request-card") : null;
    if (!card) return;
    if (isEditingOnActiveTab()) return;
    if (!state.pendingRefresh || state.activeTab !== "requests") return;
    state.pendingRefresh = false;
    loadRequests(true, true);
  });

  els.chatForm.addEventListener("submit", (event) => {
    event.preventDefault();
    sendChat(els.chatInput.value);
  });
  els.chatInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      sendChat(els.chatInput.value);
    }
  });
  els.chatChips.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", () => sendChat(chip.textContent || ""));
  });

  els.logService.addEventListener("change", () => {
    state.logService = els.logService.value;
    renderLogs();
  });
  els.logStatus.addEventListener("change", () => {
    state.logStatus = els.logStatus.value;
    renderLogs();
  });
  if (els.logShowOk) {
    els.logShowOk.addEventListener("change", () => renderLogs());
  }

  els.autoRefresh.addEventListener("change", () => {
    if (els.autoRefresh.checked) startAutoRefresh();
    else stopAutoRefresh();
  });
}

function cacheElements() {
  els.tenantSwitch = $("#stand-tenant-switch");
  els.brandSub = $(".brand-sub");
  els.loginScreen = $("#login-screen");
  els.loginForm = $("#login-form");
  els.adminKey = $("#admin-key");
  els.operatorSecret = $("#operator-secret");
  els.loginBtn = $("#login-btn");
  els.loginError = $("#login-error");
  els.app = $("#app");
  els.demoBadge = $("#demo-badge");
  els.banner = $("#banner");
  els.kpi = $("#kpi");
  els.msBody = $("#ms-body");
  els.msTs = $("#ms-ts");
  els.msStatus = $("#ms-status");
  els.funnel = $("#funnel");
  els.tabRequestsBadge = $("#tab-requests-badge");
  els.tabEscalationsBadge = $("#tab-escalations-badge");
  els.escalationsList = $("#escalations-list");
  els.escalationsCount = $("#escalations-count");
  els.requestsList = $("#requests-list");
  els.requestStatus = $("#request-status");
  els.auditList = $("#audit-list");
  els.unpaidTable = $("#unpaid-table");
  els.unpaidCount = $("#unpaid-count");
  els.queueTable = $("#queue-table");
  els.queueCount = $("#queue-count");
  els.queueCard = $("#queue-card");
  els.queueInline = $("#queue-inline");
  els.sessionList = $("#session-list");
  els.sessionDetail = $("#session-detail");
  els.chatLog = $("#chat-log");
  els.chatChips = $("#chat-chips");
  els.chatForm = $("#chat-form");
  els.chatInput = $("#chat-input");
  els.chatSend = $("#chat-send");
  els.logService = $("#log-service");
  els.logStatus = $("#log-status");
  els.logShowOk = $("#log-show-ok");
  els.statusCounters = $("#status-counters");
  els.logsTable = $("#logs-table");
  els.autoRefresh = $("#auto-refresh");
  els.logoutBtn = $("#logout-btn");
  els.toasts = $("#toasts");
}

async function bootstrap() {
  cacheElements();
  bindEvents();
  await loadTenants();
  applyTenant(resolveActiveTenantId());
  if (await probeOpenDashboard()) {
    enterDemo();
    await initialLoad();
    return;
  }
  const savedKey = sessionStorage.getItem(KEY_STORE);
  if (!savedKey) {
    showLogin("");
    return;
  }
  const result = await attemptLogin(savedKey);
  if (!result.ok) {
    sessionStorage.removeItem(KEY_STORE);
    showLogin(result.message);
    return;
  }
  enterApp();
  await initialLoad();
}

document.addEventListener("DOMContentLoaded", bootstrap);