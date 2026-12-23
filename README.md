# Obxod-BOX

**Obxod-BOX** — это клиент для обхода блокировок с графическим интерфейсом, построенный на Python и Toga. Приложение управляет Xray-ядром, предоставляет системный трей, настройки маршрутизации и удобный установщик для Windows.

## 🚀 Возможности

- **Графический интерфейс** на Toga (кросс-платформенный)
- **Системный трей** с быстрым доступом к настройкам
- **Автозапуск** — задача планировщика с правами администратора (фолбэк — `HKCU\...\Run`), опционально сразу в трей
- **Автоподключение** при появлении сети и автообновление подписок раз в час
- **Управление Xray** — автоматический запуск/остановка ядра
- **Версии ядра** — выбор из поддерживаемого диапазона, кеш `bin/cores/`, отложенный выбор после обновления клиента
- **Маршрутизация** — пресеты для обхода блокировок (RU-auto-routing и др.)
- **Настройки провайдеров** — гибкая конфигурация подключений
- **Установщик для Windows** — SFX-архив с 7-Zip (включает Python runtime)
- **Кроссплатформенность** — исходники упакованы для запуска на Linux/macOS

## 📦 Структура проекта

```
obxod-box/
├── main.py                 # Точка входа
├── main_window.py          # Главное окно приложения
├── config.py               # Конфигурация
├── autostart.py            # Автозапуск (планировщик / реестр)
├── app_restart.py          # Перезапуск клиента из UI
├── runtime_utils.py        # Чтение лога ядра, выбор активного конфига
├── net_utils.py            # Сетевые утилиты, версии ядра
├── network_watcher.py      # Мониторинг сети
├── platform_info.py        # Информация о платформе
├── platform_tray.py        # Системный трей
├── xray_manager.py         # Управление Xray
├── xray_supervisor.py      # Супервизор Xray
├── loading_window.py       # Окно загрузки
├── start.bat / start.sh    # Скрипты запуска
├── requirements.txt        # Python зависимости
├── assets/                 # Ресурсы (иконки, изображения)
├── installer/              # Модуль установщика (SFX)
│   ├── build_sfx_proper.py # Сборка SFX установщика
│   ├── core.py             # Ядро установщика
│   ├── gui.py              # GUI установщика
│   ├── cli.py              # CLI установщика
│   ├── install.bat         # Скрипт установки
│   └── 7zsd_All.sfx        # 7-Zip SFX модуль
├── runtime/                # Встроенный Python runtime (для Windows)
├── cfg/                    # Конфигурационные файлы
│   ├── routing/            # Пресеты маршрутизации
│   └── providers/          # Настройки провайдеров
├── mkbuild.ps1             # Скрипт сборки релизов (PowerShell)
├── .buildignore            # Исключения для сборки
└── .gitignore              # Исключения для Git
```

## 🛠 Сборка релизов

### Локальная сборка (Windows)

```powershell
# Сборка с автоматическим поднятием patch-версии (x)
.\mkbuild.ps1

# Сборка с поднятием minor-версии (y)
.\mkbuild.ps1 -Bump y

# Сборка с поднятием major-версии (z)
.\mkbuild.ps1 -Bump z

# Только бандл приложения (без установщика)
.\mkbuild.ps1 -NoInstaller
```

### Автоматическая сборка (GitHub Actions)

При пуше в `main` автоматически запускается workflow:
1. Устанавливает Python 3.11 и 7-Zip
2. Запускает `mkbuild.ps1` для сборки установщика и бандла
3. Создает GitHub Release с артефактами:
   - `Obxod-BOX-Setup-vX.Y.Z.exe` — установщик для Windows
   - `obxod-box-vX.Y.Z-windows.zip` — архив с установщиком и бандлом приложения

Артефакты доступны в разделе **Releases** репозитория.

Android APK для релиза подписывается постоянным keystore. Для Android job
нужно добавить в **Settings → Secrets and variables → Actions** секреты
`ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS` и
`ANDROID_KEY_PASSWORD`. Keystore нельзя коммитить в репозиторий; его резервную
копию нужно хранить отдельно. При потере или смене ключа APK не сможет обновить
уже установленное приложение.

## 🖥 Запуск из исходников

### Windows
```cmd
start.bat
```

Фоновый запуск (как при автозапуске) — сразу в трей, без загрузочного окна:

```cmd
start.bat --tray
```

`--tray` работает только если окружение уже готово (.NET, `bin/xray.exe`,
`geo/`); иначе клиент откроет обычное загрузочное окно.

### Linux / macOS
```bash
# Установить зависимости
pip install -r requirements.txt

# Запуск
python main.py
```

## ⚙️ Конфигурация

При первом запуске создаются:
- `cfg/app-config.json` — основные настройки приложения
- `cfg/x-ray_conf.json` — конфигурация Xray
- `cfg/routing/` — пресеты маршрутизации
- `cfg/providers/` — настройки провайдеров
- `bin/` — бинарные файлы Xray (скачиваются автоматически)
- `bin/cores/` — кеш версий ядра (`xray-<version>.exe`)
- `geo/` — geoip/geosite файлы (скачиваются автоматически)
- `logs/` — логи приложения и `last-runtime-config.json` (активный конфиг с замаскированным паролем прокси)

Ключевые настройки в `cfg/app-config.json`:

| Ключ | Смысл |
|---|---|
| `autostart_enabled` / `autostart_background` | автозапуск при входе, сразу в трей |
| `autoconnect_enabled` | подключаться при первом появлении сети |
| `subscription_auto_update_enabled` | обновлять подписки раз в час |
| `ping_on_startup` / `ping_after_subscription_update` | пинг после старта / после обновления подписки |
| `routing_enabled` | применять выбранный набор правил (не теряя `routing_set`) |
| `xray_version` / `xray_version_explicit` | выбранная версия ядра и признак явного выбора |
| `xray_version_pending_choice` | отложенный вопрос о версии ядра после обновления клиента |
| `xray_snapshot` | снимок версий ядра, которым собран запущенный клиент |

## 📋 Требования

### Для разработки
- Python 3.11+
- 7-Zip (для сборки установщика на Windows)

### Для запуска
- Windows 10/11 (установщик включает Python runtime)
- Linux/macOS — Python 3.11+ + зависимости из `requirements.txt`

## 🔧 Зависимости

```
toga                    # GUI фреймворк
psutil                  # Системные утилиты
pythonnet (Windows)     # .NET интеграция для трея
```

## 📄 Лицензия

MIT License — см. файл [LICENSE](LICENSE) для деталей.

## 🤝 Участие в разработке

1. Форкните репозиторий
2. Создайте ветку для фичи (`git checkout -b feature/amazing-feature`)
3. Закоммитьте изменения (`git commit -m 'Add amazing feature'`)
4. Запушьте ветку (`git push origin feature/amazing-feature`)
5. Откройте Pull Request

## 📖 Документация для агентов и разработчиков

Модульная документация находится в [`/docs/for-agents/`](docs/for-agents/):

- [AGENTS.md](docs/for-agents/AGENTS.md) — точка входа, обзор проекта и ссылки на все документы
- [worktree.md](docs/for-agents/worktree.md) — назначение всех элементов верхнего уровня в дереве репозитория
- [modules.md](docs/for-agents/modules.md) — подробное описание ключевых Python-модулей

## 📞 Поддержка

- Issues: [GitHub Issues](https://github.com/ADSFAL-US/Obxod-Box/issues)
