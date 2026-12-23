/**
 * Запрос доступа MCP-агента.
 *
 * Python вызывает window.obShowAccessPrompt({id, name, ttl_minutes}).
 * Пользователь видит, кто просит доступ и на какой срок, и подтверждает
 * или отклоняет. Решение уходит в Python (debug_access_decision).
 */
(function () {
  "use strict";

  var root = null;
  var visible = false;
  var closing = false;
  var current = null;

  function formatTtl(minutes) {
    var m = Math.max(1, parseInt(minutes, 10) || 30);
    if (m < 60) return m + " мин";
    var h = Math.floor(m / 60);
    var rest = m % 60;
    return rest ? h + " ч " + rest + " мин" : h + " ч";
  }

  function build() {
    root = document.createElement("div");
    root.className = "ap-root";
    root.setAttribute("role", "dialog");
    root.setAttribute("aria-live", "polite");
    root.innerHTML =
      '<div class="ap-card">' +
      '  <div class="ap-badge">' +
      '<svg viewBox="0 0 24 24" width="28" height="28" fill="none" ' +
      'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" ' +
      'stroke-linejoin="round" aria-hidden="true">' +
      '<circle cx="12" cy="12" r="3.2"/>' +
      '<path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06' +
      'a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1.03 1.56V21a2 2 0 1 1-4 0v-.09' +
      'A1.7 1.7 0 0 0 8.9 19.3a1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83' +
      'l.06-.06A1.7 1.7 0 0 0 4.7 15a1.7 1.7 0 0 0-1.56-1.03H3a2 2 0 1 1 0-4h.09' +
      'A1.7 1.7 0 0 0 4.7 8.9a1.7 1.7 0 0 0-.34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83' +
      'l.06.06A1.7 1.7 0 0 0 9 4.7a1.7 1.7 0 0 0 1.03-1.56V3a2 2 0 1 1 4 0v.09' +
      'A1.7 1.7 0 0 0 15 4.7a1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83' +
      'l-.06.06A1.7 1.7 0 0 0 19.3 9v.09A1.7 1.7 0 0 0 20.86 10H21a2 2 0 1 1 0 4' +
      'h-.09A1.7 1.7 0 0 0 19.4 15z"/></svg></div>' +
      '  <div class="ap-title">Запрос доступа</div>' +
      '  <p class="ap-text">Агент хочет подключиться к отладочному интерфейсу приложения. ' +
      "Пока доступ активен, он может читать состояние, логи и управлять интерфейсом.</p>" +
      '  <div class="ap-facts">' +
      '    <div class="ap-fact"><span class="ap-fact-label">Кто просит</span>' +
      '      <span class="ap-fact-value" id="apName">—</span></div>' +
      '    <div class="ap-fact"><span class="ap-fact-label">Срок доступа</span>' +
      '      <span class="ap-fact-value" id="apTtl">—</span></div>' +
      "  </div>" +
      '  <div class="ap-actions">' +
      '    <button type="button" class="ap-btn ap-btn-deny" id="apDeny">Отклонить</button>' +
      '    <button type="button" class="ap-btn ap-btn-allow" id="apAllow">Разрешить</button>' +
      "  </div>" +
      "</div>";
    document.body.appendChild(root);
    root.querySelector("#apAllow").addEventListener("click", function (e) {
      if (!e.isTrusted) return;
      decide(true);
    });
    root.querySelector("#apDeny").addEventListener("click", function (e) {
      if (!e.isTrusted) return;
      decide(false);
    });
  }

  function decide(allow) {
    if (!current || closing) return;
    var id = current.id;
    var nonce = current.nonce || "";
    current = null;
    if (typeof window.sendToPython === "function") {
      window.sendToPython({
        action: "debug_access_decision",
        id: id,
        nonce: nonce,
        allow: !!allow,
      });
    }
    close();
  }

  function close() {
    if (closing) return;
    closing = true;
    root.classList.add("closing");
    setTimeout(function () {
      visible = false;
      closing = false;
      root.classList.remove("visible", "closing");
    }, 300);
  }

  function show(payload) {
    if (!root) build();
    if (!payload || !payload.id) return;
    current = payload;
    root.querySelector("#apName").textContent = payload.name || "—";
    root.querySelector("#apTtl").textContent = formatTtl(payload.ttl_minutes);
    if (visible || closing) return;
    visible = true;
    root.classList.remove("visible", "closing");
    void root.offsetWidth;
    root.classList.add("visible");
  }

  window.obShowAccessPrompt = show;

  // ── Долговременная сессия MCP ──────────────────────────────────────
  // Фаза 1: подтверждение с явным предупреждением.
  // Фаза 2: ввод 6-значного кода, который агент покажет пользователю.
  var sRoot = null;
  var sVisible = false;
  var sClosing = false;
  var sCurrent = null;

  function sBuild() {
    sRoot = document.createElement("div");
    sRoot.className = "ap-root";
    sRoot.setAttribute("role", "dialog");
    sRoot.setAttribute("aria-live", "polite");
    sRoot.innerHTML =
      '<div class="ap-card">' +
      '  <div class="ap-badge">' +
      '<svg viewBox="0 0 24 24" width="30" height="30" fill="currentColor" ' +
      'aria-hidden="true">' +
      '<path d="M12.65 10A5.99 5.99 0 0 0 7 6c-3.31 0-6 2.69-6 6s2.69 6 6 6' +
      'a5.99 5.99 0 0 0 5.65-4H17v4h4v-4h2v-4H12.65zM7 14c-1.1 0-2-.9-2-2' +
      's.9-2 2-2 2 .9 2 2-.9 2-2 2z"/></svg></div>' +
      '  <div class="ap-title">Долговременная сессия</div>' +
      '  <p class="ap-text">Агент просит постоянный доступ к отладочному интерфейсу. ' +
      "Это <b>не очень безопасно</b>: пока сессия активна, агент может читать состояние, " +
      "логи и управлять приложением без повторных подтверждений. Отозвать сессию можно " +
      "в настройках на вкладке MCP.</p>" +
      '  <div class="ap-facts">' +
      '    <div class="ap-fact"><span class="ap-fact-label">Кто просит</span>' +
      '      <span class="ap-fact-value" id="spName">—</span></div>' +
      "  </div>" +
      '  <div class="ap-actions" id="spConfirm">' +
      '    <button type="button" class="ap-btn ap-btn-deny" id="spDeny">Отклонить</button>' +
      '    <button type="button" class="ap-btn ap-btn-allow" id="spAllow">Разрешить</button>' +
      "  </div>" +
      '  <div id="spCodeBlock" style="display:none">' +
      '    <p class="ap-text">Агент покажет 6-значный код. Введите его здесь, ' +
      "чтобы завершить подключение.</p>" +
      '    <input type="text" id="spCode" inputmode="numeric" maxlength="6" ' +
      '      autocomplete="one-time-code" placeholder="000000" ' +
      '      style="width:100%;box-sizing:border-box;text-align:center;font-size:22px;' +
      'letter-spacing:8px;padding:12px;border-radius:12px;border:1px solid #4a4a4a;' +
      'background:#2f2f2f;color:#fff;margin-bottom:16px">' +
      '    <div class="ap-actions">' +
      '      <button type="button" class="ap-btn ap-btn-deny" id="spCancel">Отмена</button>' +
      '      <button type="button" class="ap-btn ap-btn-allow" id="spSubmit">Подтвердить</button>' +
      "    </div>" +
      "  </div>" +
      "</div>";
    document.body.appendChild(sRoot);
    sRoot.querySelector("#spAllow").addEventListener("click", function (e) {
      if (!e.isTrusted) return;
      sDecide(true);
    });
    sRoot.querySelector("#spDeny").addEventListener("click", function (e) {
      if (!e.isTrusted) return;
      sDecide(false);
    });
    sRoot.querySelector("#spCancel").addEventListener("click", function (e) {
      if (!e.isTrusted) return;
      sClose();
    });
    sRoot.querySelector("#spSubmit").addEventListener("click", function (e) {
      if (!e.isTrusted) return;
      sSubmitCode();
    });
    sRoot.querySelector("#spCode").addEventListener("keydown", function (e) {
      if (!e.isTrusted) return;
      if (e.key === "Enter") sSubmitCode();
    });
  }

  function sDecide(allow) {
    if (!sCurrent) return;
    var id = sCurrent.id;
    var nonce = sCurrent.nonce || "";
    if (typeof window.sendToPython === "function") {
      window.sendToPython({
        action: "debug_session_decision",
        id: id,
        nonce: nonce,
        allow: !!allow,
      });
    }
    if (!allow) {
      sCurrent = null;
      sClose();
      return;
    }
    sRoot.querySelector("#spConfirm").style.display = "none";
    sRoot.querySelector("#spCodeBlock").style.display = "";
    var input = sRoot.querySelector("#spCode");
    input.value = "";
    setTimeout(function () { input.focus(); }, 50);
  }

  function sSubmitCode() {
    if (!sCurrent) return;
    var input = sRoot.querySelector("#spCode");
    var code = (input.value || "").replace(/\D/g, "");
    if (code.length !== 6) {
      input.focus();
      return;
    }
    if (typeof window.sendToPython === "function") {
      window.sendToPython({
        action: "debug_session_code",
        code: code,
        nonce: sCurrent.nonce || "",
      });
    }
    sCurrent = null;
    sClose();
  }

  function sClose() {
    if (sClosing || !sRoot) return;
    sClosing = true;
    sRoot.classList.add("closing");
    setTimeout(function () {
      sVisible = false;
      sClosing = false;
      sRoot.classList.remove("visible", "closing");
      sRoot.querySelector("#spConfirm").style.display = "";
      sRoot.querySelector("#spCodeBlock").style.display = "none";
    }, 300);
  }

  function sShow(payload) {
    if (!sRoot) sBuild();
    if (!payload || !payload.id) return;
    sCurrent = payload;
    sRoot.querySelector("#spName").textContent = payload.name || "—";
    sRoot.querySelector("#spConfirm").style.display = "";
    sRoot.querySelector("#spCodeBlock").style.display = "none";
    if (sVisible || sClosing) return;
    sVisible = true;
    sRoot.classList.remove("visible", "closing");
    void sRoot.offsetWidth;
    sRoot.classList.add("visible");
  }

  window.obShowSessionPrompt = sShow;
})();
