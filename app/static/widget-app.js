/* Логика чат-виджета внутри iframe.
 *
 * Same-origin с API: все запросы идут относительными путями "/api/...".
 * Обмен с хостом — postMessage: приём только с location.origin, отправка
 * на origin страницы-хоста (document.referrer).
 *
 * Безопасность рендера: пользовательский и LLM-текст выводится только через
 * textContent/создание узлов; innerHTML не используется для внешних данных.
 */
(function () {
  "use strict";

  var SESSION_KEY = "lumber.widget.session";
  var TENANT_KEY = "lumber.widget.tenant";
  var CHAT_TIMEOUT_MS = 100000;
  var POLL_MS = 5000;
  var WIDGET_SOURCE = "lumber-widget";
  var HOST_SOURCE = "lumber-host";

  var UNIT_LABEL = { pi: "шт", sq: "м²", cu: "м³" };
  var ORDER_STATUS_LABEL = {
    pending_payment: "Ждёт оплаты",
    paid: "Оплачен",
    cancelled: "Отменён",
  };
  var HITL_STATUS_LABEL = {
    pending_approval: "Изменение заказа ждёт подтверждения менеджера",
    executed: "Изменение одобрено и выполнено",
    rejected: "Изменение отклонено менеджером",
    failed: "Изменение не выполнено",
  };
  /* Классы статуса заказа — только из белого списка: значение из ответа
   * сервера не попадает в className как есть. */
  var ORDER_STATUS_CLASS = {
    pending_payment: "pending_payment",
    paid: "paid",
    cancelled: "cancelled",
  };
  var ORDER_STATUS_UNKNOWN_CLASS = "unknown";

  var messagesEl = document.getElementById("messages");
  var orderCardEl = document.getElementById("order-card");
  var cartListEl = document.getElementById("cart-list");
  var cartTotalEl = document.getElementById("cart-total");
  var cartDueEl = document.getElementById("cart-due");
  var cartDueLabelEl = document.getElementById("cart-due-label");
  var cartDeliveryEl = document.getElementById("cart-delivery");
  var cartDeliveryLabelEl = document.getElementById("cart-delivery-label");
  var cartDeliveryValueEl = document.getElementById("cart-delivery-value");
  var checkoutBtn = document.getElementById("checkout-btn");
  var tabChat = document.getElementById("tab-chat");
  var tabCart = document.getElementById("tab-cart");
  var tabOrder = document.getElementById("tab-order");
  var panelChat = document.getElementById("panel-chat");
  var panelCart = document.getElementById("panel-cart");
  var panelOrder = document.getElementById("panel-order");
  var inputEl = document.getElementById("input");
  var composer = document.getElementById("composer");
  var sendBtn = document.getElementById("send-btn");
  var toastEl = document.getElementById("toast");
  var contactToggle = document.getElementById("contact-toggle");
  var contactForm = document.getElementById("contact-form");
  var contactName = document.getElementById("contact-name");
  var contactValue = document.getElementById("contact-value");
  var contactSave = document.getElementById("contact-save");
  var contactSavedEl = document.getElementById("contact-saved");
  var contactClose = document.getElementById("contact-close");
  var newDialogBtn = document.getElementById("new-dialog");
  var brandEl = document.getElementById("widget-brand");
  var escalateBtn = document.getElementById("escalate-btn");
  var widgetCloseBtn = document.getElementById("widget-close");
  var paymentModeEl = document.getElementById("payment-mode");
  var deliveryModeEl = document.getElementById("delivery-mode");
  var orderPrefsEl = document.getElementById("order-prefs");
  var cartReservationEl = document.getElementById("cart-reservation");

  var state = {
    sessionId: null,
    /* Единственный источник правды для ленты — транскрипт сервера плюс
     * локальные «в полёте» реплики. Каждый элемент:
     * { role, content, node, local, error }. local=true — пузырь, которого
     * нет и не будет в истории сервера (ошибка отправки); он переживает
     * полную перерисовку. */
    transcript: [],
    /* Тексты уведомлений, показанных из буфера (peek): нужны, чтобы узнать
     * дренённое уведомление в истории (assistant-сообщение = склейка текстов)
     * и не нарисовать его вторым пузырём. */
    notificationTexts: [],
    lastNotificationId: 0,
    unread: 0,
    notificationsSynced: false,
    cartSnapshot: null,
    cartJson: "",
    ordersJson: "",
    confirmationUrls: [],
    /* Ссылки на оплату по уже оплаченным заказам: в пузырях вместо ссылки
     * рисуем отметку «Оплата получена». */
    paidConfirmationUrls: [],
    /* Подпись набора скрываемых URL, вычисленная из последнего /state, и
     * подпись, с которой реально отрисована лента. Расхождение — повод
     * перестроить ленту целиком: иначе скрытая ссылка может остаться без
     * нарисованной кнопки после смены заказа карточки. */
    confirmationSignature: "",
    renderedConfirmationSignature: "",
    /* Подпись ссылок на оплату в карточке заказа: при появлении новой
     * ссылки виджет сам открывает вкладку «Заказ». */
    orderPaySignature: "",
    /* Первый /state — восстановление уже существующего заказа, а не новый
     * платёж: на нём вкладку не переключаем, иначе каждое открытие виджета
     * приземляется на «Заказ». */
    orderHydrated: false,
    activeTab: "chat",
    /* Активный тенант и его публичный профиль из /api/tenants. Названия не
     * хардкодим: бренд, депозит и зоны приходят из API. */
    tenants: [],
    tenantId: null,
    clientName: "",
    clientContact: "",
    /* Сервер просит контакт до оплаты (чек 54-ФЗ): форму раскрываем сами. */
    requireContact: false,
    contactRequiredHandled: false,
  };

  var chatInFlight = false;
  var chatBusy = false;
  /* Промис текущего POST /api/chat: single-flight, чтобы второй вызов
   * (например, создание сессии из сохранения контакта) не открыл вторую
   * сессию и не потерял диалог. */
  var chatPromise = null;
  /* Тенант, присланный хостом до загрузки списка тенантов. */
  var pendingHostTenant = null;
  /* Счётчик запросов /state: ответ с меньшим seq, чем последний
   * запрошенный, — устаревший и не должен затирать свежие данные. */
  var stateSeq = 0;

  var targetOrigin = "*";
  var hostOrigin = null;
  (function computeTargetOrigin() {
    try {
      if (document.referrer) {
        hostOrigin = new URL(document.referrer).origin;
        targetOrigin = hostOrigin;
      }
    } catch (err) {
      targetOrigin = "*";
      hostOrigin = null;
    }
  })();

  /* Хост может быть как на том же origin, что API, так и на другом (витрина
   * встраивает iframe cross-origin). Принимаем сообщения только от этих двух
   * origin'ов: своей страницы и страницы-встраивателя (document.referrer). */
  function isTrustedHostOrigin(origin) {
    if (origin === location.origin) {
      return true;
    }
    return hostOrigin !== null && origin === hostOrigin;
  }

  var moneyFmt = new Intl.NumberFormat("ru-RU", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  var wholeMoneyFmt = new Intl.NumberFormat("ru-RU", {
    maximumFractionDigits: 0,
  });

  function fmtMoney(value) {
    var n = Number(value);
    if (!isFinite(n)) {
      n = 0;
    }
    /* Целые суммы без копеек: «3 000 ₽» читается быстрее, чем «3 000,00 ₽». */
    var text = Number.isInteger(n) ? wholeMoneyFmt.format(n) : moneyFmt.format(n);
    return text + " ₽";
  }

  function fmtQty(value) {
    var n = Number(value);
    if (!isFinite(n)) {
      return "0";
    }
    if (Number.isInteger(n)) {
      return String(n);
    }
    return n.toFixed(2).replace(".", ",");
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (typeof text === "string") {
      node.textContent = text;
    }
    return node;
  }

  function safeArray(value) {
    return Array.isArray(value) ? value : [];
  }

  /* --- связь с хостом ------------------------------------------------- */

  function postToHost(type, extra) {
    var payload = { source: WIDGET_SOURCE, type: type };
    if (extra) {
      for (var key in extra) {
        if (Object.prototype.hasOwnProperty.call(extra, key)) {
          payload[key] = extra[key];
        }
      }
    }
    try {
      parent.postMessage(payload, targetOrigin);
    } catch (err) {
      /* нет родителя — интерфейс всё равно работает */
    }
  }

  function notifyUnread() {
    postToHost("unread", { count: state.unread });
  }

  function resetUnread() {
    if (state.unread !== 0) {
      state.unread = 0;
      notifyUnread();
    }
  }

  /* --- API ------------------------------------------------------------ */

  function apiFetch(path, options) {
    var controller = new AbortController();
    var timer = setTimeout(function () {
      controller.abort();
    }, CHAT_TIMEOUT_MS);
    var opts = options ? Object.assign({}, options) : {};
    opts.signal = controller.signal;
    opts.headers = Object.assign(
      { "Content-Type": "application/json" },
      opts.headers || {}
    );
    /* Таймер живёт до разбора тела, а не только до заголовков: зависшее
     * чтение json()/text() тоже должно упираться в таймаут, иначе запрос
     * держит composer и «Новый диалог» заблокированными бесконечно. */
    var settled = false;
    function release() {
      if (!settled) {
        settled = true;
        clearTimeout(timer);
      }
    }
    return fetch(path, opts).then(
      function (resp) {
        var rawJson = resp.json;
        var rawText = resp.text;
        resp.json = function () {
          return rawJson.call(resp).then(
            function (data) {
              release();
              return data;
            },
            function (err) {
              release();
              throw err;
            }
          );
        };
        resp.text = function () {
          return rawText.call(resp).then(
            function (data) {
              release();
              return data;
            },
            function (err) {
              release();
              throw err;
            }
          );
        };
        /* Некоторым вызовам тело ответа не нужно (например, `!resp.ok` в
         * loadState). Без явного release их таймаут висел бы все 100 с. */
        resp.release = release;
        return resp;
      },
      function (err) {
        release();
        throw err;
      }
    );
  }

  function readDetail(resp) {
    return resp
      .json()
      .then(function (data) {
        return data && data.detail ? String(data.detail) : "";
      })
      .catch(function () {
        return "";
      });
  }

  /* --- сессия --------------------------------------------------------- */

  function readStoredSession() {
    try {
      return localStorage.getItem(SESSION_KEY);
    } catch (err) {
      return null;
    }
  }

  function setSession(id) {
    if (!id || state.sessionId === id) {
      state.sessionId = id || state.sessionId;
      return;
    }
    state.sessionId = id;
    try {
      localStorage.setItem(SESSION_KEY, id);
    } catch (err) {
      /* приватный режим — сессия живёт до перезагрузки */
    }
  }

  function clearSession() {
    state.sessionId = null;
    try {
      localStorage.removeItem(SESSION_KEY);
    } catch (err) {
      /* ignore */
    }
  }

  function readStoredTenant() {
    try {
      return localStorage.getItem(TENANT_KEY);
    } catch (err) {
      return null;
    }
  }

  function storeTenant(id) {
    try {
      localStorage.setItem(TENANT_KEY, String(id));
    } catch (err) {
      /* приватный режим — выбор живёт до перезагрузки */
    }
  }

  /* --- тенанты -------------------------------------------------------- */

  function findTenant(id) {
    for (var i = 0; i < state.tenants.length; i += 1) {
      if (state.tenants[i] && state.tenants[i].tenant_id === id) {
        return state.tenants[i];
      }
    }
    return null;
  }

  function currentTenant() {
    return findTenant(state.tenantId) || state.tenants[0] || null;
  }

  function tenantZones(tenant) {
    if (!tenant || !Array.isArray(tenant.delivery_zones)) {
      return [];
    }
    return tenant.delivery_zones;
  }

  /* Процент депозита из профиля: 0.2 → «20», 0.155 → «15,5». */
  function depositPercentLabel(tenant) {
    var percent = tenant && tenant.deposit_percent != null
      ? Number(tenant.deposit_percent) * 100
      : 20;
    if (!isFinite(percent) || percent <= 0) {
      percent = 20;
    }
    var rounded = Math.round(percent * 10) / 10;
    return String(rounded).replace(".", ",");
  }

  function depositTermsText(tenant) {
    var min = tenant && tenant.deposit_min_rub != null
      ? Number(tenant.deposit_min_rub)
      : 3000;
    if (!isFinite(min) || min < 0) {
      min = 3000;
    }
    return (
      "Депозит " +
      depositPercentLabel(tenant) +
      "% (мин. " +
      wholeMoneyFmt.format(min) +
      " ₽), остаток — при подтверждении заказа"
    );
  }

  function loadTenants() {
    return fetch("/api/tenants", { headers: { Accept: "application/json" } })
      .then(function (resp) {
        if (!resp.ok) {
          return null;
        }
        return resp.json();
      })
      .then(function (data) {
        if (!data || !Array.isArray(data.tenants) || !data.tenants.length) {
          return;
        }
        state.tenants = data.tenants;
        var ids = state.tenants.map(function (tenant) {
          return tenant.tenant_id;
        });
        var stored = readStoredTenant();
        var target = state.tenantId || pendingHostTenant || stored || data.default_tenant_id;
        if (ids.indexOf(target) === -1) {
          target = data.default_tenant_id;
          if (ids.indexOf(target) === -1) {
            target = ids[0];
          }
        }
        state.tenantId = target;
        applyTenantBranding();
        renderOrderPrefs();
      })
      .catch(function () {
        /* Список тенантов недоступен — интерфейс работает в дефолтном виде. */
      });
  }

  function applyTenantBranding() {
    var tenant = currentTenant();
    if (!tenant) {
      return;
    }
    /* Бренд виджета — «Овернайт». Название магазина и слоган в шапке
     * не показываем: шапка держит только имя продавца и действия. */
    if (brandEl && !brandEl.textContent) {
      brandEl.textContent = "Овернайт";
    }
    if (document.documentElement && document.documentElement.dataset) {
      document.documentElement.dataset.tenant = tenant.tenant_id || "lumber";
    }
  }

  /* Переключение магазина: НОВАЯ сессия с tenant=<id>. Старая переписка
   * этого окна очищается — серверная сессия остаётся со своим тенантом. */
  function switchTenant(id, opts) {
    var tenant = findTenant(id);
    if (!tenant) {
      if (!state.tenants.length) {
        pendingHostTenant = id;
      }
      return;
    }
    pendingHostTenant = null;
    var options = opts || {};
    if (id === state.tenantId && state.sessionId) {
      return;
    }
    state.tenantId = id;
    storeTenant(id);
    applyTenantBranding();
    resetView(false);
    if (options.notifyHost !== false) {
      postToHost("tenant", { tenant: id });
    }
    showToast("Магазин: " + String(tenant.brand_name || tenant.display_name || id));
  }

  /* --- безопасный рендер текста с лёгким markdown ---------------------- */

  /* Сервер и модель иногда приносят внутренние идентификаторы и артикулы.
   * Показываем их человеческим языком: длинный UUID — коротким номером,
   * артикул в скобках и эмодзи-разметку убираем. Транскрипт и сравнение
   * сообщений работают с исходным текстом, меняется только отображение. */
  var LONG_UUID_RE = /\b[0-9a-f]{32}\b/gi;
  var SKU_IN_PARENS_RE = /\s*\([A-Z]{2,}-[A-Z0-9]+(?:-[A-Z0-9]+)*\)/g;
  var BARE_SKU_RE =
    /\b(?:DECK|PLANED|BEAM|SCREW|PAINT|ANTISEPTIC|BRUSHING|THERMO|TILE|GLUE|GROUT|LEVEL)-[A-Z0-9]+(?:-[A-Z0-9]+)*\b/g;
  var EMOJI_RE = /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}]/gu;

  function displayText(text) {
    var out = String(text == null ? "" : text);
    out = out.replace(LONG_UUID_RE, function (uuid) {
      return uuid.slice(0, 8);
    });
    out = out.replace(SKU_IN_PARENS_RE, "");
    out = out.replace(BARE_SKU_RE, "");
    out = out.replace(EMOJI_RE, "");
    out = out.replace(/[ \t]{2,}/g, " ");
    out = out.replace(/[ \t]+([.,;:!?])/g, "$1");
    return out;
  }

  var URL_RE = /https?:\/\/[^\s<>"']+/g;

  function isHttpUrl(raw) {
    try {
      var parsed = new URL(String(raw), location.href);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch (err) {
      return false;
    }
  }

  /* Ссылку на оплату в тексте не дублируем, если она уже нарисована кнопкой
   * в карточке заказа. Если ссылку скрыли, а перед ней остался «пустой»
   * хвост вида «Оплатите по ссылке: » — убираем двоеточие, чтобы не висел
   * обрубок фразы. Остальные ссылки рендерим обычным якорем. */
  function stripEmptyLinkTail(node) {
    if (!node || node.nodeType !== 3) {
      return;
    }
    var text = node.textContent.replace(/[ \t]+$/, "");
    if (text.slice(-1) === ":") {
      node.textContent = text.slice(0, -1).replace(/[ \t]+$/, "");
    }
  }

  var MD_LINK_RE = /\[([^\]]+)\]\(([^)\s]*)\)/g;

  /* Заказ оплачен: статус `paid` или оплата покрыла всю сумму. */
  function isPaidOrder(order) {
    if (!order) {
      return false;
    }
    if (String(order.status || "") === "paid") {
      return true;
    }
    var paid = Number(order.paid_rub);
    var total = Number(order.total_rub);
    return isFinite(paid) && isFinite(total) && total > 0 && paid >= total;
  }

  /* Состояние ссылки на оплату по заказам в /state: «paid» — уже оплачено,
   * «active» — ждёт оплаты, null — ссылка не про текущие заказы. */
  function paymentUrlState(url) {
    var target = String(url == null ? "" : url);
    if (!target) {
      return null;
    }
    var orders = safeArray(state.orders);
    var pending = false;
    for (var i = 0; i < orders.length; i += 1) {
      var order = orders[i];
      if (!order || String(order.confirmation_url || "") !== target) {
        continue;
      }
      if (isPaidOrder(order)) {
        return "paid";
      }
      if (String(order.status || "") === "pending_payment") {
        pending = true;
      }
    }
    return pending ? "active" : null;
  }

  /* Markdown-ссылка `[label](url)` в тексте сообщения. `url` уже нарисован
   * кнопкой → оставляем только подпись (без скобок и пустых `()`); пустой
   * адрес (сервер скрыл его) — тоже только подпись; не-http адрес не
   * превращается в якорь и остаётся исходным текстом. */
  function appendMarkdownLink(container, label, rawUrl) {
    var text = String(label == null ? "" : label);
    var url = String(rawUrl == null ? "" : rawUrl);
    if (!url) {
      container.appendChild(document.createTextNode(text));
      return;
    }
    /* Оплаченный заказ: ссылка мертва, показываем отметку. */
    if (state.paidConfirmationUrls.indexOf(url) !== -1) {
      container.appendChild(el("span", "chat-pay-done", "✓ Оплата получена"));
      return;
    }
    if (!isHttpUrl(url)) {
      container.appendChild(
        document.createTextNode("[" + text + "](" + url + ")")
      );
      return;
    }
    if (state.confirmationUrls.indexOf(url) !== -1) {
      container.appendChild(document.createTextNode(text));
      return;
    }
    var isPayLink = /^оплат/i.test(text) || paymentUrlState(url) === "active";
    if (isPayLink) {
      var btn = document.createElement("a");
      btn.className = "chat-pay-btn";
      btn.href = url;
      btn.target = "_blank";
      btn.rel = "noopener noreferrer";
      btn.textContent = text;
      container.appendChild(btn);
      return;
    }
    var link = document.createElement("a");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = text;
    container.appendChild(link);
  }

  function appendTextWithLinks(container, text) {
    var source = String(text == null ? "" : text);
    var lastIndex = 0;
    var match;
    MD_LINK_RE.lastIndex = 0;
    while ((match = MD_LINK_RE.exec(source)) !== null) {
      if (match.index > lastIndex) {
        appendPlainWithLinks(container, source.slice(lastIndex, match.index));
      }
      appendMarkdownLink(container, match[1], match[2]);
      lastIndex = match.index + match[0].length;
    }
    if (lastIndex < source.length) {
      appendPlainWithLinks(container, source.slice(lastIndex));
    }
  }

  /* Голый текст: http(s) — якорем, кроме ссылок, уже нарисованных кнопкой. */
  function appendPlainWithLinks(container, text) {
    var source = String(text == null ? "" : text);
    var lastIndex = 0;
    var match;
    URL_RE.lastIndex = 0;
    while ((match = URL_RE.exec(source)) !== null) {
      var url = match[0];
      var trailing = "";
      while (/[.,;:!?)\]]$/.test(url)) {
        trailing = url.slice(-1) + trailing;
        url = url.slice(0, -1);
      }
      var before = null;
      if (match.index > lastIndex) {
        before = document.createTextNode(source.slice(lastIndex, match.index));
        container.appendChild(before);
      }
      if (url && state.confirmationUrls.indexOf(url) === -1) {
        if (isHttpUrl(url)) {
          var link = document.createElement("a");
          link.href = url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = url;
          container.appendChild(link);
        } else {
          container.appendChild(document.createTextNode(url));
        }
      } else if (url) {
        /* Ссылка скрыта: если она была единственным «хвостом» фразы —
         * убираем пустое двоеточие перед ней. */
        stripEmptyLinkTail(before || container.lastChild);
      }
      if (trailing) {
        container.appendChild(document.createTextNode(trailing));
      }
      lastIndex = match.index + match[0].length;
    }
    if (lastIndex < source.length) {
      container.appendChild(document.createTextNode(source.slice(lastIndex)));
    }
  }

  /* Инлайн-подсветка: **жирный** через DOM API (без innerHTML), внутри —
   * обычный текст с автоматическими ссылками. */
  function appendInline(container, text) {
    var source = String(text == null ? "" : text);
    var parts = source.split(/(\*\*[^*]+\*\*)/g);
    for (var i = 0; i < parts.length; i += 1) {
      var part = parts[i];
      if (part === "") {
        continue;
      }
      var bold = /^\*\*([^*]+)\*\*$/.exec(part);
      if (bold) {
        var strong = document.createElement("strong");
        /* Внутри жирного — та же безопасная разметка ссылок, иначе URL из
         * `**… https://…**` выводится сырым текстом рядом с кнопкой. */
        appendTextWithLinks(strong, bold[1]);
        container.appendChild(strong);
      } else {
        appendTextWithLinks(container, part);
      }
    }
  }

  /* Построчный рендер: `- ` или `* ` в начале строки → маркер списка, остальное —
   * строка абзаца. Новые узлы только через DOM API. */
  function renderRichText(container, text) {
    var source = String(text == null ? "" : text);
    var lines = source.split("\n");
    for (var i = 0; i < lines.length; i += 1) {
      var line = lines[i];
      var isBullet = /^\s*[-*]\s+/.test(line);
      var block = document.createElement("div");
      block.className = isBullet ? "md-li" : "md-line";
      if (isBullet) {
        block.appendChild(el("span", "md-bullet", "• "));
        appendInline(block, line.replace(/^\s*[-*]\s+/, ""));
      } else {
        appendInline(block, line);
      }
      container.appendChild(block);
    }
  }

  /* --- сообщения ------------------------------------------------------ */

  function isVisibleServerMessage(msg) {
    if (!msg || typeof msg !== "object") {
      return false;
    }
    if (msg.role === "user") {
      return typeof msg.content === "string" && msg.content.length > 0;
    }
    if (msg.role === "assistant") {
      return typeof msg.content === "string" && msg.content.trim().length > 0;
    }
    return false;
  }

  function scrollToBottom() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function botName() {
    return brandEl && brandEl.textContent ? brandEl.textContent : "Овернайт";
  }

  /* Подпись автора — только над сообщениями бота: клиент видит, от кого
   * реплика, не открывая шапку. */
  function authorNode() {
    return el("div", "msg-author", botName());
  }

  function makeBubble(role, text) {
    var wrap = el("div", "msg msg-" + role);
    if (role === "assistant") {
      wrap.appendChild(authorNode());
    }
    var bubble = el("div", "msg-bubble");
    var shown = role === "user" ? text : displayText(text);
    renderRichText(bubble, shown);
    wrap.appendChild(bubble);
    return wrap;
  }

  function appendTyping() {
    var wrap = el("div", "msg msg-assistant typing");
    var bubble = el("div", "msg-bubble");
    /* Три точки фиксированной ширины: облачко не «дышит» при анимации. */
    var dots = el("span", "typing-dots");
    dots.appendChild(el("span", "typing-dot"));
    dots.appendChild(el("span", "typing-dot"));
    dots.appendChild(el("span", "typing-dot"));
    bubble.appendChild(dots);
    wrap.appendChild(authorNode());
    wrap.appendChild(bubble);
    messagesEl.appendChild(wrap);
    scrollToBottom();
    return wrap;
  }

  /* Одна строка прогресса на всё время хода: каждый `status` из SSE
   * заменяет текст предыдущего, `done`/ошибка её убирают. */
  function setProgress(node, text) {
    if (!node || !text) {
      return;
    }
    var bubble = node.querySelector(".msg-bubble");
    if (!bubble) {
      return;
    }
    bubble.textContent = text;
    node.classList.add("msg-progress");
    scrollToBottom();
  }

  function removeNode(node) {
    if (node && node.parentNode) {
      node.parentNode.removeChild(node);
    }
  }

  function removeEmptyState() {
    var hint = document.getElementById("empty-hint");
    if (hint) {
      hint.remove();
    }
    var starts = document.getElementById("quick-starts");
    if (starts) {
      starts.remove();
    }
  }

  /* --- транскрипт ленты ----------------------------------------------- */

  function sameEntry(a, b) {
    return a.role === b.role && a.content === b.content;
  }

  function isLocalEntry(entry) {
    return !!entry && entry.local === true;
  }

  /* Дренённое уведомление в истории — assistant-сообщение, склеенное из
   * текстов уведомлений через "\n\n". Узнаём его, чтобы показать как
   * системные пузыри, а не как второй ответ агента. */
  function looksLikeDrainedNotification(content) {
    if (!state.notificationTexts.length) {
      return false;
    }
    var parts = String(content == null ? "" : content).split(/\n{2,}/);
    if (!parts.length) {
      return false;
    }
    for (var i = 0; i < parts.length; i += 1) {
      if (state.notificationTexts.indexOf(parts[i]) === -1) {
        return false;
      }
    }
    return true;
  }

  function buildDesiredTranscript(serverMessages, notifications) {
    var out = [];
    var visible = safeArray(serverMessages).filter(isVisibleServerMessage);
    for (var i = 0; i < visible.length; i += 1) {
      var msg = visible[i];
      var role = msg.role === "user" ? "user" : "assistant";
      var content = String(msg.content == null ? "" : msg.content);
      if (role === "assistant" && looksLikeDrainedNotification(content)) {
        var parts = content.split(/\n{2,}/);
        for (var j = 0; j < parts.length; j += 1) {
          out.push({ role: "system", content: parts[j] });
        }
        continue;
      }
      out.push({ role: role, content: content });
    }
    var list = safeArray(notifications).slice().sort(function (a, b) {
      return Number(a.id) - Number(b.id);
    });
    for (var k = 0; k < list.length; k += 1) {
      var text = String(list[k].text == null ? "" : list[k].text);
      if (state.notificationTexts.indexOf(text) === -1) {
        state.notificationTexts.push(text);
      }
      out.push({ role: "system", content: text });
    }
    return out;
  }

  function commitEntry(role, content, extraClass) {
    var node = makeBubble(role, content);
    if (extraClass) {
      node.className += " " + extraClass;
    }
    messagesEl.appendChild(node);
    var entry = {
      role: role,
      content: content,
      node: node,
      local: false,
      error: false,
      pending: false,
      attached: null,
    };
    state.transcript.push(entry);
    scrollToBottom();
    return entry;
  }

  /* Снять визуальные метки локальной ошибки с пузыря. Нужно, когда сервер
   * всё-таки сохранил сообщение: сеть упала, а запись прошла. */
  function clearEntryError(entry) {
    if (!entry) {
      return;
    }
    entry.error = false;
    entry.pending = false;
    if (entry.node && entry.node.classList) {
      entry.node.classList.remove("msg-failed", "msg-error", "msg-pending");
    }
  }

  /* Локальная ошибка живёт вместе со своим эхом: как только сервер принял
   * эхо (или эхо больше не «в полёте»), прижатое «Сервис не ответил» —
   * устаревшее и должно исчезнуть. */
  function pruneStaleErrors() {
    for (var i = state.transcript.length - 1; i >= 0; i -= 1) {
      var entry = state.transcript[i];
      if (!isLocalEntry(entry) || !entry.error || !entry.attached) {
        continue;
      }
      if (!isLocalEntry(entry.attached)) {
        removeNode(entry.node);
        state.transcript.splice(i, 1);
      }
    }
  }

  function appendDesired(d) {
    /* Сервер вернул то, что уже висит локальной «недоставленной» копией
     * (редкий таймаут после успешной записи): не плодим второй пузырь,
     * а снимаем метку ошибки. Прижатую к эху ошибку снимет pruneStaleErrors. */
    for (var i = 0; i < state.transcript.length; i += 1) {
      var entry = state.transcript[i];
      if (isLocalEntry(entry) && sameEntry(entry, d)) {
        clearEntryError(entry);
        entry.local = false;
        return entry;
      }
    }
    return commitEntry(d.role, d.content);
  }

  function fullRebuild(desired) {
    /* Локальные записи помнят, после скольких серверных сообщений они
     * стояли: вставляем их на ту же позицию, а не всегда в конец, иначе
     * «в полёте» реплика перепрыгивает ответ агента. */
    var localsByPos = [];
    /* Номер user-записи серверной ленты на момент, когда локальная запись
     * стояла в транскрипте: по нему ищем её эхо в desired. */
    var locUserIndex = new Map();
    var serverCount = 0;
    var userCount = 0;
    for (var i = 0; i < state.transcript.length; i += 1) {
      var entry = state.transcript[i];
      if (isLocalEntry(entry)) {
        if (!localsByPos[serverCount]) {
          localsByPos[serverCount] = [];
        }
        localsByPos[serverCount].push(entry);
        locUserIndex.set(entry, userCount);
      } else {
        serverCount += 1;
        if (entry.role === "user") {
          userCount += 1;
        }
      }
    }
    messagesEl.textContent = "";
    state.transcript = [];
    var hasAny = desired.length > 0;
    for (var q = 0; q < localsByPos.length; q += 1) {
      if (localsByPos[q] && localsByPos[q].length) {
        hasAny = true;
      }
    }
    if (hasAny) {
      removeEmptyState();
    }

    /* Карта «старая локальная запись → новая»: привязанная к эху ошибка
     * должна указывать на свежий узел, иначе после rebuild ссылка мертва.
     * Ключ — сам объект записи: текстовый ключ склеил бы все записи в один. */
    var remap = new Map();
    /* Эхо ищем по номеру среди user-записей, а не по позиции в ленте.
     * Дренаж уведомлений агентом идёт ДО сообщения клиента
     * (AgentLoop.chat вызывает _drain_notifications перед записью user),
     * но распознавание отстаёт на тик:
     * looksLikeDrainedNotification опирается на notificationTexts, которые
     * заполняются в buildDesiredTranscript. Достижим коллапс — ≥2 peek-пузыря
     * и в том же дренаже текст, которого клиент не видел: k пузырей
     * схлопываются в один assistant-пузырь (_drain_notifications клеит их
     * через "\n\n"),
     * и индексы non-local записей расходятся с desired. Номер user-записи
     * устойчив к такой перестройке: вставки/склейки assistant-текста его не
     * сдвигают, поэтому и матчим по нему. */
    var desiredUsers = [];
    for (var u = 0; u < desired.length; u += 1) {
      if (desired[u].role === "user") {
        desiredUsers.push(desired[u]);
      }
    }
    function flushLocals(pos) {
      var bucket = localsByPos[pos];
      if (!bucket) {
        return;
      }
      for (var k = 0; k < bucket.length; k += 1) {
        var loc = bucket[k];
        /* Эхо — только user-запись desired с тем же номером: записи до этой
         * точки уже отрисованы, и их повторное принятие за «эхо» ошибочно
         * съело бы локальную запись. Окно по позициям для этого не годится:
         * после коллапса notification-пузырей позиции не совпадают. */
        var echoIdx = locUserIndex.get(loc);
        var echo = echoIdx === undefined ? null : desiredUsers[echoIdx];
        var already = !!(echo && sameEntry(echo, loc));
        if (already) {
          /* Эхо принято сервером. Его привязанная ошибка устарела —
           * не копируем (иначе «Сервис не ответил» осиротеет). */
          remap.set(loc, null);
          continue;
        }
        /* Ошибка без живого эха бессмысленна: снимаем её вместе с эхом. */
        if (loc.error && loc.attached && !remap.get(loc.attached)) {
          remap.set(loc, null);
          continue;
        }
        var extra = loc.error ? "msg-error" : loc.pending ? "msg-pending" : "";
        var added = commitEntry(loc.role, loc.content, extra);
        /* Флаги локальной записи переживают перерисовку: иначе она
         * «станет серверной», перестанет сверяться и её ошибка зависнет. */
        added.local = true;
        added.error = loc.error === true;
        added.pending = loc.pending === true;
        added.attached = loc.attached ? remap.get(loc.attached) || null : null;
        /* Классы исходного узла копируем как есть: неудачное эхо остаётся
         * msg-failed, а не превращается в розовое msg-error. */
        if (loc.node && loc.node.className) {
          added.node.className = loc.node.className;
        }
        if (
          loc.error &&
          added.node.classList &&
          !added.node.classList.contains("msg-error") &&
          !added.node.classList.contains("msg-failed")
        ) {
          added.node.classList.add("msg-error");
        }
        remap.set(loc, added);
      }
    }

    for (var j = 0; j < desired.length; j += 1) {
      flushLocals(j);
      commitEntry(desired[j].role, desired[j].content);
    }
    for (var p = desired.length; p < localsByPos.length; p += 1) {
      flushLocals(p);
    }
  }

  function syncTranscript(serverMessages, notifications) {
    var desired = buildDesiredTranscript(serverMessages, notifications);
    /* Сначала снимаем заведомо устаревшие локальные ошибки, чтобы полная
     * перерисовка не воскресила «Сервис не ответил» после успешного ответа. */
    pruneStaleErrors();
    /* Инкрементальная дописка безопасна, только если набор скрываемых URL не
     * изменился: старые пузыри уже отрисованы по прежнему набору. */
    var signatureChanged =
      state.confirmationSignature !== state.renderedConfirmationSignature;
    var nonLocal = [];
    for (var i = 0; i < state.transcript.length; i += 1) {
      if (!isLocalEntry(state.transcript[i])) {
        nonLocal.push(state.transcript[i]);
      }
    }
    var prefix = 0;
    while (
      prefix < nonLocal.length &&
      prefix < desired.length &&
      sameEntry(nonLocal[prefix], desired[prefix])
    ) {
      /* Совпавшая запись — это доставленное эхо: сервер её сохранил.
       * Снимаем «в полёте» и возможную метку ошибки, иначе пузырь навсегда
       * остаётся блёклым (opacity .72) рядом с полноценным ответом. */
      clearEntryError(nonLocal[prefix]);
      prefix += 1;
    }
    /* Пустой транскрипт (первый /state ещё не применён или падает) не
     * перестраиваем: без non-local записей номер user-записи у всех локальных
     * равен 0, и индексный матч сверил бы их с самым старым сообщением сервера.
     * Дописка по тексту принимает эхо и самовосстанавливает порядок за тик. */
    if ((signatureChanged || prefix < nonLocal.length) && nonLocal.length) {
      fullRebuild(desired);
      state.renderedConfirmationSignature = state.confirmationSignature;
      pruneStaleErrors();
      return;
    }
    for (var j = prefix; j < desired.length; j += 1) {
      appendDesired(desired[j]);
    }
    state.renderedConfirmationSignature = state.confirmationSignature;
    if (desired.length) {
      removeEmptyState();
    }
    pruneStaleErrors();
  }

  function syncNotificationsMeta(notifications) {
    var list = safeArray(notifications).slice().sort(function (a, b) {
      return Number(a.id) - Number(b.id);
    });
    var firstLoad = !state.notificationsSynced;
    var gainedUnread = 0;
    for (var i = 0; i < list.length; i += 1) {
      var id = Number(list[i].id);
      if (!isFinite(id) || id <= state.lastNotificationId) {
        continue;
      }
      state.lastNotificationId = id;
      if (!firstLoad && document.visibilityState !== "visible") {
        gainedUnread += 1;
      }
    }
    state.notificationsSynced = true;
    if (gainedUnread > 0) {
      state.unread += gainedUnread;
      notifyUnread();
    }
  }

  function appendLocalError(text, sourceEcho) {
    var entry = commitEntry("assistant", text, "msg-error");
    entry.local = true;
    entry.error = true;
    /* Ошибка привязана к эху: когда сервер примет эхо, её нужно убрать. */
    entry.attached = sourceEcho || null;
    return entry;
  }

  function appendPendingEcho(text) {
    var entry = commitEntry("user", text, "msg-pending");
    entry.pending = true;
    return entry;
  }

  function markEchoFailed(entry) {
    if (!entry) {
      return;
    }
    entry.local = true;
    entry.error = true;
    entry.pending = false;
    if (entry.node) {
      if (entry.node.classList) {
        entry.node.classList.remove("msg-pending");
      }
      entry.node.className += " msg-failed";
    }
  }

  /* --- карточка заказа ------------------------------------------------ */

  function latestOrder(orders) {
    var list = safeArray(orders);
    if (!list.length) {
      return null;
    }
    /* list_orders отдаёт DESC: новые первыми, поэтому самый новый — [0]. */
    return list[0];
  }

  function orderStatusNode(order) {
    var raw = String(order.status || "");
    var label = ORDER_STATUS_LABEL[raw] || raw;
    var node = el(
      "span",
      "order-status " + (ORDER_STATUS_CLASS[raw] || ORDER_STATUS_UNKNOWN_CLASS)
    );
    if (raw === "paid") {
      /* Частичный депозит не называется «оплачен»: заказ закрыт по
       * предоплате, остаток ещё ждёт своего часа. */
      var remaining = Number(order.remaining_rub);
      node.textContent =
        isFinite(remaining) && remaining > 0 ? "Депозит оплачен" : "Оплачен";
    } else {
      node.textContent = label;
    }
    return node;
  }

  function hitlNoteNode(request) {
    var status = String(request.status || "");
    var text = HITL_STATUS_LABEL[status] || status;
    if (status === "pending_approval") {
      text += " (Δ " + fmtMoney(request.delta_rub) + ")";
    }
    var node = el("div", "hitl-note", text);
    return node;
  }

  /* Кнопка доплаты по исполненной заявке. `extra_confirmation_url` сервер
   * отдаёт только после успешной доплаты (статус `executed`, вид изменения
   * отличен от отмены): заказ при этом остаётся `paid`, поэтому обычная
   * кнопка «Оплатить» для `pending_payment` тут не сработает. */
  function extraPaymentAction(request) {
    if (!request) {
      return null;
    }
    if (String(request.status || "") !== "executed") {
      return null;
    }
    if (String(request.kind || "") === "cancel") {
      return null;
    }
    /* Кнопка нужна, только пока доплата не подтверждена: бэкенд считает
     * ожидающими `NULL` и `pending`. Любой другой статус ЮKassa
     * (`canceled`, `waiting_for_capture`, `succeeded`, …) оставил бы
     * мёртвую ссылку — такую заявку кнопкой не показываем. */
    var status = request.extra_payment_status;
    var normalized = status == null ? "" : String(status);
    if (normalized !== "" && normalized !== "pending") {
      return null;
    }
    var url = request.extra_confirmation_url;
    if (!url || !isHttpUrl(url)) {
      return null;
    }
    var delta = Number(request.delta_rub);
    var label = isFinite(delta) && delta > 0
      ? "Доплатить " + fmtMoney(delta)
      : "Перейти к оплате";
    return { href: String(url), label: label };
  }

  /* Заявки отображаемого заказа (список приходит от новых к старым). */
  function orderChangeRequests(requests, orderId) {
    var target = String(orderId || "");
    return safeArray(requests).filter(function (request) {
      return request && String(request.order_id || "") === target;
    });
  }

  /* Кнопки доплаты для заказа: каждая валидная заявка — своя кнопка.
   * Единый источник истины: по этому же списку ниже скрываются ссылки
   * в пузырях, чтобы не потерять адрес и не скрыть не нарисованное. */
  function orderExtraPaymentActions(requests, orderId) {
    var actions = [];
    orderChangeRequests(requests, orderId).forEach(function (request) {
      var extra = extraPaymentAction(request);
      if (extra) {
        actions.push(extra);
      }
    });
    return actions;
  }

  function renderOrderCard() {
    var order = latestOrder(state.orders);
    if (!order) {
      orderCardEl.classList.add("is-hidden");
      orderCardEl.textContent = "";
      if (tabOrder) {
        tabOrder.classList.add("is-hidden");
      }
      if (state.activeTab === "order") {
        switchTab("chat", false);
      }
      return;
    }
    orderCardEl.classList.remove("is-hidden");
    orderCardEl.textContent = "";
    if (tabOrder) {
      tabOrder.classList.remove("is-hidden");
    }

    var headline = el("div", "order-line");
    headline.appendChild(el("span", "order-label", "Заказ " + shortId(order.order_id)));
    headline.appendChild(orderStatusNode(order));
    orderCardEl.appendChild(headline);

    var composition = orderCompositionNode(order);
    if (composition) {
      orderCardEl.appendChild(composition);
    }

    orderCardEl.appendChild(orderModesNode(order));
    orderCardEl.appendChild(orderBreakdownNode(order));

    var badges = orderBadges(order);
    if (badges.length) {
      var badgeWrap = el("div", "order-badges");
      badges.forEach(function (badge) {
        badgeWrap.appendChild(badge);
      });
      orderCardEl.appendChild(badgeWrap);
    }

    if (order.status === "pending_payment") {
      var actions = el("div", "order-actions");
      if (order.confirmation_url && isHttpUrl(order.confirmation_url)) {
        var pay = document.createElement("a");
        pay.href = String(order.confirmation_url);
        pay.target = "_blank";
        pay.rel = "noopener noreferrer";
        pay.className = "mini-btn primary";
        pay.textContent = "Оплатить в ЮKassa";
        actions.appendChild(pay);
      } else {
        actions.appendChild(
          el("span", "order-label", "Ссылку пришлёт менеджер")
        );
      }
      var check = el("button", "mini-btn", "Проверить оплату");
      check.type = "button";
      check.addEventListener("click", function () {
        syncPayment(order.order_id);
      });
      actions.appendChild(check);
      orderCardEl.appendChild(actions);
    }

    var orderRequests = orderChangeRequests(
      state.changeRequests,
      order.order_id
    );
    if (orderRequests.length) {
      orderCardEl.appendChild(hitlNoteNode(orderRequests[0]));
    }
    var extras = orderExtraPaymentActions(state.changeRequests, order.order_id);
    if (extras.length) {
      var extraActions = el("div", "order-actions");
      extras.forEach(function (extra) {
        var payExtra = document.createElement("a");
        payExtra.href = extra.href;
        payExtra.target = "_blank";
        payExtra.rel = "noopener noreferrer";
        payExtra.className = "mini-btn primary";
        payExtra.textContent = extra.label;
        extraActions.appendChild(payExtra);
      });
      orderCardEl.appendChild(extraActions);
    }
    // Карточка занимает высоту у ленты: после её перерисовки низ ленты снова виден.
    scrollToBottom();
  }

  function shortId(value) {
    var text = String(value || "");
    if (!text) {
      return text;
    }
    if (/^[0-9a-f]{24,}$/i.test(text)) {
      return text.slice(0, 8);
    }
    return text;
  }

  function syncPayment(orderId) {
    return apiFetch(
      "/api/orders/" + encodeURIComponent(String(orderId)) + "/sync-payment",
      { method: "POST" }
    )
      .then(function (resp) {
        if (!resp.ok) {
          return readDetail(resp).then(function (detail) {
            showToast(detail || "Не удалось проверить оплату");
          });
        }
        /* Тело ответа не читаем — освобождаем таймаут запроса. */
        if (resp.release) {
          resp.release();
        }
        return loadState().then(function () {
          showToast("Статус оплаты обновлён");
        });
      })
      .catch(function () {
        showToast("Сервис не ответил, попробуйте ещё раз");
      });
  }

  /* --- корзина -------------------------------------------------------- */

  function cartItems(snapshot) {
    return snapshot && Array.isArray(snapshot.items) ? snapshot.items : [];
  }

  /* Оформленный заказ блокирует правку корзины: иначе количество и состав
   * разъедутся с уже созданным заказом и ссылкой на оплату. */
  function activeOrder() {
    var order = latestOrder(state.orders);
    if (!order) {
      return null;
    }
    var status = String(order.status || "");
    return status === "pending_payment" || status === "paid" ? order : null;
  }

  /* Сумма к списанию прямо сейчас: полная или депозит с учётом минимума
   * магазина. Считаем по позициям корзины — так же, как сервер. */
  function payableNow(itemsTotal) {
    var prefs = cartSnapshotPrefs();
    if (prefs.payment_mode !== "deposit") {
      return itemsTotal;
    }
    var tenant = currentTenant();
    var percent = tenant && tenant.deposit_percent != null
      ? Number(tenant.deposit_percent)
      : 0.2;
    if (!isFinite(percent) || percent <= 0) {
      percent = 0.2;
    }
    var min = tenant && tenant.deposit_min_rub != null
      ? Number(tenant.deposit_min_rub)
      : 3000;
    if (!isFinite(min) || min < 0) {
      min = 3000;
    }
    var deposit = Math.max(min, Math.round(itemsTotal * percent * 100) / 100);
    return Math.min(itemsTotal, deposit);
  }

  function applyCart(snapshot) {
    state.cartSnapshot = snapshot || null;
    state.cartJson = JSON.stringify(snapshot || null);
    var items = cartItems(snapshot);
    var total = snapshot && snapshot.total_rub ? Number(snapshot.total_rub) : 0;
    var prefs = cartSnapshotPrefs();
    var locked = !!activeOrder();

    cartListEl.textContent = "";
    if (!items.length) {
      cartListEl.appendChild(
        el("div", "cart-empty", "Пока пусто — напишите, что нужно, я посчитаю")
      );
    } else {
      for (var i = 0; i < items.length; i += 1) {
        cartListEl.appendChild(buildCartItem(items[i], locked));
      }
    }

    /* Итого — только позиции, как на бэкенде и в чеке. Доставка в онлайн-
     * расчёт не входит: её показываем отдельной строкой-ориентиром. */
    cartTotalEl.textContent = fmtMoney(total);

    if (cartDeliveryEl) {
      if (prefs.delivery_mode === "delivery") {
        var zone = findZone(currentTenant(), prefs.delivery_zone);
        var zoneName = zone ? String(zone.name) : "доставка";
        var estimate = prefs.delivery_estimate_rub;
        cartDeliveryEl.classList.remove("is-hidden");
        if (cartDeliveryLabelEl) {
          cartDeliveryLabelEl.textContent = "Доставка (" + zoneName + ")";
        }
        if (cartDeliveryValueEl) {
          cartDeliveryValueEl.textContent =
            estimate > 0
              ? "ориентир " + fmtMoney(estimate) + " · оплата при получении"
              : "рассчитывает менеджер · оплата при получении";
        }
      } else {
        cartDeliveryEl.classList.add("is-hidden");
      }
    }

    if (cartDueEl) {
      var order = activeOrder();
      var dueLabel = "К оплате сейчас";
      var dueValue = payableNow(total);
      if (order) {
        var remaining = Number(order.remaining_rub);
        if (isFinite(remaining) && remaining > 0) {
          dueLabel = "Остаток к оплате";
          dueValue = remaining;
        } else {
          dueLabel = "Оплачено";
          dueValue = Number(order.paid_rub) || 0;
        }
      }
      if (cartDueLabelEl) {
        cartDueLabelEl.textContent = dueLabel;
      }
      cartDueEl.textContent = fmtMoney(dueValue);
    }

    if (locked) {
      /* После оформления корзина — только для просмотра, дальше ведёт вкладка
       * «Заказ»; повторно создавать заказ из тех же позиций не нужно. */
      checkoutBtn.disabled = false;
      checkoutBtn.textContent = "Перейти к заказу";
      tabCart.textContent = "Корзина";
      if (orderPrefsEl) {
        orderPrefsEl.classList.add("is-hidden");
      }
    } else {
      checkoutBtn.disabled = items.length === 0;
      checkoutBtn.textContent = "Оформить оплату";
      tabCart.textContent = items.length
        ? "Корзина · " + items.length + " · " + fmtMoney(total)
        : "Корзина";
      if (orderPrefsEl) {
        orderPrefsEl.classList.remove("is-hidden");
      }
    }
    renderOrderPrefs();
    renderCartReservation();
  }

  function buildCartItem(item, locked) {
    var line = item.line || {};
    var row = el("div", "cart-item");

    var head = el("div", "cart-item-head");
    head.appendChild(
      el("div", "cart-item-desc", String(line.description || item.sku || ""))
    );
    row.appendChild(head);

    var unit = UNIT_LABEL[String(line.unit)] || String(line.unit || "");
    var meta = el(
      "div",
      "cart-item-meta",
      fmtQty(line.quantity) +
        " " +
        unit +
        " · " +
        fmtMoney(line.amount)
    );
    row.appendChild(meta);

    if (item.kind === "service") {
      if (item.parent_sku) {
        row.appendChild(el("div", "service-tag", "К основной позиции"));
      }
    }

    if (locked) {
      return row;
    }

    var controls = el("div", "cart-item-controls");
    if (item.kind === "lumber" || item.kind === "piece") {
      var current = Number(item.pieces != null ? item.pieces : line.quantity);
      if (!isFinite(current)) {
        current = 1;
      }
      var minus = el("button", "qty-btn", "−");
      minus.type = "button";
      minus.addEventListener("click", function () {
        var next = Math.max(1, Math.round(current) - 1);
        if (next !== current) {
          patchCartItem([{ sku: item.sku, pieces: next }]);
        }
      });
      var value = el("span", "qty-value", fmtQty(current));
      var plus = el("button", "qty-btn", "+");
      plus.type = "button";
      plus.addEventListener("click", function () {
        patchCartItem([{ sku: item.sku, pieces: Math.round(current) + 1 }]);
      });
      controls.appendChild(minus);
      controls.appendChild(value);
      controls.appendChild(plus);
    }

    var remove = el("button", "remove-btn", "×");
    remove.type = "button";
    remove.title = "Удалить";
    remove.addEventListener("click", function () {
      patchCartItem([{ sku: item.sku, remove: true }]);
    });
    controls.appendChild(remove);

    row.appendChild(controls);
    return row;
  }

  function patchCartItem(changes) {
    if (!state.sessionId) {
      showToast("Сначала отправьте сообщение");
      return;
    }
    var path =
      "/api/sessions/" + encodeURIComponent(state.sessionId) + "/cart";
    apiFetch(path, {
      method: "PATCH",
      body: JSON.stringify({ changes: { items: changes } }),
    })
      .then(function (resp) {
        if (!resp.ok) {
          return readDetail(resp).then(function (detail) {
            showToast(detail || "Не удалось изменить корзину");
          });
        }
        return resp.json().then(function (snapshot) {
          applyCart(snapshot);
          renderOrderCard();
        });
      })
      .catch(function () {
        showToast("Сервис не ответил, попробуйте ещё раз");
      });
  }

  /* --- режимы оплаты и доставки ---------------------------------------- */

  function findZone(tenant, zoneId) {
    var zones = tenantZones(tenant);
    for (var i = 0; i < zones.length; i += 1) {
      if (zones[i] && String(zones[i].zone_id) === String(zoneId)) {
        return zones[i];
      }
    }
    return null;
  }

  function cartSnapshotPrefs() {
    var snap = state.cartSnapshot || {};
    return {
      payment_mode: snap.payment_mode === "deposit" ? "deposit" : "full",
      delivery_mode: snap.delivery_mode === "delivery" ? "delivery" : "pickup",
      delivery_zone: snap.delivery_zone ? String(snap.delivery_zone) : "",
      delivery_estimate_rub: Number(snap.delivery_estimate_rub) || 0,
    };
  }

  function renderOrderPrefs() {
    var tenant = currentTenant();
    if (!tenant) {
      return;
    }
    var prefs = cartSnapshotPrefs();

    if (paymentModeEl) {
      paymentModeEl.textContent = "";
      [
        { id: "full", label: "Оплата полностью" },
        { id: "deposit", label: "Депозит " + depositPercentLabel(tenant) + "%" },
      ].forEach(function (mode) {
        var btn = el(
          "button",
          "seg-btn" + (prefs.payment_mode === mode.id ? " is-active" : ""),
          mode.label
        );
        btn.type = "button";
        btn.dataset.payment = mode.id;
        btn.addEventListener("click", function () {
          setCartPrefs({ payment_mode: mode.id });
        });
        paymentModeEl.appendChild(btn);
      });
    }

    if (deliveryModeEl) {
      deliveryModeEl.textContent = "";
      var zones = tenantZones(tenant);
      if (!zones.length) {
        deliveryModeEl.appendChild(
          el("span", "pref-hint", "Зоны доставки не заданы")
        );
      } else {
        zones.forEach(function (zone) {
          var zoneId = String(zone.zone_id || "");
          var isPickup = zoneId === "pickup";
          var active = prefs.delivery_zone === zoneId;
          if (!prefs.delivery_zone && isPickup) {
            active = true;
          }
          var estimate = Number(zone.estimate_rub);
          var label = isPickup
            ? "Самовывоз"
            : String(zone.name || zoneId) +
              (isFinite(estimate) && estimate > 0
                ? " · " + wholeMoneyFmt.format(estimate) + " ₽"
                : "");
          var btn = el("button", "seg-btn" + (active ? " is-active" : ""), label);
          btn.type = "button";
          btn.dataset.zone = zoneId;
          btn.addEventListener("click", function () {
            setDeliveryZone(this.dataset.zone);
          });
          deliveryModeEl.appendChild(btn);
        });
      }
    }

    }

  function setCartPrefs(changes) {
    if (!state.sessionId) {
      showToast("Сначала отправьте сообщение — корзина появится после расчёта");
      return;
    }
    var path =
      "/api/sessions/" + encodeURIComponent(state.sessionId) + "/cart";
    apiFetch(path, {
      method: "PATCH",
      body: JSON.stringify({ changes: changes }),
    })
      .then(function (resp) {
        if (!resp.ok) {
          return readDetail(resp).then(function (detail) {
            showToast(detail || "Не удалось изменить условия заказа");
          });
        }
        /* Ответ PATCH не содержит режимов — перечитываем состояние. */
        if (resp.release) {
          resp.release();
        }
        return loadState();
      })
      .catch(function () {
        showToast("Сервис не ответил, попробуйте ещё раз");
      });
  }

  function setDeliveryZone(zoneId) {
    var isPickup = zoneId === "pickup";
    setCartPrefs({
      delivery_mode: isPickup ? "pickup" : "delivery",
      delivery_zone: zoneId,
    });
  }

  function breakdownRow(label, value, extraClass) {
    var row = el("div", "breakdown-row" + (extraClass ? " " + extraClass : ""));
    row.appendChild(el("span", "breakdown-label", label));
    row.appendChild(el("span", "breakdown-value", String(value)));
    return row;
  }

  function orderCompositionNode(order) {
    var items = safeArray(order.items);
    if (!items.length) {
      return null;
    }
    var box = el("div", "order-items");
    items.forEach(function (item) {
      var line = item.line || {};
      var row = el("div", "order-item-row");
      var name = String(line.description || item.sku || "Позиция");
      row.appendChild(el("span", "order-item-name", name));
      row.appendChild(el("span", "order-item-sum", fmtMoney(line.amount)));
      box.appendChild(row);
    });
    return box;
  }

  /* Депозит равен минимальной сумме магазина: подписываем это явно, иначе
   * «20%» на маленьком заказе выглядит ошибкой. */
  function depositHitsMin(order) {
    var tenant = currentTenant();
    var min = tenant && tenant.deposit_min_rub != null
      ? Number(tenant.deposit_min_rub)
      : 3000;
    var deposit = Number(order.deposit_rub);
    return isFinite(min) && isFinite(deposit) && Math.abs(deposit - min) <= 0.5;
  }

  /* Режим оплаты и способ получения — условие сделки, а не мелочь. */
  function orderModesNode(order) {
    var box = el("div", "order-modes");
    var modeText = "Оплата: полностью";
    if (String(order.payment_mode || "full") === "deposit") {
      var tenant = currentTenant();
      var min = tenant && tenant.deposit_min_rub != null
        ? Number(tenant.deposit_min_rub)
        : 3000;
      modeText = depositHitsMin(order)
        ? "Оплата: депозит, мин. " + fmtMoney(min)
        : "Оплата: депозит " + depositPercentLabel(tenant) + "%";
    }
    box.appendChild(el("span", "", modeText));
    box.appendChild(el("span", "", deliveryShortLabel(order)));
    return box;
  }

  function deliveryShortLabel(order) {
    if (String(order.delivery_mode || "pickup") !== "delivery") {
      return "Получение: самовывоз";
    }
    var zone = findZone(currentTenant(), order.delivery_zone);
    var name = zone ? String(zone.name) : String(order.delivery_zone || "доставка");
    return "Получение: доставка · " + name;
  }

  function orderBreakdownNode(order) {
    var box = el("div", "order-breakdown");
    var total = Number(order.total_rub);
    if (isFinite(total)) {
      box.appendChild(breakdownRow("Итого", fmtMoney(total), "sum"));
    }
    if (String(order.payment_mode || "full") === "deposit") {
      /* После оплаты строка «Депозит» дублирует «Оплачено» — не рисуем её. */
      if (String(order.status || "") !== "paid") {
        var tenant = currentTenant();
        var min = tenant && tenant.deposit_min_rub != null
          ? Number(tenant.deposit_min_rub)
          : 3000;
        var depositLabel = depositHitsMin(order)
          ? "Депозит, мин. " + fmtMoney(min)
          : "Депозит " + depositPercentLabel(tenant) + "%";
        box.appendChild(breakdownRow(depositLabel, fmtMoney(order.deposit_rub)));
      }
      box.appendChild(breakdownRow("Оплачено", fmtMoney(order.paid_rub)));
      box.appendChild(
        breakdownRow("Остаток к оплате", fmtMoney(order.remaining_rub), "strong")
      );
    } else {
      var paid = Number(order.paid_rub);
      if (isFinite(paid) && paid > 0) {
        box.appendChild(breakdownRow("Оплачено", fmtMoney(paid)));
      }
    }
    if (String(order.delivery_mode || "pickup") === "delivery") {
      var estimate = Number(order.delivery_estimate_rub);
      var zone = findZone(currentTenant(), order.delivery_zone);
      var label = "Доставка" + (zone ? " (" + String(zone.name) + ")" : "");
      box.appendChild(
        breakdownRow(label, isFinite(estimate) ? fmtMoney(estimate) : "—")
      );
    }
    return box;
  }

  function orderMsBadge(order) {
    var status = String(order.ms_sync_status || "not_configured");
    if (status === "failed") {
      return el(
        "span",
        "badge badge-warn",
        "Склад: повторная синхронизация"
      );
    }
    /* Без подтверждённого складского резерва бейдж не рисуем: он обещал бы
     * удержание товара, которого за заказом нет. */
    return null;
  }

  function orderReservationBadge(order) {
    var iso = order.reservation_expires_at;
    if (!iso) {
      return null;
    }
    var ts = Date.parse(String(iso));
    if (!isFinite(ts)) {
      return null;
    }
    if (ts < Date.now()) {
      return el("span", "badge badge-expired", "Резерв истёк");
    }
    var hhmm = "11:00";
    try {
      hhmm = new Intl.DateTimeFormat("ru-RU", {
        timeZone: "Europe/Moscow",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      }).format(new Date(ts));
    } catch (err) {
      /* без поддержки таймзоны оставляем дефолтную подпись */
    }
    return el("span", "badge badge-reserve", "Резерв до " + hhmm + " МСК");
  }

  function orderBadges(order) {
    if (!order || String(order.status || "") === "cancelled") {
      return [];
    }
    var badges = [];
    var ms = orderMsBadge(order);
    if (ms) {
      badges.push(ms);
    }
    var reserve = orderReservationBadge(order);
    if (reserve) {
      badges.push(reserve);
    }
    return badges;
  }

  function deliverySummary(order) {
    if (String(order.delivery_mode || "pickup") !== "delivery") {
      return "Самовывоз со склада";
    }
    var zone = findZone(currentTenant(), order.delivery_zone);
    var name = zone ? String(zone.name) : String(order.delivery_zone || "доставка");
    var estimate = Number(order.delivery_estimate_rub);
    return (
      "Доставка (" +
      name +
      ")" +
      (isFinite(estimate) && estimate > 0
        ? ": " + wholeMoneyFmt.format(estimate) + " ₽"
        : "")
    );
  }

  function renderCartReservation() {
    if (!cartReservationEl) {
      return;
    }
    var order = latestOrder(state.orders);
    cartReservationEl.textContent = "";
    var badges = orderBadges(order);
    if (!badges.length) {
      cartReservationEl.classList.add("is-hidden");
      return;
    }
    cartReservationEl.classList.remove("is-hidden");
    badges.forEach(function (badge) {
      cartReservationEl.appendChild(badge);
    });
  }

  /* Демо-подсказки: только вопросы, которые ведут к расчёту. Оплата и
   * доставка обсуждаются в диалоге, а не чипами на пустом старте. */
  function quickStartChips(tenantId) {
    if (tenantId === "tiles") {
      return [
        "Посчитайте керамогранит на пол по размерам",
        "Нужна резка и раскладка керамогранита",
        "Какие размеры керамогранита есть?",
      ];
    }
    return [
      "Посчитайте заказ по размерам с допуслугой",
      "Сколько стоит покраска?",
      "Какие доски есть в наличии?",
    ];
  }

  /* --- контакт -------------------------------------------------------- */

  function renderContactState() {
    if (!contactSavedEl) {
      return;
    }
    var hasContact = !!(state.clientName || state.clientContact);
    /* Разовое подтверждение не висит над полем ввода постоянно: после
     * сохранения блок контакта просто убирается с экрана. */
    contactSavedEl.textContent = "";
    contactSavedEl.classList.add("is-hidden");
    if (hasContact) {
      if (contactToggle) {
        contactToggle.classList.add("is-hidden");
      }
      contactForm.classList.add("is-hidden");
      state.contactRequiredHandled = true;
    } else {
      if (contactToggle) {
        contactToggle.classList.remove("is-hidden");
      }
      /* Контакт обязателен (чек 54-ФЗ) и ещё не указан: раскрываем форму
       * сами один раз, чтобы клиент не искал переключатель. Пользователь
       * может свернуть её обратно — повторно не навязываем. */
      if (state.requireContact && !state.contactRequiredHandled) {
        state.contactRequiredHandled = true;
        contactForm.classList.remove("is-hidden");
      }
    }
  }

  function updateContactSaveState() {
    /* Для чека нужен телефон или email; имя необязательно. */
    var hasContact = !!contactValue.value.trim();
    contactSave.disabled = !hasContact;
  }

  function saveContact() {
    var name = contactName.value.trim();
    var contact = contactValue.value.trim();
    if (!contact) {
      showToast("Укажите телефон или email — он нужен для чека");
      contactValue.focus();
      return;
    }
    /* Пока первый /api/chat в полёте, сессии ещё нет: отправка контакта
     * создала бы вторую сессию и потеряла начатый диалог. */
    if (chatBusy && !state.sessionId) {
      showToast("Дождитесь ответа, затем сохраните контакт");
      return;
    }
    var ensure = state.sessionId
      ? Promise.resolve(state.sessionId)
      : createSessionViaMessage();
    ensure
      .then(function (sessionId) {
        if (!sessionId) {
          showToast("Не удалось создать диалог");
          return null;
        }
        return apiFetch(
          "/api/sessions/" + encodeURIComponent(sessionId) + "/contact",
          {
            method: "PATCH",
            body: JSON.stringify({ client_name: name, client_contact: contact }),
          }
        )
          .then(function (resp) {
            if (!resp.ok) {
              return readDetail(resp).then(function (detail) {
                showToast(detail || "Не удалось сохранить контакт");
              });
            }
            /* Тело ответа не читаем, поэтому освобождаем таймер apiFetch
             * явно — иначе он висит до CHAT_TIMEOUT_MS. */
            if (resp.release) {
              resp.release();
            }
            showToast("Контакт сохранён");
            contactForm.classList.add("is-hidden");
            state.clientName = name || state.clientName;
            state.clientContact = contact || state.clientContact;
            renderContactState();
          });
      })
      .catch(function () {
        showToast("Сервис не ответил, попробуйте ещё раз");
      });
  }

  function setComposerBusy(busy) {
    chatBusy = busy;
    if (sendBtn) {
      sendBtn.disabled = busy;
    }
    /* Пока ответ в полёте, «Новый диалог» молча не сработает — честно
     * блокируем кнопку и подсказываем причину. */
    if (newDialogBtn) {
      newDialogBtn.disabled = busy;
      /* title disabled-кнопки браузер обычно не показывает: держим подпись
       * стабильной, а причину блокировки сообщаем через aria-label. */
      newDialogBtn.title = "Новый диалог";
      if (busy) {
        newDialogBtn.setAttribute(
          "aria-label",
          "Новый диалог: дождитесь ответа"
        );
      } else {
        newDialogBtn.removeAttribute("aria-label");
      }
    }
  }

  function beginChatRequest() {
    chatInFlight = true;
    setComposerBusy(true);
  }

  function endChatRequest() {
    chatInFlight = false;
    setComposerBusy(false);
  }

  /* Показать неудачу отправки. Если ленту уже перерисовали (новый диалог),
   * эха в транскрипте нет — ошибку не тащим в чужую переписку, только тост. */
  function failEcho(echo, text, opts) {
    if (state.transcript.indexOf(echo) === -1) {
      showToast("Сервис не ответил, попробуйте ещё раз");
      return;
    }
    markEchoFailed(echo);
    appendLocalError(text, echo);
    if (opts && opts.silent) {
      showToast("Сервис не ответил, попробуйте ещё раз");
    }
  }

  /* Разбор одного SSE-потока: кадры разделены пустой строкой, поля `event:`
   * и `data:` (data может быть многострочным). Возвращает недочитанный
   * хвост буфера. */
  function consumeSseBuffer(buffer, onEvent) {
    var rest = buffer;
    var boundary = rest.indexOf("\n\n");
    while (boundary !== -1) {
      var frame = rest.slice(0, boundary);
      rest = rest.slice(boundary + 2);
      var eventName = "message";
      var dataLines = [];
      frame.split("\n").forEach(function (line) {
        if (line.indexOf("event:") === 0) {
          eventName = line.slice(6).trim();
        } else if (line.indexOf("data:") === 0) {
          dataLines.push(line.slice(5).trim());
        }
      });
      if (dataLines.length) {
        var payload = null;
        try {
          payload = JSON.parse(dataLines.join("\n"));
        } catch (parseError) {
          payload = null;
        }
        onEvent(eventName, payload);
      }
      boundary = rest.indexOf("\n\n");
    }
    return rest;
  }

  /* POST /api/chat/stream с чтением SSE через fetch + ReadableStream
   * (EventSource не умеет POST). Промис резолвится финальным `done` или
   * отклоняется: обрыв/ошибка/недоступность — повод для одного fallback. */
  function streamChat(body, onStatus) {
    var controller = new AbortController();
    var timer = setTimeout(function () {
      controller.abort();
    }, CHAT_TIMEOUT_MS);
    function finish() {
      clearTimeout(timer);
    }
    return fetch("/api/chat/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify(body),
      signal: controller.signal,
    }).then(
      function (resp) {
        var contentType = resp.headers.get("content-type") || "";
        if (
          !resp.ok ||
          !resp.body ||
          contentType.indexOf("text/event-stream") === -1
        ) {
          finish();
          throw new Error("stream unavailable");
        }
        var reader = resp.body.getReader();
        var decoder = new TextDecoder("utf-8");
        var buffer = "";
        var done = null;
        var streamError = null;
        var fatalError = null;
        function pump() {
          return reader.read().then(function (chunk) {
            if (chunk.done) {
              if (done) {
                return done;
              }
              throw new Error(streamError || "stream interrupted");
            }
            buffer += decoder.decode(chunk.value, { stream: true });
            buffer = consumeSseBuffer(buffer, function (eventName, payload) {
              if (eventName === "status") {
                if (payload && payload.message) {
                  onStatus(String(payload.message));
                }
              } else if (eventName === "done") {
                done = payload || {};
              } else if (eventName === "error") {
                fatalError =
                  payload && payload.detail
                    ? String(payload.detail)
                    : "ошибка сервиса";
                streamError = fatalError;
              }
            });
            if (fatalError) {
              /* Сервер уже завершил ход ошибкой (возможно, после платёжного
               * инструмента). Повтор через /api/chat запустил бы второй ход,
               * поэтому помечаем ошибку как окончательную. */
              var failure = new Error(fatalError);
              failure.streamFatal = true;
              throw failure;
            }
            return pump();
          });
        }
        return pump().then(function (result) {
          finish();
          try {
            reader.cancel();
          } catch (cancelError) {
            /* поток уже закрыт */
          }
          return result;
        }, function (error) {
          finish();
          try {
            reader.cancel();
          } catch (cancelError) {
            /* поток уже закрыт */
          }
          throw error;
        });
      },
      function (error) {
        finish();
        throw error;
      }
    );
  }

  /* Обычный POST /api/chat — резервный путь, если поток недоступен. */
  function plainChat(body) {
    return apiFetch("/api/chat", {
      method: "POST",
      body: JSON.stringify(body),
    }).then(function (resp) {
      if (!resp.ok) {
        return readDetail(resp).then(function (detail) {
          throw new Error(detail || "чат недоступен");
        });
      }
      return resp.json();
    });
  }

  /* Единая отправка: сначала поток с индикаторами, при сбое — один
   * прозрачный повтор через /api/chat. Эхо рисуется сразу и помечается
   * «в полёте»; ответ сервера не дублируем вручную — после завершения
   * запроса транскрипт подтягивается из state и сверяется по содержимому.
   *
   * Single-flight: пока запрос в полёте, повторный вызов (сохранение контакта
   * новичком, повторный Enter) получает тот же промис и НЕ открывает вторую
   * сессию без session_id. */
  function postChat(message, options) {
    if (chatPromise) {
      return chatPromise;
    }
    var opts = options || {};
    removeEmptyState();
    var echo = appendPendingEcho(message);
    var typing = appendTyping();
    beginChatRequest();
    var body = { message: message };
    if (state.sessionId) {
      body.session_id = state.sessionId;
    } else if (state.tenantId) {
      /* tenant применяется сервером только при создании новой сессии. */
      body.tenant = state.tenantId;
    }
    var chain = streamChat(body, function (text) {
      setProgress(typing, text);
    })
      .then(
        function (data) {
          removeNode(typing);
          if (data && data.session_id) {
            setSession(String(data.session_id));
          }
          return state.sessionId;
        },
        function (streamError) {
          /* Клиентский таймаут (AbortController): агент мог успеть дойти до
           * платёжного инструмента. Повторный `/api/chat` создал бы второй
           * ход и потенциально второй платёж, поэтому здесь fallback
           * запрещён — просим не дублировать отправку. */
          if (streamError && streamError.name === "AbortError") {
            removeNode(typing);
            failEcho(
              echo,
              "Ответ занимает дольше обычного. Не отправляйте сообщение повторно — обновите страницу через минуту и проверьте заказ.",
              opts
            );
            return null;
          }
          /* Сервер прислал `event: error`: ход уже завершён, повторять его
           * нельзя — это мог быть второй платёжный ход. */
          if (streamError && streamError.streamFatal) {
            removeNode(typing);
            failEcho(echo, streamError.message || "Сервис ответил ошибкой", opts);
            return null;
          }
          /* Поток недоступен или оборвался — один прозрачный fallback. */
          var streamDetail =
            streamError &&
            streamError.message &&
            streamError.message !== "stream unavailable" &&
            streamError.message !== "stream interrupted"
              ? streamError.message
              : "";
          return plainChat(body).then(
            function (data) {
              removeNode(typing);
              if (data && data.session_id) {
                setSession(String(data.session_id));
              }
              return state.sessionId;
            },
            function (error) {
              removeNode(typing);
              failEcho(
                echo,
                streamDetail ||
                  (error && error.message) ||
                  "Сервис не ответил, попробуйте ещё раз или позвоните",
                opts
              );
              return null;
            }
          );
        }
      )
      .catch(function () {
        removeNode(typing);
        failEcho(
          echo,
          "Сервис не ответил, попробуйте ещё раз или позвоните",
          opts
        );
        return null;
      });
    chatPromise = chain.then(
      function (sessionId) {
        endChatRequest();
        chatPromise = null;
        return loadState().then(function () {
          return sessionId;
        });
      },
      function (err) {
        /* Непредвиденный сбой не должен навсегда заблокировать отправку. */
        endChatRequest();
        chatPromise = null;
        throw err;
      }
    );
    return chatPromise;
  }

  function createSessionViaMessage() {
    if (state.sessionId) {
      return Promise.resolve(state.sessionId);
    }
    return postChat("Здравствуйте!", { silent: true });
  }

  /* --- отправка сообщений --------------------------------------------- */

  function autoGrow() {
    inputEl.style.height = "auto";
    var next = Math.min(inputEl.scrollHeight, 120);
    inputEl.style.height = next + "px";
  }

  function sendMessage(text) {
    if (chatBusy) {
      return;
    }
    var message = String(text == null ? inputEl.value : text).trim();
    if (!message) {
      return;
    }
    inputEl.value = "";
    autoGrow();
    postChat(message, {});
  }

  /* «Позвать менеджера»: POST эскалации и системная реплика в ленте.
   * Ошибка не роняет чат — только нейтральный тост. */
  function escalateToManager() {
    if (!state.sessionId) {
      showToast("Сначала напишите сообщение — затем передадим менеджеру");
      return;
    }
    if (escalateBtn) {
      escalateBtn.disabled = true;
    }
    apiFetch(
      "/api/sessions/" + encodeURIComponent(state.sessionId) + "/escalate",
      {
        method: "POST",
        body: JSON.stringify({ reason: "client_request" }),
      }
    )
      .then(function (resp) {
        if (!resp.ok) {
          return readDetail(resp).then(function (detail) {
            showToast(detail || "Не удалось передать менеджеру");
          });
        }
        return resp.json().then(function () {
          removeEmptyState();
          var entry = commitEntry(
            "system",
            "Передал менеджеру: ответит как можно скорее в рабочее время (пн–пт 10:00–18:00 МСК)."
          );
          /* Локальная запись: сервер эту реплику не хранит. */
          entry.local = true;
          showToast("Передал менеджеру");
        });
      })
      .catch(function () {
        showToast("Не удалось передать менеджеру, попробуйте ещё раз");
      })
      .then(function () {
        if (escalateBtn) {
          escalateBtn.disabled = false;
        }
      });
  }

  /* --- состояние ------------------------------------------------------ */

  function loadState() {
    stateSeq += 1;
    var seq = stateSeq;
    if (!state.sessionId) {
      applyCart(state.cartSnapshot);
      return Promise.resolve();
    }
    var path =
      "/api/sessions/" + encodeURIComponent(state.sessionId) + "/state";
    return apiFetch(path, { method: "GET" })
      .then(function (resp) {
        /* Устаревший ответ: пока он летел, был запрошен более свежий (или
         * пользователь начал новый диалог) — иначе старые данные затрут
         * только что полученные сообщения. */
        if (seq < stateSeq) {
          /* Тело не читаем — явно освобождаем таймаут запроса. */
          if (resp.release) {
            resp.release();
          }
          return;
        }
        if (resp.status === 404) {
          /* 404 бывает «свой» (движок пересоздал БД, сессии нет) и «чужой»
           * (старая сборка без маршрута, прокси, другой порт). Сбрасываем
           * представление только для своего: тело начинается с «сессия ».
           * На чужой 404 молчим — следующий тик повторит запрос. */
          return readDetail(resp).then(function (detail) {
            if (seq < stateSeq) {
              return;
            }
            if (String(detail).indexOf("сессия ") !== 0) {
              return;
            }
            /* Пока /api/chat в полёте, не сбрасываем: иначе ошибка
             * незавершённого чата долетит уже в новый диалог. */
            if (chatInFlight) {
              return;
            }
            resetView(false);
          });
        }
        if (!resp.ok) {
          if (resp.release) {
            resp.release();
          }
          return;
        }
        return resp.json().then(function (data) {
          if (seq < stateSeq) {
            return;
          }
          applyState(data);
        });
      })
      .catch(function (err) {
        /* Исключение внутри applyState иначе недиагностируемо: в сети 200,
         * а в DOM пусто. Логируем контекст и ждём следующего тика. */
        if (typeof console !== "undefined" && console.warn) {
          console.warn(
            "widget: не удалось применить состояние сессии",
            state.sessionId,
            err
          );
        }
      });
  }

  function applyState(data) {
    if (!data || typeof data !== "object") {
      return;
    }
    if (data.session_id && !state.sessionId) {
      setSession(data.session_id);
    }

    /* Серверная сессия закреплена за своим тенантом: переключатель и
     * брендинг показывают именно его, даже если в localStorage другой. */
    if (
      data.tenant_id &&
      data.tenant_id !== state.tenantId &&
      findTenant(data.tenant_id)
    ) {
      state.tenantId = String(data.tenant_id);
      storeTenant(state.tenantId);
      applyTenantBranding();
    }

    /* confirmationUrls нужны синхронно во время рендера ленты (скрываем
     * текстовую ссылку на оплату), поэтому обновляем их до syncTranscript. */
    state.orders = safeArray(data.orders);
    state.changeRequests = safeArray(data.change_requests);
    state.confirmationUrls = collectConfirmationUrls(
      state.orders,
      state.changeRequests
    );
    state.paidConfirmationUrls = collectPaidConfirmationUrls(state.orders);
    state.confirmationSignature =
      confirmationUrlsSignature(state.confirmationUrls) +
      "|paid:" +
      state.paidConfirmationUrls.join("|");

    /* Пока запрос /api/chat в полёте, транскрипт не трогаем: иначе poll
     * нарисует эхо пользователя второй раз раньше, чем сервер сохранит
     * сообщение. Остальное состояние (корзина, заказы) обновляем. */
    if (!chatInFlight) {
      syncTranscript(data.messages, data.notifications);
      syncNotificationsMeta(data.notifications);
    }

    var nextCartJson = JSON.stringify(data.cart || null);
    if (nextCartJson !== state.cartJson) {
      applyCart(data.cart);
    }

    var nextOrdersJson = JSON.stringify(state.orders) +
      "|" +
      JSON.stringify(state.changeRequests);
    if (nextOrdersJson !== state.ordersJson) {
      state.ordersJson = nextOrdersJson;
      renderOrderCard();
      /* Оформленный заказ меняет режим корзины (только просмотр), а не её
       * состав — пересобираем футер и подписи вкладок. */
      applyCart(state.cartSnapshot);
    }
    /* Новая ссылка на оплату (первый заказ или доплата) — показываем её
     * на отдельной вкладке «Заказ», чтобы окно оплаты не спорило с чатом. */
    var orderPaySignature = state.confirmationUrls.join("|");
    if (orderPaySignature && orderPaySignature !== state.orderPaySignature) {
      state.orderPaySignature = orderPaySignature;
      /* Первый снимок состояния — это восстановление уже созданного
       * заказа; авто-переход нужен только когда ссылка появилась в ходе
       * текущего диалога. */
      if (state.orderHydrated) {
        switchTab("order", false);
      }
    } else if (!orderPaySignature) {
      state.orderPaySignature = "";
    }
    state.orderHydrated = true;
    renderCartReservation();

    state.clientName = data.client_name ? String(data.client_name) : "";
    state.clientContact = data.client_contact
      ? String(data.client_contact)
      : "";
    state.requireContact = data.require_contact === true;
    if (data.client_name && !contactName.value) {
      contactName.value = String(data.client_name);
    }
    if (data.client_contact && !contactValue.value) {
      contactValue.value = String(data.client_contact);
    }
    renderContactState();
    updateContactSaveState();
  }

  function collectConfirmationUrls(orders, requests) {
    /* Скрывать в пузырях нужно только те ссылки, которые реально нарисованы
     * кнопкой в карточке: иначе текст остался бы без ссылки вовсе. Карточка
     * показывает один (самый новый) заказ — с ним и сверяемся. */
    var urls = [];
    var order = latestOrder(orders);
    if (!order) {
      return urls;
    }
    if (
      order.status === "pending_payment" &&
      order.confirmation_url &&
      isHttpUrl(order.confirmation_url)
    ) {
      urls.push(String(order.confirmation_url));
    }
    orderExtraPaymentActions(requests, order.order_id).forEach(function (extra) {
      urls.push(extra.href);
    });
    return urls;
  }

  /* Ссылки на оплату по уже оплаченным заказам — для отметки в пузырях. */
  function collectPaidConfirmationUrls(orders) {
    var urls = [];
    safeArray(orders).forEach(function (order) {
      if (
        isPaidOrder(order) &&
        order.confirmation_url &&
        isHttpUrl(order.confirmation_url)
      ) {
        urls.push(String(order.confirmation_url));
      }
    });
    return urls;
  }

  /* Подпись набора скрываемых URL: порядок не важен, важен состав. */
  function confirmationUrlsSignature(urls) {
    return safeArray(urls)
      .map(function (url) {
        return String(url);
      })
      .sort()
      .join("|");
  }

  /* --- вкладки -------------------------------------------------------- */

  function switchTab(name, focusComposer) {
    if (!tabOrder || tabOrder.classList.contains("is-hidden")) {
      if (name === "order") {
        name = "chat";
      }
    }
    state.activeTab = name;
    var shouldFocus = focusComposer === undefined ? true : focusComposer;
    [
      { name: "chat", tab: tabChat, panel: panelChat },
      { name: "cart", tab: tabCart, panel: panelCart },
      { name: "order", tab: tabOrder, panel: panelOrder },
    ].forEach(function (item) {
      if (!item.tab || !item.panel) {
        return;
      }
      var isActive = item.name === name;
      item.tab.classList.toggle("is-active", isActive);
      item.tab.setAttribute("aria-selected", isActive ? "true" : "false");
      item.panel.classList.toggle("is-hidden", !isActive);
    });
    if (name === "chat" && shouldFocus) {
      setTimeout(function () {
        inputEl.focus();
      }, 0);
    }
  }

  /* --- тост ----------------------------------------------------------- */

  var toastTimer = null;
  function showToast(text) {
    toastEl.textContent = text;
    toastEl.classList.remove("is-hidden");
    if (toastTimer) {
      clearTimeout(toastTimer);
    }
    toastTimer = setTimeout(function () {
      toastEl.classList.add("is-hidden");
    }, 4000);
  }

  /* --- новый диалог --------------------------------------------------- */

  function resetView(focusComposer) {
    clearSession();
    /* Новый диалог инвалидирует все летящие ответы /state. */
    stateSeq += 1;
    /* Если /api/chat ещё в полёте, его ответ прилетит в этот «новый» диалог:
     * не разблокируем composer и не сбрасываем флаги — иначе ошибка
     * незавершённого чата попадёт в чистую ленту. */
    if (!chatInFlight) {
      chatBusy = false;
      if (sendBtn) {
        sendBtn.disabled = false;
      }
    }
    state.transcript = [];
    state.notificationTexts = [];
    state.lastNotificationId = 0;
    state.notificationsSynced = false;
    state.unread = 0;
    state.cartSnapshot = null;
    state.cartJson = "";
    state.ordersJson = "";
    state.orders = [];
    state.changeRequests = [];
    state.confirmationUrls = [];
    state.paidConfirmationUrls = [];
    state.confirmationSignature = "";
    state.renderedConfirmationSignature = "";
    state.orderPaySignature = "";
    notifyUnread();

    messagesEl.textContent = "";
    var hint = el(
      "div",
      "empty-hint",
      "Здравствуйте! Опишите задачу — подберу материалы, посчитаю и оформлю оплату."
    );
    hint.id = "empty-hint";
    messagesEl.appendChild(hint);

    var starts = el("div", "quick-starts");
    starts.id = "quick-starts";
    quickStartChips(state.tenantId).forEach(function (text) {
      var chip = el("button", "chip", text);
      chip.type = "button";
      chip.addEventListener("click", function () {
        sendMessage(text);
      });
      starts.appendChild(chip);
    });
    messagesEl.appendChild(starts);

    orderCardEl.classList.add("is-hidden");
    orderCardEl.textContent = "";
    if (tabOrder) {
      tabOrder.classList.add("is-hidden");
    }
    state.clientName = "";
    state.clientContact = "";
    state.contactRequiredHandled = false;
    renderContactState();
    contactName.value = "";
    contactValue.value = "";
    updateContactSaveState();
    applyCart(null);
    switchTab("chat", focusComposer);
  }

  function startNewDialog() {
    var ok = window.confirm(
      "Начать новый диалог? Текущая переписка в этом окне будет очищена."
    );
    if (!ok) {
      return;
    }
    resetView();
  }

  /* --- обработка событий ---------------------------------------------- */

  composer.addEventListener("submit", function (event) {
    event.preventDefault();
    sendMessage(inputEl.value);
  });

  inputEl.addEventListener("input", autoGrow);
  inputEl.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      sendMessage(inputEl.value);
    }
  });

  messagesEl.addEventListener("click", function (event) {
    var chip = event.target.closest ? event.target.closest(".chip") : null;
    if (chip) {
      sendMessage(chip.textContent);
    }
  });

  tabChat.addEventListener("click", function () {
    switchTab("chat");
  });
  tabCart.addEventListener("click", function () {
    switchTab("cart");
  });
  if (tabOrder) {
    tabOrder.addEventListener("click", function () {
      switchTab("order");
    });
  }

  checkoutBtn.addEventListener("click", function () {
    if (activeOrder()) {
      switchTab("order");
      return;
    }
    switchTab("chat");
    sendMessage("Корзина верна, оформите оплату");
  });

  contactToggle.addEventListener("click", function () {
    contactForm.classList.toggle("is-hidden");
    if (!contactForm.classList.contains("is-hidden")) {
      contactName.focus();
    }
  });
  if (contactClose) {
    contactClose.addEventListener("click", function () {
      contactForm.classList.add("is-hidden");
      updateContactSaveState();
    });
  }
  contactName.addEventListener("input", updateContactSaveState);
  contactValue.addEventListener("input", updateContactSaveState);
  contactForm.addEventListener("submit", function (event) {
    event.preventDefault();
    saveContact();
  });

  document.getElementById("new-dialog").addEventListener("click", startNewDialog);
  if (escalateBtn) {
    escalateBtn.addEventListener("click", escalateToManager);
  }
  if (widgetCloseBtn) {
    /* Закрыть окно просит хост: сам iframe свернуть себя не может. */
    widgetCloseBtn.addEventListener("click", function () {
      postToHost("close");
    });
  }

  window.addEventListener("message", function (event) {
    if (!isTrustedHostOrigin(event.origin)) {
      return;
    }
    var data = event.data;
    if (!data || typeof data !== "object" || data.source !== HOST_SOURCE) {
      return;
    }
    if (data.type === "open") {
      resetUnread();
      if (typeof data.prefill === "string" && data.prefill.length) {
        inputEl.value = data.prefill;
        autoGrow();
      }
      setTimeout(function () {
        inputEl.focus();
      }, 30);
    } else if (data.type === "prefill") {
      if (typeof data.prefill === "string") {
        inputEl.value = data.prefill;
        autoGrow();
        inputEl.focus();
      }
    } else if (data.type === "tenant") {
      if (typeof data.tenant === "string" && data.tenant) {
        switchTenant(data.tenant, { notifyHost: false });
      }
    }
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") {
      resetUnread();
      loadState();
    }
  });

  /* --- старт ---------------------------------------------------------- */

  function startPolling() {
    setInterval(function () {
      if (document.visibilityState === "visible" && state.sessionId) {
        loadState();
      }
    }, POLL_MS);
  }

  function init() {
    applyCart(null);
    updateContactSaveState();
    renderContactState();
    loadTenants().then(function () {
      var stored = readStoredSession();
      if (stored) {
        state.sessionId = stored;
        loadState();
      } else {
        resetView(false);
      }
    });
    autoGrow();
    postToHost("ready");
    startPolling();
    /* Фокус не берём при загрузке: виджет живёт в скрытом iframe, и
     * автофокус увёл бы каретку на странице-хосте. Фокусируем только по
     * событию "open" от хоста. */
  }

  init();
})();