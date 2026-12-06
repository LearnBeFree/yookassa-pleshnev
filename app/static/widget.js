/* Встраиваемый чат-виджет «ИИ-консультант по пиломатериалам».
 *
 * Подключение на стороне клиента:
 *   <script src="{api}/widget.js" data-api-base="{api}"></script>
 * Создаёт круглую кнопку и iframe с интерфейсом чата на том же origin, что
 * и API. Публичный API на хосте — window.LumberWidget.
 *
 * Обмен с iframe — postMessage с проверкой origin: host принимает сообщения
 * только с origin API (iframe живёт на нём). iframe принимает сообщения как
 * со своего origin, так и с origin страницы-встраивателя (document.referrer).
 * Если хост отдаёт Referrer-Policy: no-referrer, referrer пуст и prefill от
 * хоста не дойдёт — нужен запрет этой политики или тот же origin.
 */
(function () {
  "use strict";

  if (window.LumberWidget) {
    return;
  }

  var script = document.currentScript;
  while (script && script.tagName !== "SCRIPT") {
    script = script.previousElementSibling;
  }

  function normalizeBase(raw) {
    if (!raw) {
      return null;
    }
    return String(raw).replace(/\/+$/, "");
  }

  var apiBase = normalizeBase(script && script.dataset ? script.dataset.apiBase : null);
  if (!apiBase) {
    var src = script && script.src ? script.src : location.href;
    try {
      apiBase = new URL(src, location.href).origin;
    } catch (err) {
      apiBase = location.origin;
    }
  }

  var apiBaseOrigin;
  try {
    apiBaseOrigin = new URL(apiBase, location.href).origin;
  } catch (err2) {
    apiBaseOrigin = location.origin;
  }

  var HOST_SOURCE = "lumber-host";
  var WIDGET_SOURCE = "lumber-widget";
  var Z = 2147483000;

  var isOpen = false;
  var ready = false;
  var pendingPrefill = null;
  var pendingTenant = null;
  var iframe = null;
  var button = null;
  var badge = null;
  var unread = 0;

  var ICON =
    '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" ' +
    'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
    '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3h11A2.5 2.5 0 0 1 20 5.5v7A2.5 ' +
    "2.5 0 0 1 17.5 15H10l-4.2 3.4A1 1 0 0 1 4 17.6V5.5Z\" fill=\"#fff\"/>" +
    '<circle cx="9" cy="9" r="1.15" fill="#1d2531"/>' +
    '<circle cx="12.5" cy="9" r="1.15" fill="#1d2531"/>' +
    '<circle cx="16" cy="9" r="1.15" fill="#1d2531"/></svg>';

  /* Нижний лаунчер прячется, пока окно открыто: закрыть чат можно крестиком
   * в шапке. Иконка «крестик» остаётся на случай, если кнопку всё же
   * покажут в открытом состоянии. */
  var CLOSE_ICON =
    '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" ' +
    'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
    '<path d="M6 6l12 12M18 6L6 18" stroke="#fff" stroke-width="2.2" ' +
    'stroke-linecap="round"/></svg>';

  function injectStyles() {
    if (document.getElementById("lumber-widget-styles")) {
      return;
    }
    var style = document.createElement("style");
    style.id = "lumber-widget-styles";
    style.textContent =
      "#lumber-widget-btn{position:fixed;right:24px;bottom:24px;width:56px;" +
      "height:56px;border-radius:50%;border:none;padding:0;cursor:pointer;" +
      "background:#1d2531;color:#fff;display:flex;align-items:center;" +
      "justify-content:center;box-shadow:0 8px 24px rgba(15,25,40,.28);" +
      "z-index:" +
      Z +
      ";transition:transform .18s ease,box-shadow .18s ease,background .18s ease}" +
      "#lumber-widget-btn:hover{transform:translateY(-2px);" +
      "box-shadow:0 12px 30px rgba(15,25,40,.34);background:#2a3444}" +
      "#lumber-widget-btn:focus-visible{outline:3px solid #9aa7ba;" +
      "outline-offset:3px}" +
      "#lumber-widget-badge{position:absolute;top:-4px;right:-4px;min-width:20px;" +
      "height:20px;border-radius:10px;background:#e5484d;color:#fff;" +
      "font:600 12px/20px -apple-system,'Segoe UI',Roboto,'Helvetica Neue'," +
      "Arial,sans-serif;text-align:center;padding:0 5px;box-sizing:border-box;" +
      "display:none}" +
      "#lumber-widget-frame{position:fixed;right:24px;bottom:96px;width:430px;" +
      "height:680px;max-height:calc(100vh - 116px);border:none;border-radius:16px;" +
      "background:#fff;box-shadow:0 18px 50px rgba(15,35,70,.26);" +
      "z-index:" +
      Z +
      ";opacity:0;visibility:hidden;pointer-events:none;" +
      "transform:translateY(12px) scale(.98);transform-origin:bottom right;" +
      "transition:opacity .2s ease,transform .2s ease,visibility .2s ease}" +
      "#lumber-widget-frame.lw-open{opacity:1;visibility:visible;" +
      "pointer-events:auto;transform:translateY(0) scale(1)}" +
      "@media (max-width:480px){" +
      "#lumber-widget-frame{right:0;bottom:0;left:0;top:0;width:100%;" +
      "height:100%;max-height:100%;border-radius:0;transform:translateY(0) " +
      "scale(.98);transform-origin:center}" +
      "#lumber-widget-frame.lw-open{transform:translateY(0) scale(1)}" +
      /* Кнопку-лаунчер на мобиле прячем, пока окно открыто: закрыть
       * полноэкранный виджет можно крестиком в шапке. */
      "#lumber-widget-btn{right:16px;bottom:16px}" +
      "}}";
    (document.head || document.documentElement).appendChild(style);
  }

  function postHost(type, extra) {
    if (!iframe || !iframe.contentWindow) {
      return;
    }
    var payload = { source: HOST_SOURCE, type: type };
    if (extra) {
      for (var key in extra) {
        if (Object.prototype.hasOwnProperty.call(extra, key)) {
          payload[key] = extra[key];
        }
      }
    }
    try {
      iframe.contentWindow.postMessage(payload, apiBaseOrigin);
    } catch (err) {
      /* iframe ещё не загружен — повторим после ready */
    }
  }

  function applyOpenUI() {
    if (iframe) {
      iframe.classList.toggle("lw-open", isOpen);
      iframe.setAttribute("aria-hidden", isOpen ? "false" : "true");
      iframe.setAttribute("tabindex", isOpen ? "0" : "-1");
    }
    if (button) {
      button.setAttribute("aria-expanded", isOpen ? "true" : "false");
      button.setAttribute("aria-label", isOpen ? "Закрыть чат" : "Открыть чат");
      /* Лаунчер виден только при закрытом окне; вернуть его при закрытии. */
      button.style.display = isOpen ? "none" : "";
      button.innerHTML = isOpen ? CLOSE_ICON : ICON;
      if (badge) {
        button.appendChild(badge);
      }
    }
  }

  function sendOpen() {
    var extra = {};
    if (pendingPrefill) {
      extra.prefill = pendingPrefill;
      pendingPrefill = null;
    }
    postHost("open", extra);
  }

  /* Переключить магазин внутри iframe: новый чат-сеанс с этим тенантом.
   * Если iframe ещё грузится, запомним выбор и дошлём на "ready". */
  function setTenant(tenantId) {
    if (typeof tenantId !== "string" || !tenantId) {
      return;
    }
    pendingTenant = tenantId;
    if (ready) {
      postHost("tenant", { tenant: pendingTenant });
      pendingTenant = null;
    }
  }

  function setUnread(count) {
    unread = Math.max(0, count | 0);
    if (!badge) {
      return;
    }
    badge.textContent = unread > 99 ? "99+" : String(unread);
    badge.style.display = unread > 0 ? "block" : "none";
  }

  function openChat(prefill) {
    if (typeof prefill === "string" && prefill.length) {
      pendingPrefill = prefill;
    }
    isOpen = true;
    setUnread(0);
    applyOpenUI();
    if (ready) {
      sendOpen();
    }
  }

  function closeChat() {
    isOpen = false;
    applyOpenUI();
  }

  function toggleChat() {
    if (isOpen) {
      closeChat();
    } else {
      openChat();
    }
  }

  window.LumberWidget = {
    open: function (prefillText) {
      openChat(prefillText);
    },
    close: function () {
      closeChat();
    },
    toggle: function () {
      toggleChat();
    },
    isOpen: function () {
      return isOpen;
    },
    setTenant: function (tenantId) {
      setTenant(tenantId);
    },
  };

  function onMessage(event) {
    if (event.origin !== apiBaseOrigin) {
      return;
    }
    /* Принимаем сообщения только от собственного iframe, а не от любого
     * окна того же origin (например, другой копии виджета). */
    if (iframe && event.source !== iframe.contentWindow) {
      return;
    }
    var data = event.data;
    if (!data || typeof data !== "object" || data.source !== WIDGET_SOURCE) {
      return;
    }
    switch (data.type) {
      case "ready":
        ready = true;
        if (pendingTenant) {
          postHost("tenant", { tenant: pendingTenant });
          pendingTenant = null;
        }
        if (isOpen) {
          sendOpen();
        }
        break;
      case "unread":
        if (!isOpen) {
          setUnread(data.count);
        }
        break;
      case "tenant":
        /* Виджет сам сменил магазин — сообщаем странице, чтобы она
         * обновила брендинг и каталог. */
        try {
          window.dispatchEvent(
            new CustomEvent("lumber-tenant-change", {
              detail: { tenant: String(data.tenant || "") },
            })
          );
        } catch (err) {
          /* старые браузеры без CustomEvent — молча пропускаем */
        }
        break;
      case "close":
        closeChat();
        break;
      default:
        break;
    }
  }

  function build() {
    injectStyles();

    iframe = document.createElement("iframe");
    iframe.id = "lumber-widget-frame";
    iframe.title = "ИИ-консультант по пиломатериалам";
    iframe.src = apiBase + "/widget";
    iframe.setAttribute("allow", "clipboard-write");
    iframe.setAttribute("aria-hidden", "true");
    iframe.setAttribute("tabindex", "-1");

    button = document.createElement("button");
    button.id = "lumber-widget-btn";
    button.type = "button";
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-label", "Открыть чат");
    button.innerHTML = ICON;

    badge = document.createElement("span");
    badge.id = "lumber-widget-badge";
    badge.style.display = "none";
    button.appendChild(badge);

    button.addEventListener("click", toggleChat);

    document.body.appendChild(iframe);
    document.body.appendChild(button);
  }

  window.addEventListener("message", onMessage);

  function start() {
    if (document.body) {
      build();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();