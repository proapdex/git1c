// Поведение интерфейса git1c. Страницы работают и без скрипта: формы и ссылки — обычные,
// скрипт добавляет удобства (тема, меню, диалоги, местное время, защита форм).
(function () {
  "use strict";
  var root = document.documentElement;

  function store(key, value) {
    try {
      if (value === undefined) { return localStorage.getItem(key); }
      if (value === null) { localStorage.removeItem(key); } else { localStorage.setItem(key, value); }
    } catch (e) { /* хранилище недоступно */ }
    return null;
  }

  // --- тема: системная → светлая → тёмная ---
  var THEMES = ["system", "light", "dark"];
  var THEME_LABELS = { system: "Тема: системная", light: "Тема: светлая", dark: "Тема: тёмная" };

  function applyTheme(mode) {
    if (mode === "light" || mode === "dark") { root.setAttribute("data-theme", mode); } else { root.removeAttribute("data-theme"); }
    var label = document.querySelector("#theme-toggle .theme-label");
    var button = document.getElementById("theme-toggle");
    if (label) { label.textContent = THEME_LABELS[mode]; }
    if (button) { button.setAttribute("aria-label", THEME_LABELS[mode] + ". Сменить тему"); }
  }

  function initTheme() {
    var current = store("git1c-theme") || "system";
    applyTheme(current);
    var button = document.getElementById("theme-toggle");
    if (!button) { return; }
    button.addEventListener("click", function () {
      var mode = store("git1c-theme") || "system";
      var next = THEMES[(THEMES.indexOf(mode) + 1) % THEMES.length];
      store("git1c-theme", next === "system" ? null : next);
      applyTheme(next);
    });
  }

  // --- боковое меню: сворачивание до значков, на узких экранах — выезжающее ---
  function initSidebar() {
    var sidebar = document.getElementById("sidebar");
    if (!sidebar) { return; }
    var collapse = document.getElementById("sidebar-collapse");
    var toggle = document.getElementById("menu-toggle");
    var scrim = document.getElementById("scrim");

    function syncCollapse() {
      var collapsed = root.getAttribute("data-sidebar") === "collapsed";
      collapse.setAttribute("aria-expanded", String(!collapsed));
      collapse.querySelector(".label").textContent = collapsed ? "Развернуть меню" : "Свернуть меню";
      collapse.setAttribute("title", collapsed ? "Развернуть меню" : "Свернуть меню");
    }
    collapse.addEventListener("click", function () {
      if (root.getAttribute("data-sidebar") === "collapsed") {
        root.removeAttribute("data-sidebar"); store("git1c-sidebar", null);
      } else {
        root.setAttribute("data-sidebar", "collapsed"); store("git1c-sidebar", "collapsed");
      }
      syncCollapse();
    });
    syncCollapse();

    function setOpen(open) {
      sidebar.classList.toggle("open", open);
      toggle.setAttribute("aria-expanded", String(open));
      scrim.hidden = !open;
      if (open) { var first = sidebar.querySelector("a"); if (first) { first.focus(); } } else { toggle.focus(); }
    }
    toggle.addEventListener("click", function () { setOpen(!sidebar.classList.contains("open")); });
    scrim.addEventListener("click", function () { setOpen(false); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && sidebar.classList.contains("open")) { setOpen(false); }
    });
  }

  // --- местное время ---
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  // Часовой пояс интерфейса задаётся в «Настройки → Параметры» (атрибут data-tz у <html>).
  var TZ = document.documentElement.getAttribute("data-tz") || undefined;
  var dateParts = null;
  try {
    dateParts = new Intl.DateTimeFormat("ru-RU", {
      timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"
    });
  } catch (e) { dateParts = null; }
  function formatDate(d, seconds) {
    var p = {};
    if (dateParts) {
      dateParts.formatToParts(d).forEach(function (x) { p[x.type] = x.value; });
    } else {
      p = { day: pad(d.getDate()), month: pad(d.getMonth() + 1), year: d.getFullYear(),
            hour: pad(d.getHours()), minute: pad(d.getMinutes()), second: pad(d.getSeconds()) };
    }
    var s = p.day + "." + p.month + "." + p.year + " " + p.hour + ":" + p.minute;
    return seconds ? s + ":" + p.second : s;
  }
  function relative(d) {
    var diff = (Date.now() - d.getTime()) / 1000;
    var future = diff < 0; diff = Math.abs(diff);
    var text;
    if (diff < 45) { return future ? "через несколько секунд" : "только что"; }
    if (diff < 3600) { text = Math.round(diff / 60) + " мин"; }
    else if (diff < 86400) { text = Math.round(diff / 3600) + " ч"; }
    else if (diff < 86400 * 30) { text = Math.round(diff / 86400) + " дн"; }
    else { return formatDate(d); }
    return future ? "через " + text : text + " назад";
  }
  function localizeTimes(scope) {
    var nodes = (scope || document).querySelectorAll("time[data-local]");
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var d = new Date(el.getAttribute("datetime"));
      if (isNaN(d)) { continue; }
      var mode = el.getAttribute("data-local");
      var exact = formatDate(d, mode === "sec");
      el.textContent = mode === "rel" ? relative(d) : exact;
      el.setAttribute("title", formatDate(d, true) + (TZ ? " (" + TZ + ")" : ""));
    }
  }

  // --- копирование идентификаторов ---
  function initCopy() {
    document.addEventListener("click", function (e) {
      var el = e.target.closest("[data-copy]");
      if (!el || !navigator.clipboard) { return; }
      navigator.clipboard.writeText(el.getAttribute("data-copy")).then(function () {
        el.classList.add("copied");
        toast("Скопировано", "info");
        setTimeout(function () { el.classList.remove("copied"); }, 1500);
      });
    });
  }

  // --- сообщения ---
  function toast(text, kind) {
    var box = document.getElementById("toasts");
    if (!box) { return; }
    var t = document.createElement("div");
    t.className = "toast " + (kind || "success");
    t.setAttribute("data-autohide", "");
    t.textContent = text;
    box.appendChild(t);
    autohide(t);
  }
  function autohide(el) { setTimeout(function () { el.remove(); }, 5000); }

  // --- формы: зависимые поля, защита от потери изменений, повторной отправки ---
  function initShowIf(scope) {
    var fields = (scope || document).querySelectorAll("[data-show-if]");
    if (!fields.length) { return; }
    function update(form) {
      var deps = form.querySelectorAll("[data-show-if]");
      for (var i = 0; i < deps.length; i++) {
        var name = deps[i].getAttribute("data-show-if");
        var values = deps[i].getAttribute("data-show-values").split(" ");
        var ctl = form.querySelector("[name='" + name + "']:checked") || form.querySelector("select[name='" + name + "'], input[type=hidden][name='" + name + "']");
        var value = ctl ? ctl.value : "";
        deps[i].hidden = values.indexOf(value) < 0;
      }
    }
    var forms = [];
    for (var i = 0; i < fields.length; i++) {
      var f = fields[i].closest("form");
      if (f && forms.indexOf(f) < 0) { forms.push(f); }
    }
    forms.forEach(function (form) {
      form.addEventListener("change", function () { update(form); });
      update(form);
    });
  }

  function initForms() {
    var dirty = null;
    document.addEventListener("input", function (e) {
      var form = e.target.form;
      if (form && form.hasAttribute("data-guard")) { dirty = form; }
    });
    document.addEventListener("change", function (e) {
      var form = e.target.form;
      if (form && form.hasAttribute("data-guard")) { dirty = form; }
      if (e.target.hasAttribute("data-autosubmit") && form) { form.requestSubmit ? form.requestSubmit() : form.submit(); }
    });
    // Окно браузера — только при закрытии вкладки или переходе по адресу; «Отмена» в форме
    // спрашивает сама и понятным текстом, и только если в форме что-то изменили.
    window.addEventListener("beforeunload", function (e) {
      if (dirty) { e.preventDefault(); e.returnValue = ""; }
    });
    document.addEventListener("click", function (e) {
      var link = e.target.closest("a[data-cancel]");
      if (!link) { return; }
      var form = link.closest("form");
      if (!dirty || dirty !== form) { return; }
      e.preventDefault();
      confirmDiscard(link.getAttribute("href"), function () { dirty = null; });
    });
    document.addEventListener("submit", function (e) {
      var form = e.target;
      if (form.getAttribute("data-submitting")) { e.preventDefault(); return; }
      if (form.method && form.method.toLowerCase() === "post") {
        form.setAttribute("data-submitting", "1");
        var btn = e.submitter || form.querySelector("button[type=submit], button:not([type])");
        if (btn) { btn.setAttribute("aria-busy", "true"); btn.setAttribute("aria-disabled", "true"); }
      }
      if (form === dirty) { dirty = null; }
    });
    // Вернувшись по «Назад», форма снова доступна.
    window.addEventListener("pageshow", function () {
      var busy = document.querySelectorAll("form[data-submitting]");
      for (var i = 0; i < busy.length; i++) {
        busy[i].removeAttribute("data-submitting");
        var b = busy[i].querySelectorAll("[aria-busy]");
        for (var j = 0; j < b.length; j++) { b[j].removeAttribute("aria-busy"); b[j].removeAttribute("aria-disabled"); }
      }
    });
    var summary = document.getElementById("error-summary");
    var firstInvalid = document.querySelector("[aria-invalid=true]");
    if (firstInvalid) { firstInvalid.focus(); } else if (summary) { summary.focus(); }
  }

  // --- диалоги подтверждения (содержимое загружает htmx) ---
  function initDialog() {
    var dialog = document.getElementById("dialog");
    if (!dialog) { return; }
    document.body.addEventListener("htmx:afterSwap", function (e) {
      if (e.detail.target.id === "dialog-body") {
        if (!dialog.open) { dialog.showModal(); }
        initShowIf(dialog);
        lockConfirm(dialog);
        // Фокус — на поле имени или на «Отмена», не на опасной кнопке.
        var focus = dialog.querySelector("[autofocus], input:not([type=hidden]), [data-close]");
        if (focus) { focus.focus(); }
      }
    });
    dialog.addEventListener("click", function (e) {
      if (e.target === dialog || e.target.closest("[data-close]")) { e.preventDefault(); dialog.close(); }
    });
    dialog.addEventListener("close", function () { document.getElementById("dialog-body").innerHTML = ""; });
    // Без htmx ссылка открывает страницу подтверждения.
  }

  // --- полный текст ошибки: окно с текстом и копированием (без скрипта — раскрытие в ячейке) ---
  function initErrorText() {
    document.addEventListener("click", function (e) {
      var summary = e.target.closest("details.error-text > summary");
      var dialog = document.getElementById("dialog");
      var body = document.getElementById("dialog-body");
      if (!summary || !dialog || !body || !dialog.showModal) { return; }
      e.preventDefault();
      var text = summary.parentElement.querySelector("pre").textContent;
      body.innerHTML =
        '<div class="confirm">' +
        '<h1 class="h3" id="dialog-title"></h1>' +
        '<pre class="error-full"></pre>' +
        '<div class="form-actions">' +
        '<button type="button" class="btn" data-copy>Скопировать</button>' +
        '<button type="button" class="btn secondary" data-close autofocus>Закрыть</button>' +
        "</div></div>";
      body.querySelector("#dialog-title").textContent = summary.textContent.trim();
      body.querySelector("pre").textContent = text;
      body.querySelector("[data-copy]").setAttribute("data-copy", text);
      dialog.classList.add("wide");
      dialog.showModal();
      body.querySelector("[autofocus]").focus();
    });
    var dialog = document.getElementById("dialog");
    if (dialog) { dialog.addEventListener("close", function () { dialog.classList.remove("wide"); }); }
  }

  // --- отмена изменений в форме ---
  function confirmDiscard(href, discard) {
    var dialog = document.getElementById("dialog");
    var body = document.getElementById("dialog-body");
    if (!dialog || !body || !dialog.showModal) {
      if (window.confirm("Отменить изменения? Введённые данные не сохранятся.")) { discard(); location.href = href; }
      return;
    }
    body.innerHTML =
      '<div class="confirm">' +
      '<h1 class="h3" id="dialog-title">Отменить изменения?</h1>' +
      "<p>Введённые в форму данные не сохранятся.</p>" +
      '<div class="form-actions">' +
      '<a class="btn danger" data-discard>Не сохранять</a>' +
      '<button type="button" class="btn secondary" data-close autofocus>Продолжить редактирование</button>' +
      "</div></div>";
    var leave = body.querySelector("[data-discard]");
    leave.setAttribute("href", href);
    leave.addEventListener("click", function () { discard(); });
    dialog.showModal();
    body.querySelector("[autofocus]").focus();
  }

  // --- имя объекта для подтверждения удаления ---
  function lockConfirm(scope) {
    var inputs = (scope || document).querySelectorAll("[data-confirm-name]");
    for (var i = 0; i < inputs.length; i++) {
      var btn = inputs[i].form.querySelector("button[type=submit]");
      btn.disabled = inputs[i].value.trim() !== inputs[i].getAttribute("data-confirm-name");
    }
  }
  function initTypeToConfirm() {
    lockConfirm();
    document.addEventListener("input", function (e) {
      var input = e.target;
      if (!input.hasAttribute("data-confirm-name")) { return; }
      var btn = input.form.querySelector("button[type=submit]");
      var ok = input.value.trim() === input.getAttribute("data-confirm-name");
      btn.disabled = !ok;
    });
  }

  // Обновление блоков (htmx) только на видимой странице и без сброса ввода.
  function initLive() {
    document.body.addEventListener("htmx:beforeRequest", function (e) {
      var elt = e.detail.elt;
      if (elt.hasAttribute && elt.hasAttribute("data-live")) {
        // Открытый текст ошибки не закрывается автообновлением: его читают и копируют.
        if (document.visibilityState !== "visible" || elt.querySelector("details.error-text[open]") || (document.activeElement && elt.contains(document.activeElement) && document.activeElement.matches("input, select, textarea"))) {
          e.preventDefault();
        }
      }
    });
  }

  // Маска версии платформы: только цифры и точки, не больше четырёх чисел (8.3.27.1936).
  // Запятая (цифровой блок в русской раскладке), пробел и «/» — тоже разделители.
  function maskVersion(value) {
    var parts = value.replace(/[,\s/]/g, ".").replace(/[^\d.]/g, "").replace(/^\.+/, "").replace(/\.{2,}/g, ".").split(".");
    return parts.slice(0, 4).join(".");
  }

  document.addEventListener("input", function (e) {
    var el = e.target;
    if (!el.matches || !el.matches("input[data-mask='version']")) return;
    var masked = maskVersion(el.value);
    if (masked !== el.value) el.value = masked;
  });

  document.addEventListener("DOMContentLoaded", function () {
    initTheme();
    initSidebar();
    initErrorText();
    localizeTimes();
    // Автообновление части страницы (hx-swap="outerHTML") заменяет цель новым элементом:
    // время пересчитывается по всей странице после вставки, а не в прежнем элементе;
    // «5 мин назад» обновляется и без перезагрузки.
    document.body.addEventListener("htmx:afterSettle", function () { localizeTimes(); });
    setInterval(function () { localizeTimes(); }, 30000);
    initCopy();
    initShowIf();
    initForms();
    initDialog();
    initTypeToConfirm();
    initLive();
    var toasts = document.querySelectorAll(".toast[data-autohide]");
    for (var i = 0; i < toasts.length; i++) { autohide(toasts[i]); }
  });
})();
