/**
 * Просьба поставить звезду на GitHub.
 *
 * Показывается один раз — при первом подключении (клик по тогглу/кубу).
 * Флаг «больше не показывать» хранит Python (config: star_prompt_dismissed).
 *
 * Обходик здесь упрощённый и следит за курсором только пока тот на кнопках:
 *   - «звезда»: зелёный + глаза-дуги; клик — золотой + глаза-звёздочки;
 *   - «не сейчас»: глаза-капсулы, наклонённые наружу (грустит);
 *   - закрытие: плавно гаснет, Обходик и глаза чуть опускаются.
 */
(function () {
  "use strict";

  var REPO_URL = "https://github.com/ADSFAL-US/Obxod-Box";

  var root = null;
  var cube = null;
  var eyes = [];
  var starBtn = null;
  var laterBtn = null;
  var visible = false;
  var closing = false;
  var starred = false;

  // ── взгляд ───────────────────────────────────────────────────────
  var target = { x: 0, y: 0 };
  var current = { x: 0, y: 0 };
  var rafId = null;
  var tracking = false;
  var settling = false;

  function clamp(v, min, max) {
    return v < min ? min : v > max ? max : v;
  }

  function tick() {
    if (!tracking || !cube) return;
    current.x += (target.x - current.x) * 0.18;
    current.y += (target.y - current.y) * 0.18;
    eyes.forEach(function (eye) {
      eye.style.setProperty("--sp-eye-x", (current.x * 4).toFixed(2) + "px");
      eye.style.setProperty("--sp-eye-y", (current.y * 4).toFixed(2) + "px");
    });
    // после нажатия кнопки взгляд плавно возвращается в центр
    if (settling && Math.abs(current.x) < 0.01 && Math.abs(current.y) < 0.01) {
      current.x = 0;
      current.y = 0;
      eyes.forEach(function (eye) {
        eye.style.setProperty("--sp-eye-x", "0px");
        eye.style.setProperty("--sp-eye-y", "0px");
      });
      settling = false;
      stopTracking();
      return;
    }
    rafId = window.requestAnimationFrame(tick);
  }

  function startTracking() {
    settling = false;
    if (tracking) return;
    tracking = true;
    rafId = window.requestAnimationFrame(tick);
  }

  function stopTracking() {
    tracking = false;
    settling = false;
    if (rafId !== null) {
      window.cancelAnimationFrame(rafId);
      rafId = null;
    }
    target.x = 0;
    target.y = 0;
  }

  /** Плавно возвращает взгляд в центр (после нажатия кнопки). */
  function settleGaze() {
    target.x = 0;
    target.y = 0;
    settling = true;
    if (!tracking) {
      tracking = true;
      rafId = window.requestAnimationFrame(tick);
    }
  }

  function onButtonMove(e) {
    if (!cube) return;
    var r = cube.getBoundingClientRect();
    var cx = r.left + r.width / 2;
    var cy = r.top + r.height / 2;
    target.x = clamp((e.clientX - cx) / 90, -1, 1);
    target.y = clamp((e.clientY - cy) / 90, -1, 1);
  }

  // ── разметка ─────────────────────────────────────────────────────
  function build() {
    root = document.createElement("div");
    root.className = "sp-root";
    root.setAttribute("role", "dialog");
    root.setAttribute("aria-live", "polite");
    root.innerHTML =
      '<div class="sp-card">' +
      '  <div class="sp-cube" id="spCube">' +
      '    <div class="sp-eye left">' +
      '      <span class="sp-shape sp-dot"></span>' +
      '      <span class="sp-shape sp-arc"></span>' +
      '      <span class="sp-shape sp-star"></span>' +
      "    </div>" +
      '    <div class="sp-eye right">' +
      '      <span class="sp-shape sp-dot"></span>' +
      '      <span class="sp-shape sp-arc"></span>' +
      '      <span class="sp-shape sp-star"></span>' +
      "    </div>" +
      "  </div>" +
      '  <div class="sp-copies">' +
      '    <div class="sp-copy sp-copy-main">' +
      '      <div class="sp-title">Обходик просит об услуге</div>' +
      '      <p class="sp-text">Если приложение выручает — поставь нам звёздочку на GitHub. ' +
      "Это бесплатно, но очень помогает проекту.</p>" +
      "    </div>" +
      '    <div class="sp-copy sp-copy-thanks">' +
      '      <div class="sp-title">Спасибо, что ты с нами!</div>' +
      '      <p class="sp-text">Звёздочка очень помогает проекту расти. ' +
      "Открываю GitHub — там можно поставить её в один клик.</p>" +
      "    </div>" +
      "  </div>" +
      '  <div class="sp-actions">' +
      '    <button type="button" class="sp-btn sp-btn-star" id="spStar">Поставить ★</button>' +
      '    <button type="button" class="sp-btn sp-btn-later" id="spLater">Не сейчас</button>' +
      "  </div>" +
      "</div>";

    document.body.appendChild(root);

    cube = root.querySelector("#spCube");
    eyes = Array.prototype.slice.call(root.querySelectorAll(".sp-eye"));
    starBtn = root.querySelector("#spStar");
    laterBtn = root.querySelector("#spLater");

    starBtn.addEventListener("mouseenter", function () {
      if (closing) return;
      root.classList.remove("hover-later");
      root.classList.add("hover-star");
      startTracking();
    });
    starBtn.addEventListener("mousemove", onButtonMove);
    starBtn.addEventListener("mouseleave", function () {
      root.classList.remove("hover-star");
      // плавно возвращаем взгляд в центр, а не замораживаем его
      settleGaze();
    });
    starBtn.addEventListener("click", onStar);

    laterBtn.addEventListener("mouseenter", function () {
      if (closing) return;
      root.classList.remove("hover-star");
      root.classList.add("hover-later");
      startTracking();
    });
    laterBtn.addEventListener("mousemove", onButtonMove);
    laterBtn.addEventListener("mouseleave", function () {
      root.classList.remove("hover-later");
      settleGaze();
    });
    laterBtn.addEventListener("click", onLater);
  }

  // ── действия ─────────────────────────────────────────────────────
  function onStar() {
    if (closing || starred) return;
    starred = true;
    root.classList.remove("hover-star", "hover-later");
    root.classList.add("starred", "picked", "picked-star");
    settleGaze();
    // Даём посмотреть анимацию, потом уводим на GitHub и закрываемся.
    setTimeout(function () {
      if (typeof window.sendToPython === "function") {
        window.sendToPython({ action: "open_url", url: REPO_URL });
      }
      close();
    }, 1600);
  }

  function close() {
    if (closing) return;
    closing = true;
    root.classList.remove("hover-star");
    root.classList.add("closing");
    settleGaze();
    setTimeout(function () {
      visible = false;
      closing = false;
      root.classList.remove(
        "visible", "closing", "starred", "picked", "picked-star", "picked-later"
      );
    }, 340);
  }

  function onLater() {
    if (closing) return;
    // расстроенный вид фиксируем до конца закрытия
    root.classList.remove("hover-star");
    root.classList.add("hover-later", "picked", "picked-later");
    settleGaze();
    if (typeof window.sendToPython === "function") {
      window.sendToPython({ action: "star_prompt_dismiss" });
    }
    close();
  }

  // ── публичный API ────────────────────────────────────────────────
  function show() {
    if (!root) build();
    if (visible || closing) return;
    visible = true;
    // сброс состояния прошлого показа (демо/повторный вызов)
    starred = false;
    root.classList.remove(
      "visible", "closing", "starred", "picked", "picked-star", "picked-later",
      "hover-star", "hover-later"
    );
    void root.offsetWidth;
    root.classList.add("visible");
  }

  function hide() {
    if (!root || !visible) return;
    visible = false;
    closing = false;
    stopTracking();
    root.classList.remove("visible", "closing", "starred", "hover-star", "hover-later");
  }

  window.obShowStarPrompt = show;
  window.obHideStarPrompt = hide;
})();
