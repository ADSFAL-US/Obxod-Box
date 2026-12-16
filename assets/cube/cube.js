/**
 * ObxodCube — ядро «лица» / куба.
 *
 * Отвечает за:
 *  - разметку и idle-слежение за курсором
 *  - статус (цвет рамки / глаз / подпись)
 *  - реестр акцентных анимаций и их запуск
 *
 * Анимации подключаются отдельно через ObxodCube.registerAnimation(...)
 * или файлы в assets/cube/animations/ (см. registry.js).
 *
 * Публичный API (window.ObxodCube):
 *   mount(options?)
 *   setStatus(status, message?)
 *   getStatus()
 *   play(name, opts?)
 *   stopAccent()
 *   registerAnimation(name, definition)
 *   setBusy(on)
 *   requestToggle()
 *   setWindowVisible(visible)
 *   onToggle(callback)
 */
(function (global) {
  "use strict";

  const STATUS_LABELS = {
    stopped: "Нажмите на куб для подключения",
    starting: "Подключение...",
    stopping: "Отключение...",
    running: "Подключено",
    error: "Ошибка",
    paused: "Пауза — нажмите, чтобы продолжить",
    network_down: "Нет сети — ждём подключения...",
  };

  /** @type {Record<string, AnimationDef>} */
  const registry = Object.create(null);

  /**
   * @typedef {object} AnimationDef
   * @property {'loop'|'oneshot'} [type]
   * @property {string} [containerClass]  CSS-класс на .face-container
   * @property {string} [faceClass]       доп. класс на .face-square
   * @property {(ctx: CubeContext, opts?: object) => void|Promise<void>} [enter]
   * @property {(ctx: CubeContext) => void} [exit]
   */

  /** @type {CubeContext|null} */
  let ctx = null;
  let currentStatus = "stopped";
  let activeAccentName = null;
  /** @type {null|((e: Event) => void)} */
  let toggleHandler = null;

  // Оптимистичный отклик: блокируем куб/тоггл до ответа ядра.
  const BUSY_TIMEOUT_MS = 30000;
  let busy = false;
  /** @type {'running'|'stopped'|'external'|null} */
  let pendingTarget = null;
  /** @type {ReturnType<typeof setTimeout>|null} */
  let busyTimer = null;

  // idle look-at
  const target = { x: 0, y: 0 };
  const current = { x: 0, y: 0 };
  let rafId = null;
  // Взгляд в нейтрали — rAF-цикл спит, чтобы не крутить 120 Гц впустую.
  let idleSleeping = false;
  // Настройки открыты — кадр статичный, цикл тоже спит.
  let staticMode = false;
  const IDLE_EPS = 0.002;

  // На тач-устройствах «курсора» нет: WebView присылает синтетические
  // mousemove с последней точки касания, и взгляд живёт своей жизнью.
  // Вместо этого ищем ближайший палец в квадрате вокруг куба.
  const TOUCH_MODE = (function () {
    try {
      return !!(global.matchMedia && global.matchMedia("(pointer: coarse)").matches);
    } catch (e) {
      return false;
    }
  })();
  let idleRunning = false;

  function $(sel, root) {
    return (root || document).querySelector(sel);
  }

  function buildMarkup() {
    return (
      '<div class="face-container" id="faceContainer" title="Подключиться / Отключиться">' +
      '  <div class="face-square" id="faceSquare">' +
      '    <div class="eye left"></div>' +
      '    <div class="eye right"></div>' +
      "  </div>" +
      "</div>"
    );
  }

  function ensureMounted(options) {
    if (ctx) return ctx;

    const opts = options || {};
    let area = opts.root
      ? typeof opts.root === "string"
        ? $(opts.root)
        : opts.root
      : $("#cube-root") || $(".face-area");

    if (!area) {
      area = document.createElement("div");
      area.className = "face-area";
      area.id = "cube-root";
      document.body.appendChild(area);
    }

    if (!area.querySelector(".face-container")) {
      area.innerHTML = buildMarkup();
    }

    const container = area.querySelector(".face-container");
    const face = area.querySelector(".face-square");
    const eyes = area.querySelectorAll(".eye");

    ctx = {
      root: area,
      container: container,
      face: face,
      eyes: eyes,
      statusDot: opts.statusDot
        ? typeof opts.statusDot === "string"
          ? $(opts.statusDot)
          : opts.statusDot
        : $("#xrayDot"),
      statusText: opts.statusText
        ? typeof opts.statusText === "string"
          ? $(opts.statusText)
          : opts.statusText
        : $("#xrayText"),
    };

    container.addEventListener("click", function (e) {
      if (typeof toggleHandler === "function") {
        toggleHandler(e);
        return;
      }
      toggleConnection();
    });

    // idle tracking
    document.body.addEventListener("mousemove", onPointerMove);
    if (TOUCH_MODE) {
      document.addEventListener("touchstart", onTouchLook, { passive: true });
      document.addEventListener("touchmove", onTouchLook, { passive: true });
      document.addEventListener("touchend", onTouchLook, { passive: true });
      document.addEventListener("touchcancel", onTouchLook, { passive: true });
    }
    document.body.addEventListener("mouseleave", resetPointer);
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) stopIdle();
      else startIdle();
    });
    global.addEventListener("blur", stopIdle);
    global.addEventListener("focus", startIdle);
    startIdle();

    return ctx;
  }

  function onPointerMove(event) {
    // На тач-устройствах mousemove — синтетика от последнего касания.
    // Взглядом управляет onTouchLook. Исключение — сценарный взгляд
    // онбординга: он помечает свои события флагом __obxodSynthetic.
    if (TOUCH_MODE && !event.__obxodSynthetic) return;
    if (!ctx) return;
    // Точка привязки взгляда — центр куба, а не окна:
    // куб может быть смещён (например, при открытых настройках).
    // Берём .face-area (без idle-смещения), чтобы не было обратной связи.
    const rect = (ctx.root || ctx.container).getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const halfW = Math.max(1, (document.documentElement.clientWidth || global.innerWidth) / 2);
    const halfH = Math.max(1, (document.documentElement.clientHeight || global.innerHeight) / 2);
    target.x = clamp((event.clientX - cx) / halfW, -1, 1);
    wakeIdle();
  }

  /**
   * Тач-режим: ищем ближайший палец в зоне вокруг куба.
   * Зона — всё свободное место над селекторами: от верха экрана до
   * верхней кромки .pickers, на всю ширину. Нет пальцев в зоне —
   * взгляд возвращается в нейтраль.
   */
  function touchZone() {
    const rect = (ctx.root || ctx.container).getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const vw = document.documentElement.clientWidth || global.innerWidth;
    const vh = document.documentElement.clientHeight || global.innerHeight;

    let top = 0;
    let bottom = vh;
    // Нижняя граница — верх селекторов: они не должны «притягивать»
    // взгляд, когда пользователь листает список.
    const pickers = document.querySelector(".pickers");
    if (pickers) {
      const pr = pickers.getBoundingClientRect();
      if (pr.top > cy) bottom = pr.top;
    }
    // Верхняя граница — под кнопками шапки, чтобы тапы по меню не двигали взгляд.
    const header = document.querySelector(".hamburger");
    if (header) {
      const hr = header.getBoundingClientRect();
      if (hr.bottom < cy) top = hr.bottom;
    }

    return {
      cx: cx,
      cy: cy,
      left: 0,
      right: vw,
      top: top,
      bottom: bottom,
      halfW: Math.max(1, vw / 2),
      halfH: Math.max(1, (bottom - top) / 2),
    };
  }

  function onTouchLook(event) {
    if (!ctx) return;
    const zone = touchZone();
    const cx = zone.cx;
    const cy = zone.cy;

    let best = null;
    let bestDist = Infinity;
    const touches = (event && event.touches) || [];
    for (let i = 0; i < touches.length; i++) {
      const t = touches[i];
      if (
        t.clientX < zone.left ||
        t.clientX > zone.right ||
        t.clientY < zone.top ||
        t.clientY > zone.bottom
      ) {
        continue;
      }
      const dx = t.clientX - cx;
      const dy = t.clientY - cy;
      const dist = dx * dx + dy * dy;
      if (dist < bestDist) {
        bestDist = dist;
        best = t;
      }
    }

    if (!best) {
      target.x = 0;
      target.y = 0;
      wakeIdle();
      return;
    }
    target.x = clamp((best.clientX - cx) / zone.halfW, -1, 1);
    target.y = clamp((best.clientY - cy) / zone.halfH, -1, 1);
    wakeIdle();
    target.y = clamp((event.clientY - cy) / halfH, -1, 1);
  }

  function clamp(v, min, max) {
    return v < min ? min : v > max ? max : v;
  }

  /** Сброс взгляда в нейтраль (после смещения куба). */
  function resetLook() {
    target.x = 0;
    wakeIdle();
    target.y = 0;
  }

  function resetPointer() {
    target.x = 0;
    wakeIdle();
    target.y = 0;
  }

  function tickIdle() {
    if (!idleRunning || !ctx) return;
    current.x += (target.x - current.x) * 0.12;
    const settled =
      Math.abs(target.x - current.x) < IDLE_EPS &&
      Math.abs(target.y - current.y) < IDLE_EPS;
    if (settled) {
      // Догнали цель — фиксируем точное значение и засыпаем.
      // Иначе rAF крутится на 120 Гц ради нулевого смещения и жрёт батарею.
      current.x = target.x;
      current.y = target.y;
    }
    current.y += (target.y - current.y) * 0.12;
    ctx.container.style.setProperty("--cube-x", current.x * 4 + "px");
    ctx.container.style.setProperty("--cube-y", current.y * 4 + "px");
    ctx.eyes.forEach(function (eye) {
      eye.style.setProperty("--eye-x", current.x * 11 + "px");
      eye.style.setProperty("--eye-y", current.y * 11 + "px");
    if (settled) {
      idleSleeping = true;
      rafId = null;
      return;
    }
    });
    idleSleeping = false;
    if (staticMode) return;
    if (rafId === null) rafId = global.requestAnimationFrame(tickIdle);
  }
  /** Разбудить rAF-цикл, если он уснул в нейтрали. */
  function wakeIdle() {
    if (!idleRunning || staticMode || !idleSleeping) return;
    idleSleeping = false;
    if (rafId === null) rafId = global.requestAnimationFrame(tickIdle);
  }


  function startIdle() {
    if (idleRunning) return;
    idleRunning = true;
    rafId = global.requestAnimationFrame(tickIdle);
  }

  function stopIdle() {
    idleSleeping = false;
    idleRunning = false;
    if (rafId !== null) {
      global.cancelAnimationFrame(rafId);
      rafId = null;
    }
  }
  /**
   * Статичный режим (открытые настройки): кадр не меняется,
   * поэтому rAF-цикл полностью останавливаем.
   */
  function setStaticMode(on) {
    const next = !!on;
    if (staticMode === next) return;
    staticMode = next;
    if (staticMode) stopIdle();
    else startIdle();
  }


  function clearAccentClasses() {
    if (!ctx) return;
    // снимаем известные loop-классы статуса и все registered containerClass
    ctx.container.classList.remove("status-starting", "status-network_down");
    Object.keys(registry).forEach(function (name) {
      const def = registry[name];
      if (def.containerClass) ctx.container.classList.remove(def.containerClass);
      if (def.faceClass) ctx.face.classList.remove(def.faceClass);
    });
  }

  function stopAccent() {
    if (activeAccentName && registry[activeAccentName] && registry[activeAccentName].exit && ctx) {
      try {
        registry[activeAccentName].exit(ctx);
      } catch (e) {
        console.warn("ObxodCube accent exit failed:", activeAccentName, e);
      }
    }
    clearAccentClasses();
    activeAccentName = null;
  }

  /**
   * Запуск акцентной анимации по имени.
   * @param {string} name
   * @param {object} [opts]
   */
  function play(name, opts) {
    ensureMounted();
    const def = registry[name];
    if (!def) {
      console.warn("ObxodCube: animation not registered:", name);
      return;
    }

    // loop сменяет предыдущий loop; oneshot не обязан гасить loop (можно поверх)
    if (def.type !== "oneshot") {
      stopAccent();
      activeAccentName = name;
    }

    if (def.containerClass) ctx.container.classList.add(def.containerClass);
    if (def.faceClass) ctx.face.classList.add(def.faceClass);

    if (typeof def.enter === "function") {
      try {
        def.enter(ctx, opts || {});
      } catch (e) {
        console.warn("ObxodCube accent enter failed:", name, e);
      }
    }
  }

  function registerAnimation(name, definition) {
    if (!name || !definition) return;
    registry[name] = definition;
  }

  /**
   * Карта статус → дефолтный accent (можно переопределить через options.statusMap).
   * oneshot на transition обрабатывается снаружи или здесь по prev→next.
   */
  const defaultStatusAccent = {
    starting: "connecting",
    // Пауза — та же «спящая» анимация, что и при потере сети.
    paused: "waiting_net",
    network_down: "waiting_net",
    error: "error",
    // running / stopped — без loop
  };

  let prevStatus = "stopped";

  function setFaceStatusClass(st) {
    // не затираем accent-классы (cube-connecting, cube-asleep, …)
    var base = ["face-square"];
    var statusClasses = [
      "status-stopped",
      "status-stopping",
      "status-starting",
      "status-running",
      "status-error",
      "status-paused",
      "status-network_down",
    ];
    statusClasses.forEach(function (c) {
      ctx.face.classList.remove(c);
    });
    if (st) ctx.face.classList.add("status-" + st);
    if (!ctx.face.classList.contains("face-square")) {
      ctx.face.classList.add("face-square");
    }
  }

  function clearBusyTimer() {
    if (busyTimer !== null) {
      clearTimeout(busyTimer);
      busyTimer = null;
    }
  }

  function setPendingClass(on) {
    if (ctx && ctx.container) {
      ctx.container.classList.toggle("is-pending", !!on);
    }
    if (document.body) {
      document.body.classList.toggle("toggle-busy", !!on);
    }
    // Внешний shell синхронизирует uiBusy/класс тоггла, в том числе
    // когда блокировка снялась по таймауту.
    if (typeof global.obxodUiBusyChanged === "function") {
      try {
        global.obxodUiBusyChanged(!!on);
      } catch (e) {
        console.warn("obxodUiBusyChanged failed:", e);
      }
    }
  }

  function finishPending() {
    pendingTarget = null;
    busy = false;
    clearBusyTimer();
    setPendingClass(false);
  }

  function beginPending(target) {
    pendingTarget = target;
    busy = true;
    clearBusyTimer();
    setPendingClass(true);
    // Страховка: если бэкенд не ответил совсем, не держим UI вечно.
    busyTimer = setTimeout(function () {
      console.warn("ObxodCube: pending timeout, unlocking UI");
      finishPending();
    }, BUSY_TIMEOUT_MS);
  }

  /** Внешняя блокировка (смена режима/конфига, импорт и т.п.). */
  function setBusy(on) {
    ensureMounted();
    if (on) {
      if (!busy) {
        pendingTarget = "external";
        busy = true;
        clearBusyTimer();
        busyTimer = setTimeout(function () {
          console.warn("ObxodCube: external busy timeout, unlocking UI");
          finishPending();
        }, BUSY_TIMEOUT_MS);
      }
      setPendingClass(true);
    } else {
      finishPending();
    }
  }

  function isBusy() {
    return busy;
  }

  /** Оптимистичный клик по кубу: анимация и блокировка — мгновенно. */
  function toggleConnection() {
    if (busy) return;
    if (currentStatus === "starting" || currentStatus === "stopping") return;
    const target = currentStatus === "running" ? "stopped" : "running";
    beginPending(target);
    if (target === "running") {
      applyStatus("starting", "Подключение...");
    } else {
      applyStatus("stopping", "Отключение...");
    }
    if (typeof global.sendToPython === "function") {
      global.sendToPython({ action: "toggle_connection" });
    }
  }

  /** Публичный оптимистичный тоггл для внешних кнопок (диагностика и т.п.). */
  function requestToggle() {
    ensureMounted();
    toggleConnection();
  }

  function applyStatus(status, message) {
    const st = status || "stopped";
    const msg = message || "";
    const was = prevStatus;
    prevStatus = st;
    currentStatus = st;

    setFaceStatusClass(st);

    // status label / dot (если есть в DOM)
    if (ctx.statusDot) {
      ctx.statusDot.className = "status-dot " + (st || "");
    }
    if (ctx.statusText) {
      let label = STATUS_LABELS[st] || st;
      if (st === "error" && msg) label += " — " + msg;
      ctx.statusText.textContent = label;
      ctx.statusText.className =
        "status-text" +
        (st === "error" ? " error" : "") +
        (st === "network_down" || st === "paused" ? " network_down" : "");
    }

    // transition oneshots — до смены loop, чтобы connecting.exit не снёс DOM
    if (st === "running" && was === "starting" && registry.success) {
      play("success");
      activeAccentName = null; // success сам чистит connecting
      return;
    }
    if (st === "error" && was !== "error" && registry.error_enter) {
      play("error_enter");
    }

    // accent: loop по статусу
    const accentName = defaultStatusAccent[st];
    if (accentName) {
      // не перезапускаем тот же loop на каждый poll
      if (activeAccentName !== accentName) {
        play(accentName);
      }
    } else {
      stopAccent();
    }
  }

  function setStatus(status, message) {
    ensureMounted();
    const st = status || "stopped";

    // Пока идёт оптимистичное ожидание, игнорируем устаревшие статусы,
    // которые приходят от poller'а (например, старый running после клика
    // на отключение). Финальный статус снимает блокировку.
    if (pendingTarget === "running") {
      if (st === "running" || st === "error" || st === "network_down" || st === "paused") {
        finishPending();
      } else if (st === "starting") {
        applyStatus(st, message || "Подключение...");
        return;
      } else {
        return;
      }
    } else if (pendingTarget === "stopped") {
      if (st === "stopped" || st === "error" || st === "network_down" || st === "paused") {
        finishPending();
      } else {
        return;
      }
    }

    applyStatus(st, message);
  }

  function getStatus() {
    return currentStatus;
  }

  function mount(options) {
    ensureMounted(options || {});
    return api;
  }

  function setWindowVisible(visible) {
    if (visible) startIdle();
    else stopIdle();
  }

  /** Пересчёт точки привязки взгляда (после смещения куба). */
  function refreshAnchor() {
    // Позиция куба читается заново на каждом mousemove, поэтому достаточно
    // мягко вернуть взгляд в нейтраль — без рывка.
    resetLook();
  }

  function onToggle(cb) {
    toggleHandler = typeof cb === "function" ? cb : null;
  }

  const api = {
    mount: mount,
    setStatus: setStatus,
    getStatus: getStatus,
    play: play,
    stopAccent: stopAccent,
    registerAnimation: registerAnimation,
    setStaticMode: setStaticMode,
    setWindowVisible: setWindowVisible,
    setBusy: setBusy,
    isBusy: isBusy,
    requestToggle: requestToggle,
    refreshAnchor: refreshAnchor,
    onToggle: onToggle,
    /** @private debug */
    _registry: registry,
  };

  global.ObxodCube = api;
})(typeof window !== "undefined" ? window : globalThis);
