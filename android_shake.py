"""Детектор тряски телефона на Android.

Использует штатный ``SensorManager`` через Chaquopy: акселерометр отдаёт
ускорение, а тряской считается не одиночный всплеск, а серия резких
чередующихся скачков модуля ускорения (влево-вправо) за короткое окно.
"""

from __future__ import annotations

import logging
import math
import time

logger = logging.getLogger(__name__)


class ShakeDetector:
    """Ловит тряску устройства и вызывает ``on_shake``."""

    def __init__(
        self,
        on_shake,
        *,
        threshold: float = 3.0,
        min_reversals: int = 3,
        window: float = 1.0,
        cooldown: float = 1.2,
    ) -> None:
        self._on_shake = on_shake
        self._threshold = float(threshold)
        self._min_reversals = int(min_reversals)
        self._window = float(window)
        self._cooldown = float(cooldown)
        self._listener = None
        self._sensor_manager = None
        self._running = False
        self._prev_magnitude: float | None = None
        self._last_peak = 0.0
        self._last_sign = 0
        self._reversal_times: list[float] = []
        self._last_shake = -self._cooldown

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> bool:
        if self._running:
            return True
        try:
            from android.content import Context
            from android.hardware import Sensor, SensorEventListener, SensorManager
            from java import dynamic_proxy
            from org.beeware.android import MainActivity
        except Exception as e:
            logger.debug("shake imports: %s", e)
            return False

        try:
            activity = MainActivity.singletonThis
            if activity is None:
                return False
            manager = activity.getSystemService(Context.SENSOR_SERVICE)
            if manager is None:
                return False
            sensor = manager.getDefaultSensor(Sensor.TYPE_ACCELEROMETER)
            if sensor is None:
                logger.info("Shake detector: акселерометр недоступен")
                return False

            detector = self

            class _Listener(dynamic_proxy(SensorEventListener)):
                def onSensorChanged(self, event):
                    try:
                        values = event.values
                        detector._on_values(
                            float(values[0]),
                            float(values[1]),
                            float(values[2]),
                        )
                    except Exception as exc:
                        logger.debug("shake sensor: %s", exc)

                def onAccuracyChanged(self, sensor, accuracy):
                    pass

            listener = _Listener()
            ok = manager.registerListener(
                listener, sensor, SensorManager.SENSOR_DELAY_GAME
            )
            if not ok:
                logger.info("Shake detector: не удалось подписаться на сенсор")
                return False
            self._listener = listener
            self._sensor_manager = manager
            self._running = True
            self._prev_magnitude = None
            self._last_peak = 0.0
            self._last_sign = 0
            self._reversal_times.clear()
            self._last_shake = -self._cooldown
            logger.info("Shake detector: запущен")
            return True
        except Exception as e:
            logger.debug("shake start: %s", e)
            return False

    def stop(self) -> None:
        if not self._running:
            return
        try:
            if self._sensor_manager is not None and self._listener is not None:
                self._sensor_manager.unregisterListener(self._listener)
        except Exception as e:
            logger.debug("shake stop: %s", e)
        self._running = False
        self._listener = None
        self._sensor_manager = None
        self._reversal_times.clear()
        self._last_sign = 0
        logger.info("Shake detector: остановлен")

    def _on_values(self, x: float, y: float, z: float) -> None:
        now = time.monotonic()
        magnitude = math.sqrt(x * x + y * y + z * z)
        prev = self._prev_magnitude
        self._prev_magnitude = magnitude
        if prev is None:
            return

        # Резкая смена модуля ускорения между соседними отсчётами — это
        # встряхивание; спокойное ношение даёт плавные изменения.
        delta = magnitude - prev
        if abs(delta) < self._threshold or now - self._last_peak < 0.04:
            return

        self._last_peak = now
        sign = 1 if delta > 0 else -1
        if self._last_sign and sign != self._last_sign:
            # Смена направления скачка — встряхивание «влево-вправо».
            self._reversal_times.append(now)
            cutoff = now - self._window
            self._reversal_times = [t for t in self._reversal_times if t >= cutoff]
            if (
                len(self._reversal_times) >= self._min_reversals
                and now - self._last_shake >= self._cooldown
            ):
                self._last_shake = now
                self._reversal_times.clear()
                self._last_sign = 0
                logger.info("Shake detector: тряска обнаружена")
                try:
                    self._on_shake()
                except Exception as e:
                    logger.debug("shake callback: %s", e)
                return
        self._last_sign = sign
