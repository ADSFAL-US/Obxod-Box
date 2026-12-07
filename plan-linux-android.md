# План: сборка под Linux и Android, MVP Android

Документ самодостаточен: каждая правка привязана к файлу и символу, каждый
элемент логики описан без отсылок к обсуждению.

Схема — текстом (arc-lang в окружении недоступен).

---

## 0. Статус

- [ ] Общие пути (`app_paths.py`)
- [ ] Linux: установка в `/usr`, права, `.deb`, Arch, tar.gz
- [ ] Android: Briefcase, детект платформы, трансмутация окна, честная деградация
- [ ] Ядро: desktop — переключаемое, Android — набор `.so` (MVP: пусто)
- [ ] CI: один релиз, все артефакты
- [ ] Тесты

---

## 1. Принятые решения

1. **Один тег `vX.Y.Z` на все платформы.** Все артефакты (Windows, Linux,
   Android) публикуются в одном GitHub Release. Версия считается один раз
   в отдельной job и раздаётся остальным.
2. **Linux ставится в `/usr`.** Код и рантайм — `/usr/lib/obxod-box/`,
   симлинк `/usr/bin/obxod-box`, `.desktop` в `/usr/share/applications`,
   иконка в `/usr/share/icons/hicolor/256x256/apps`.
3. **Python-рантайм вкладывается в пакет.** python-build-standalone 3.11 +
   PyGObject, собранный в CI против этого рантайма. Пакет работает без сети.
4. **Права root на Linux запрашиваются при запуске**, а не при поднятии
   туннеля. Механизм — `pkexec` + polkit-политика с `auth_admin_keep`.
   Приложение после повышения работает от root, но пишет файлы в домашний
   каталог реального пользователя (`PKEXEC_UID`) и выставляет владельца.
5. **Android MVP — оболочка без ядра.** Приложение собирается, ставится,
   запускается, UI полностью работает. Подключение отдаёт честную ошибку
   «ядро Xray не встроено в эту сборку». `VpnService` и набор `.so` —
   следующая итерация; в этой итерации Kotlin-код не добавляется (мёртвый
   код без ядра).
6. **Версия ядра на Android — из набора `.so` в APK (следующая итерация).**
   Xray-core публикует Android-сборки (`Xray-android-arm64-v8a.zip`), внутри —
   обычный ELF `xray`. Android 10+ запрещает `exec` из каталогов приложения,
   но `nativeLibraryDir` (куда попадают `.so` из `jniLibs`) исполнять
   разрешено — так работает v2rayNG. Значит в APK можно положить несколько
   версий под разными именами (`libxray_26_11_9.so`, `libxray_26_10_31.so`)
   и запускать выбранную. Требуется `android:extractNativeLibs="true"`,
   иначе `.so` не распаковываются на диск и `exec` невозможен.
   В MVP ядра нет вообще (см. п. 5), поэтому блок выбора версии скрыт.
   На десктопе переключение версий остаётся как есть (`bin/cores/`).
7. **APK — debug-подпись.** В Play Store не идёт, ставится вручную.
   Собираются ABI `arm64-v8a` и `armeabi-v7a` (x86_64 не нужен вне эмулятора).
8. **Arch собирается в контейнере `archlinux:latest`** с отдельным
   непривилегированным пользователем `builder` (иначе `makepkg` отказывается
   работать от root).
9. **tar.gz — исходники + `start.sh`** (текущее поведение). Для дистрибутивов
   вне Debian/Ubuntu/Arch пользователь ставит зависимости сам.

---

## 2. Схема

```
                    ┌──────────────────────────────┐
                    │  GitHub Actions: version job │
                    │  bump → vX.Y.Z               │
                    └──────────────┬───────────────┘
                                   │ new_version
        ┌──────────────┬───────────┼────────────┬──────────────┐
        ▼              ▼           ▼            ▼              ▼
   ┌─────────┐   ┌──────────┐ ┌─────────┐ ┌──────────┐  ┌───────────┐
   │ Windows │   │ Linux    │ │ Linux   │ │ Linux    │  │ Android   │
   │ SFX+bun │   │ runtime  │ │ .deb    │ │ Arch     │  │ debug APK │
   │  dle    │   │ tar.gz   │ │         │ │ .pkg.tar │  │           │
   └────┬────┘   └────┬─────┘ └────┬────┘ └────┬─────┘  └─────┬─────┘
        └─────────────┴────────────┴───────────┴──────────────┘
                                   ▼
                    ┌──────────────────────────────┐
                    │  GitHub Release vX.Y.Z       │
                    │  (один тег, все артефакты)   │
                    └──────────────────────────────┘
```

Потоки данных в приложении (после правок):

```
код (read-only)                    данные (writable)
─────────────────                  ──────────────────────────────
APP_DIR/*.py                       Windows: APP_DIR/{cfg,bin,geo,logs}
APP_DIR/assets/                    Linux:   ~/.config/obxod-box
APP_DIR/cfg/routing/*.json                 ~/.local/share/obxod-box/{bin,geo,providers,routing}
                                           ~/.local/state/obxod-box/logs
                                   Android: app.paths.{config,data,logs}
```

---

## 3. Общие изменения: разделение кода и данных

### 3.1 Новый модуль `app_paths.py`

Единственный источник путей. Не импортирует `toga` на уровне модуля.

```python
APP_DIR = Path(__file__).resolve().parent

_app = None                      # toga.App, привязывается в App.startup
def bind(app) -> None: ...

def assets_dir() -> Path:        # APP_DIR / "assets"  (всегда)
def config_dir() -> Path:
def data_dir() -> Path:
def logs_dir() -> Path:
def bin_dir() -> Path:           # data_dir() / "bin"
def geo_dir() -> Path:           # data_dir() / "geo"
def providers_dir() -> Path:     # config_dir() / "providers"
def routing_dir() -> Path:       # config_dir() / "routing"
def fix_owner(path: Path) -> None
```

Правила по платформам:

| Платформа | config | data | logs |
|---|---|---|---|
| Windows | `APP_DIR/cfg` | `APP_DIR` | `APP_DIR/logs` |
| Linux | `$XDG_CONFIG_HOME/obxod-box` (fallback `~/.config/obxod-box`) | `$XDG_DATA_HOME/obxod-box` (fallback `~/.local/share/obxod-box`) | `$XDG_STATE_HOME/obxod-box/logs` (fallback `~/.local/state/obxod-box/logs`) |
| Android | `_app.paths.config` | `_app.paths.data` | `_app.paths.logs` |

Следствия (проверено по текущему коду):

- Windows: `routing_dir()` = `APP_DIR/cfg/routing` — совпадает с текущим
  `main_window._routing_dir()`; `providers_dir()` = `APP_DIR/cfg/providers` —
  совпадает с `_providers_dir()`; `bin_dir()` = `APP_DIR/bin`,
  `geo_dir()` = `APP_DIR/geo` — совпадает с `XrayManager.__init__`.
- Linux: `routing_dir()` = `~/.config/obxod-box/routing`,
  `providers_dir()` = `~/.config/obxod-box/providers`,
  `bin_dir()` = `~/.local/share/obxod-box/bin`,
  `geo_dir()` = `~/.local/share/obxod-box/geo`.
- Android: `routing_dir()` = `app.paths.config/routing`,
  `providers_dir()` = `app.paths.config/providers`,
  `bin_dir()` = `app.paths.data/bin`, `geo_dir()` = `app.paths.data/geo`.

Windows-ветка обязана возвращать ровно те же пути, что сейчас, — иначе
сломается обновление существующих установок (установщик сохраняет `cfg/`).

`_real_home()`: если задан `PKEXEC_UID` или `SUDO_UID`, брать домашний каталог
этого uid через `pwd.getpwuid`, иначе `Path.home()`. Нужно, потому что под
`pkexec` `HOME=/root`. `pwd` импортируется внутри функции — на Windows модуля
нет:

```python
def _real_home() -> Path:
    uid = os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID")
    if uid:
        import pwd
        return Path(pwd.getpwuid(int(uid)).pw_dir)
    return Path.home()
```

`fix_owner(path)`: если `PKEXEC_UID` задан и `os.geteuid() == 0` — рекурсивно
`os.chown` на этого uid/gid. Вызывается после записи конфига и логов.

### 3.2 `config.py`

- `Config.__init__`: путь по умолчанию → `app_paths.config_dir() / "app-config.json"`.
- `Config.save()`: после записи — `app_paths.fix_owner(self._path)`.

### 3.3 `xray_manager.py`

`XrayManager.__init__`:
- `cfg_path` → `app_paths.config_dir() / "x-ray_conf.json"`
- `logs_dir` → `app_paths.logs_dir()`
- `bin_dir` → `app_paths.bin_dir()`
- `geo_dir` → `app_paths.geo_dir()`

`_build_runtime_config`: `routing_dir` → `app_paths.routing_dir()`.

### 3.4 `main_window.py`

- `_routing_dir()` → `app_paths.routing_dir()`
- `_providers_dir()` → `app_paths.providers_dir()`
- `_load_ui_html()` / `_install_tray()`: `assets_dir` → `app_paths.assets_dir()`

### 3.5 `main.py`

- `_LOG_DIR` больше не вычисляется на импорте. На импорте — только
  `StreamHandler`. Файловый `FileHandler` и `faulthandler` добавляются
  в `App.startup` после `app_paths.bind(self)`.
  Причина: на Android `app.paths` доступен только после создания `App`.
- `App.startup`: первой строкой `app_paths.bind(self)`, затем
  `_setup_file_logging()`.
- `_can_start_in_tray`: `xray_exe` → `app_paths.bin_dir() / xray_binary_name()`,
  `geo_dir` → `app_paths.geo_dir()`. Сейчас функция смотрит в `_APP_DIR/bin`
  и `_APP_DIR/geo`; после 3.3 на Linux это неверный путь, и фоновый старт
  всегда падал бы в загрузочное окно.
- `_start_instance_server`: первой строкой `if is_mobile(): return`.
  На Android сокет и `instance.json` бессмысленны.

### 3.6 `loading_window.py`

- `run_download_stages`: `bin_dir`/`geo_dir` → `app_paths.bin_dir()` /
  `app_paths.geo_dir()`.
- `_check_update_stage`: `app_dir` → `app_paths.APP_DIR`.

### 3.7 `start.sh`

- `SCRIPT_DIR` считается через `readlink -f`, иначе запуск через симлинк
  `/usr/bin/obxod-box` даёт `SCRIPT_DIR=/usr/bin` и скрипт не находит
  `runtime/` и `main.py`:

  ```bash
  SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
  ```

- `ensure_runtime` первой строкой проверяет маркер и выходит:

  ```bash
  ensure_runtime() {
    if [[ -f "$RUNTIME/.packaged" ]]; then return 0; fi
    ...
  ```

  Без этого при любом сбое `import toga, psutil` скрипт делает
  `rm -rf "$RUNTIME"` — в `/usr/lib` это либо ошибка, либо (под root) снос
  пакетного рантайма. `sync_requirements` тоже пропускается при `.packaged`.

- `export OBXOD_ELEVATED=1` сразу после `set -euo pipefail` (см. 4.1).

- Логи: `$XDG_STATE_HOME/obxod-box/logs` (fallback
  `~/.local/state/obxod-box/logs`), а не `$SCRIPT_DIR/logs`:

  ```bash
  LOG_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/obxod-box/logs"
  mkdir -p "$LOG_DIR"
  exec "$PY" "$SCRIPT_DIR/main.py" >>"$LOG_DIR/startup.log" 2>&1
  ```

  Существующий `mkdir -p "$SCRIPT_DIR/logs"` удаляется.

### 3.8 Остальные жёстко прописанные пути

Три места пишут в `Path.home()` или `APP_DIR`, что на Android недоступно
(каталог приложения read-only, `~/Downloads` не существует).

**`single_instance._instance_file()`** — сейчас
`LOCALAPPDATA or Path.home()` + `/Obxod-BOX/instance.json`.
Правка:

```python
def _instance_file() -> Path:
    if is_mobile():
        return app_paths.data_dir() / "instance.json"
    base = os.environ.get("LOCALAPPDATA") or str(app_paths._real_home())
    return Path(base) / "Obxod-BOX" / "instance.json"
```

`_real_home()` вместо `Path.home()` обязателен и на Linux: под `pkexec`
`HOME=/root`, и elevated-процесс писал бы `/root/Obxod-BOX/instance.json`,
а пользовательский `request_restore()` читал бы `~/Obxod-BOX/...` — второй
запуск не нашёл бы первый.

**`auto_update.get_downloads_folder()`** — сейчас `Path.home() / "Downloads"`.
На Android `get_platform_asset_name()` возвращает `None`, поэтому функция
не вызывается, но защищаемся явно:

```python
def get_downloads_folder() -> Path:
    if is_mobile():
        return app_paths.data_dir() / "downloads"
    return app_paths._real_home() / "Downloads"
```

**`main.py` импорт-тайм** — `_LOG_DIR.mkdir()` и
`(_LOG_DIR / "fault.log").open("a")` выполняются при импорте модуля.
На Android это `PermissionError` до создания `App`. Правка описана в 3.5:
на импорте только `StreamHandler`, файловый лог и `faulthandler` —
в `App.startup` после `app_paths.bind(self)`.

**`ui_watchdog._dump_stacks`** — пишет в `self._app_dir / "logs"`.
На Android сторож отключён (5.7, п. 3), поэтому правка не нужна.

---

## 4. Linux

### 4.1 Права

`net_utils.relaunch_as_admin()` — добавить ветку Linux:

```python
start_sh = app_paths.APP_DIR / "start.sh"
cmd = ["pkexec", str(start_sh), *sys.argv[1:]]
```

- `pkexec` не найден (`shutil.which("pkexec") is None`) → `False`,
  приложение продолжает работу без TUN.
- `OBXOD_ELEVATED` уже в окружении → повторно не поднимаем (защита от цикла,
  тот же флаг использует Windows-ветка).
- **`env` в вызове не используется.** `pkexec` матчит polkit-политику по
  первому аргументу; с `env` первым аргументом политика
  `exec.path=/usr/lib/obxod-box/start.sh` не применится и `auth_admin_keep`
  не сработает. Флаг выставляется внутри `start.sh`:
  `export OBXOD_ELEVATED=1` сразу после `set -euo pipefail`.
- `DISPLAY`/`WAYLAND_DISPLAY`/`XAUTHORITY` передаются не через `env`, а
  сохраняются политикой: `allow_gui=true` (см. 4.2) заставляет `pkexec`
  пробросить их в дочерний процесс. `XAUTHORITY` обязателен, потому что под
  `pkexec` `HOME=/root` и `~/.Xauthority` не найдётся.
- Путь к `start.sh` берётся из `app_paths.APP_DIR`, а не из `sys.argv[0]`:
  при запуске через симлинк `/usr/bin/obxod-box` argv указывает на симлинк.
- Для tar.gz-установки (без polkit-политики) `pkexec` уйдёт в generic-действие:
  пароль спросит, но `auth_admin_keep` не будет — повторный запрос возможен
  только после перезапуска, что для нас не проблема.

`main._ensure_admin()` — убрать ранний `return` для не-Windows:

```
Windows: как сейчас (UAC)
Linux:   если geteuid() != 0 и не OBXOD_ELEVATED → relaunch_as_admin()
         если не удалось → warning, TUN недоступен, PROXY работает
Android: ничего
```

Повышение происходит **один раз при запуске**. `pkexec` с
`auth_admin_keep` кэширует авторизацию, но приложение и так живёт до выхода,
поэтому повторных запросов нет.

**Порядок в `main()`.** На Linux повышение прав перезапускает процесс,
поэтому `_ensure_admin()` вызывается **до** захвата блокировки единственного
экземпляра — иначе старый и новый процессы подерутся за неё:

```python
def main():
    _wait_for_previous_instance()
    start_in_tray = "--tray" in sys.argv[1:]

    linux = get_platform() == Platform.LINUX
    if linux:
        _ensure_admin()          # может перезапустить процесс и выйти

    if not single_instance.acquire(retries=20 if linux else 0):
        if not _handle_second_instance(start_in_tray):
            return None
    atexit.register(single_instance.release)

    if not linux:
        _ensure_admin()          # Windows: UAC после проверки экземпляра
    return App("Obxod-BOX", "org.obxod.box", start_in_tray=start_in_tray)
```

На Windows порядок не меняется: второй запуск по-прежнему показывает
«уже запущено» без запроса UAC.

### 4.2 polkit-политика

`packaging/linux/org.obxod.box.policy`:

```xml
<action id="org.obxod.box.launch">
  <description>Obxod-BOX</description>
  <message>Требуются права администратора для TUN-режима</message>
  <defaults>
    <allow_any>no</allow_any>
    <allow_inactive>no</allow_inactive>
    <allow_active>auth_admin_keep</allow_active>
  </defaults>
  <annotate key="org.freedesktop.policykit.exec.path">/usr/lib/obxod-box/start.sh</annotate>
  <annotate key="org.freedesktop.policykit.exec.allow_gui">true</annotate>
</action>
```

`allow_gui=true` обязателен: без него `pkexec` не передаст `DISPLAY`/`WAYLAND_DISPLAY`.

### 4.3 Раскладка пакета

```
/usr/lib/obxod-box/
    *.py, assets/, cfg/routing/, runtime/ (PBS 3.11 + PyGObject), bin/, geo/
/usr/bin/obxod-box -> /usr/lib/obxod-box/start.sh
/usr/share/applications/obxod-box.desktop
/usr/share/icons/hicolor/256x256/apps/obxod-box.png
/usr/share/polkit-1/actions/org.obxod.box.policy
```

`/usr/bin/obxod-box` — именно симлинк, а не копия: `start.sh` считает
`SCRIPT_DIR` через `readlink -f` (3.7), поэтому находит `runtime/` и `main.py`
в `/usr/lib/obxod-box`. Копия дала бы `SCRIPT_DIR=/usr/bin` и падение.

`obxod-box.desktop`:

```
[Desktop Entry]
Type=Application
Name=Obxod-BOX
Exec=/usr/bin/obxod-box
Icon=obxod-box
Terminal=false
Categories=Network;
```

### 4.4 `.deb`

`packaging/linux/debian/DEBIAN/control`:

```
Package: obxod-box
Version: <v>
Architecture: amd64
Depends: libgtk-3-0, libwebkit2gtk-4.1-0, gir1.2-gtk-3.0,
         gir1.2-webkit2-4.1, libgirepository-1.0-1, libcairo2
Maintainer: ADSFAL-US
Description: Obxod-BOX VPN client
```

`libcairo2` и `libgirepository-1.0-1` — прямые зависимости PyGObject
(`pycairo` и `girepository`), без них `import gi` падает.

Сборка: `dpkg-deb --build --root-owner-group <tree> obxod-box_<v>_amd64.deb`.

`--root-owner-group` обязателен: иначе в архив попадут uid/gid сборщика CI.

### 4.5 Arch

`packaging/arch/PKGBUILD`:

```
pkgname=obxod-box
pkgver=<v>
pkgrel=1
arch=('x86_64')
depends=('gtk3' 'webkit2gtk-4.1' 'gobject-introspection-runtime' 'cairo')
source=()
sha256sums=()

prepare() {
  mkdir -p "$srcdir/obxod-box"
  cp -a "$startdir/app/." "$srcdir/obxod-box/"
}

package() {
  install -d "$pkgdir/usr/lib/obxod-box"
  cp -a "$srcdir/obxod-box/." "$pkgdir/usr/lib/obxod-box/"
  install -d "$pkgdir/usr/bin"
  ln -s /usr/lib/obxod-box/start.sh "$pkgdir/usr/bin/obxod-box"
  install -Dm644 "$srcdir/obxod-box.desktop" \
      "$pkgdir/usr/share/applications/obxod-box.desktop"
  install -Dm644 "$srcdir/obxod-box.png" \
      "$pkgdir/usr/share/icons/hicolor/256x256/apps/obxod-box.png"
  install -Dm644 "$srcdir/org.obxod.box.policy" \
      "$pkgdir/usr/share/polkit-1/actions/org.obxod.box.policy"
}
```

`source=()`/`sha256sums=()` обязательны — без них `makepkg` отказывается
работать. Дерево приложения кладётся в `$startdir/app` job'ом CI.

Сборка в CI: контейнер `archlinux:latest`, `useradd -m builder`,
`pacman -S --noconfirm base-devel`, затем от `builder`:

```bash
pacman -S --noconfirm --asdeps gtk3 webkit2gtk-4.1 gobject-introspection-runtime cairo
makepkg --nodeps --noconfirm
```

`makepkg -s` от `builder` без sudo не поставит `depends`, поэтому зависимости
ставятся заранее, а сборка идёт с `--nodeps`.

### 4.6 Рантайм

Отдельная job `linux-runtime` (**ubuntu-24.04**, x86_64):

1. Скачать `cpython-3.11.11+<tag>-x86_64-unknown-linux-gnu-install_only.tar.gz`
   (те же `PBS_TAG`/`PBS_VER`, что в `start.sh`).
2. `apt install libgirepository-2.0-dev libcairo2-dev pkg-config gobject-introspection libglib2.0-dev`.
3. `pip install PyGObject` в этот рантайм (собирается из исходников).
4. `pip install -r requirements.txt` (без `pythonnet` — маркер `sys_platform`).
5. `touch runtime/.packaged`.
6. Артефакт `runtime-linux-x86_64.tar.gz` — его забирают job'ы `linux-deb`
   и `linux-arch`.

**Почему 24.04, а не 22.04.** `toga-gtk==0.5.7` требует
`pygobject>=3.55.1`, а PyGObject 3.56 собирается только против
`girepository-2.0` (glib ≥ 2.80). На 22.04 glib 2.72 — сборка падает на
`dependency('girepository-2.0')`. На 24.04 glib 2.80 и
`libgirepository-2.0-dev` есть в репозитории.

Следствие: glibc 2.39 → `.deb` не встанет на Ubuntu 22.04 и Debian 12.
Минимальные поддерживаемые дистрибутивы: Ubuntu 24.04+, Debian 13+,
Fedora 40+. Это фиксируется в README и в `Depends` (через
`libc6 (>= 2.39)`).

Риск: PyGObject, собранный на Ubuntu 24.04, линкуется к
`libgirepository-2.0.so.0`. На Arch эта библиотека есть
(`gobject-introspection-runtime`), ABI glib стабилен. Если импорт упадёт —
Arch-пакет пересобирает PyGObject в своём контейнере (запасной путь,
описан в `packaging/arch/build.sh`).

---

## 5. Android

### 5.1 Детект платформы

`platform_info.get_platform()` — явная проверка первой строкой:

```python
if sys.platform == "android":
    return Platform.ANDROID
```

Подтверждение: метаданные самого `toga` объявляют
`Requires-Dist: toga-android==0.5.7; sys_platform == "android"` — значит
на Android `sys.platform` равен `"android"`, а не `"linux"`. Это же
значение использует pip внутри Chaquopy при выборе бэкенда.

Вторичная проверка (на случай нестандартной сборки):

```python
if hasattr(sys, "getandroidapilevel"):
    return Platform.ANDROID
```

`sys.getandroidapilevel` объявлена в `Python/sysmodule.c` под
`#ifdef ANDROID_API_LEVEL` (проверено по исходникам CPython 3.11).

Существующая проверка `BRIEFCASE_PLATFORM` остаётся как третичная.

**Важно:** текущий код проверяет `p.startswith("linux")` и вернёт
`Platform.LINUX` для Android, если новые проверки не поставить первыми.
Именно поэтому `network_watcher` и `xray_manager` ведут себя на Android
как на Linux (см. 5.7).

Добавить:

```python
def supports_core_switch() -> bool:
    """Переключение версии ядра в рантайме."""
    return get_platform() in (Platform.WINDOWS, Platform.LINUX, Platform.MACOS)

def supports_autostart() -> bool:
    return get_platform() in (Platform.WINDOWS, Platform.LINUX)

def tun_backend() -> str:
    """wintun | native | vpnservice | none"""
```

### 5.2 `pyproject.toml`

Добавить секции (существующие `[tool.ruff]`/`[tool.pylint]` не трогаются):

```toml
[tool.briefcase]
project_name = "Obxod-BOX"
bundle = "org.obxod"
version = "0.0.0"
url = "https://github.com/ADSFAL-US/Obxod-Box"
license.file = "LICENSE"
author = "ADSFAL-US"
author_email = "noreply@example.com"

[tool.briefcase.app.obxod-box]
formal_name = "Obxod-BOX"
description = "Клиент для обхода блокировок"
icon = "assets/logo500x500"
sources = [
    "main.py", "main_window.py", "loading_window.py", "config.py",
    "app_paths.py", "app_restart.py", "autostart.py", "auto_update.py",
    "dotnet_runtime.py", "network_diagnostics.py", "network_watcher.py",
    "net_utils.py", "platform_info.py", "platform_tray.py",
    "runtime_utils.py", "single_instance.py", "ui_watchdog.py",
    "version.py", "xray_errors.py", "xray_manager.py", "xray_supervisor.py",
    "obxod_box.py", "assets", "cfg/routing/RU-auto-routing.json",
]
requires = ["toga==0.5.7", "psutil==7.2.2"]

[tool.briefcase.app.obxod-box.android]
requires = ["toga-android==0.5.7"]
build_gradle_extra_content = """
chaquopy {
    defaultConfig {
        staticProxy("toga_android.widgets.internal.webview")
    }
}
"""
build_gradle_dependencies = ["androidx.webkit:webkit:1.15.0"]
permission.INTERNET = true
permission.ACCESS_NETWORK_STATE = true
```

`psutil` в Android-зависимостях **не нужен**: `network_watcher` уже умеет
работать без него (`psutil = None`), а C-расширение под Chaquopy может не
собраться. На Android сеть всё равно определяется заглушкой (5.7, п. 2).

Почему `staticProxy` обязателен: `toga_android/widgets/webview.py` включает
`SUPPORTS_ON_WEBVIEW_LOAD` и `SUPPORTS_ON_NAVIGATION_STARTING` только если
в `build_gradle_extra_content` объявлен этот прокси. Без него не сработает
`_on_webview_load`, а значит не запустится ни JS-мост, ни bootstrap.

`androidx.webkit:webkit` нужен для `WebViewAssetLoader` (контент > 2 МБ).
Сейчас основной UI ≈ 400 КБ, загрузочный экран ≈ 1.2 МБ — оба под лимитом,
поэтому библиотека пока не используется. Оставляем как запас: она входит
в `build_gradle_dependencies` и не мешает MVP.

`sources` перечисляет каждый модуль поимённо: Briefcase копирует элемент
по его имени в `app/`, поэтому `cfg` попадёт в `app/cfg`, а `assets` —
в `app/assets`.

**Что из `cfg/` попадёт в APK.** В git лежат только
`cfg/routing/RU-auto-routing.json` и `cfg/providers/*.json`
(`app-config.json` и `x-ray_conf.json` в `.gitignore`). Значит в APK
уедут встроенный пресет маршрутизации и **пользовательские провайдеры
из репозитория** — `cfg/providers/avava-BПN.json`, `avava-vpn.json`.
Это подписки конкретного пользователя, их в публичной сборке быть не должно.

Правка: в `sources` вместо `"cfg"` перечислить только нужное:

```toml
sources = [
    ...,
    "cfg/routing/RU-auto-routing.json",
]
```

`app_paths.routing_dir()` на Android указывает в `config_dir()/routing`,
поэтому встроенный пресет нужно скопировать туда при первом запуске.
`_swap_to_main_ui` (5.4) добавляет шаг:

```python
seed = app_paths.APP_DIR / "cfg" / "routing" / "RU-auto-routing.json"
target = app_paths.routing_dir() / "RU-auto-routing.json"
if seed.exists() and not target.exists():
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(seed, target)
```

На десктопе этот шаг не нужен: `routing_dir()` там указывает прямо
в `APP_DIR/cfg/routing`.

### 5.3 Точка входа `obxod_box.py`

Briefcase запускает модуль с именем `module_name` (нормализованное
`obxod-box` → `obxod_box`) и сам вызывает `main().main_loop()`. Поэтому
модуль не должен создавать `App` на импорте — иначе приложение создастся
дважды. Новый файл в корне:

```python
"""Точка входа для Briefcase (Android)."""
from main import main as _main


def main():
    return _main()
```

### 5.4 Трансмутация окна вместо второго окна

`toga_android/window.py`: `if len(app.interface.windows) > 1: raise RuntimeError`.
Значит `LoadingWindow` на Android создать нельзя.

`MainWindow.__init__(..., show_loading: bool = False)`:

- В `__init__` **безусловно** инициализируются оба поля, иначе при
  `show_loading=False` `_on_webview_load` упадёт на `AttributeError`:

  ```python
  self._loading_phase = show_loading
  self._core_error: str | None = None
  ```

- `show_loading=True` → `self.webview.set_content("about:blank", build_loading_html(app_paths.assets_dir()))`
  вместо `self._render_html()`.
- `_on_webview_load` — точный порядок:

```python
def _on_webview_load(self, widget, **kwargs):
    try:
        self._main_loop = asyncio.get_running_loop()
        self.xray_manager.bind_loop(self._main_loop)
    except RuntimeError:
        self._main_loop = None

    self._js_bridge_reset()

    if self._loading_phase:
        # Загрузочный экран: мост и bootstrap ещё не нужны.
        self._loading_phase = False
        asyncio.create_task(self._swap_to_main_ui())
        return

    self._install_web_message_handler()
    if not self._ready_notified:
        ...
```

- `_swap_to_main_ui()`:

```python
async def _swap_to_main_ui(self) -> None:
    try:
        await asyncio.to_thread(self._seed_builtin_routing)
        await asyncio.to_thread(self.xray_manager.ensure_geofiles)
    except Exception as e:
        logger.warning("geo-файлы не скачаны: %s", e)
    try:
        await asyncio.to_thread(self.xray_manager.ensure_xray_exe)
        self._core_error = None
    except Exception as e:
        self._core_error = str(e)
        logger.info("Ядро недоступно: %s", e)
    # set_content из колбэка загрузки — реентерабельный вызов в WebView.
    # Откладываем на следующий тик UI-потока (как в _handle_reload).
    self._ui_deferred(
        lambda: self.webview.set_content("about:blank", self._render_html())
    )

def _seed_builtin_routing(self) -> None:
    """Копирует встроенный пресет в data_dir при первом запуске (Android)."""
    seed = app_paths.APP_DIR / "cfg" / "routing" / "RU-auto-routing.json"
    target = app_paths.routing_dir() / "RU-auto-routing.json"
    if seed.exists() and not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed, target)
```

`_core_error` показывается в `_handle_toggle_connection` **первой** проверкой,
до `_get_active_record()` — иначе пользователь без конфига увидит
«Сначала выберите конфиг» вместо «ядро не встроено»:

```python
if self._core_error:
    await self._push_xray_status("error", self._core_error)
    return
```

Это даёт ровно тот UX, который нужен: пользователь видит «Ядро Xray
не встроено в эту сборку Android» на кубе, а не стектрейс.

`build_loading_html(assets_dir: Path)` — вынести из `LoadingWindow` в
модуль-функцию (тот же HTML, что сейчас строится в `loading_window.py`),
чтобы не дублировать разметку. `assets_dir` — обязательный параметр:
внутри используется `assets_dir / "startup-animation500x500.svg"`.
Вызов: `build_loading_html(app_paths.assets_dir())`.

`App.startup`:

```python
if is_mobile():
    self._start_main_window(show_loading=True)
    return
```

`_start_main_window` получает параметр `show_loading` и передаёт его
в `MainWindow`.

`App.on_main_window_ready` на Android: `wrapper.window.show()` — no-op,
безопасно. `_finish_loading` выходит сразу: `self.loading_window is None`.

**Почему `_on_webview_load` вообще сработает.** `toga_android` включает
`SUPPORTS_ON_WEBVIEW_LOAD` только при наличии `staticProxy` в
`build_gradle_extra_content` (см. 5.2). Без него обработчик молча
не подключается, и трансмутация не запустится — приложение останется
на загрузочном экране навсегда. Это единственная жёсткая зависимость
от конфигурации Briefcase.

**Почему не `LoadingWindow.run_download_stages`.** Он создаёт окно, а на
Android второе окно невозможно. Из всех его этапов на Android актуальны
только geo-файлы: Wintun — Windows-only, `.NET` — Windows-only,
установщик — Windows-only. Поэтому `_swap_to_main_ui` делает ровно два
шага (geo + проверка ядра) и перерисовывает окно.

**Выход из приложения.** На Android `window.close()` — no-op, поэтому
`_toga_on_close` может не вызваться. В MVP ядра нет, останавливать нечего.
Когда появится `VpnService`, остановка туннеля должна висеть на
`onDestroy` в Kotlin, а не на `prepare_for_exit`.

### 5.5 Честная деградация

`xray_manager.py`:

- `probe_core_version`: если `is_mobile()` — сразу `None` (не пытаться
  запускать процесс).
- `XrayManager.ensure_xray_exe`: если `is_mobile()` — `raise RuntimeError(
  "Ядро Xray не встроено в эту сборку Android")`.
- `XrayManager.start`: `ensure_xray_exe` вызывается первым, поэтому ошибка
  всплывает до любых манипуляций с конфигом.

`main_window._handle_toggle_connection` уже ловит исключение и пушит
`_push_xray_status("error", str(e))` — пользователь видит текст ошибки
на кубе. Дополнительный код не нужен, кроме раннего выхода по
`_core_error` (см. 5.4).

`_push_settings`: добавить `"core_switch_supported": supports_core_switch()`.
`assets/main_ui.html` → `window.setSettings` (строка ~2681): после блока
`autostartSection` добавить

```js
const coreOff = cfg.core_switch_supported === false;
const coreSelect = document.getElementById('setCoreVersion');
if (coreSelect) {
  const row = coreSelect.closest('.settings-item');
  if (row) row.style.display = coreOff ? 'none' : '';
}
['coreWarning', 'coreResetBtn'].forEach(id => {
  const el = document.getElementById(id);
  if (el && coreOff) el.style.display = 'none';
});
```

Разметка (строки 1557–1564): `<select id="setCoreVersion">` лежит внутри
`<div class="settings-item">`, поэтому `closest('.settings-item')` скрывает
ровно строку выбора. `coreWarning` и `coreResetBtn` — соседние элементы,
их скрываем по id. Кнопка «Обновить geo-файлы» остаётся видимой: на Android
она нужна.

`window.setCoreInfo` (строка ~2741) перезаписывает `coreResetBtn.style.display`
по `info.explicit`, поэтому скрытие из `setSettings` может быть отменено.
Первой строкой функции:

```js
if (info.core_switch_supported === false) return;
```

и в payload `_push_core_info` на mobile добавить
`"core_switch_supported": False`.

`_push_core_info`: при `is_mobile()` отдавать `installed: None`,
`selected: None`, `supported: []`, `releases: []`,
`core_switch_supported: False` — UI покажет «—» в поле «Версия ядра»
и не нарисует пустой список.

`_push_core_info` на не-Windows идёт через ту же очередь, что и
`_push_settings`, а не прямым `evaluate_javascript`:

```python
if sys.platform == "win32":
    await self._push_js_safe(...)
else:
    self._queue_js_state("core_info", payload)
```

и в `_poll_js_message_queue` добавить ветку:

```python
if "core_info" in pending:
    inject_parts.append(
        "try{if(window.setCoreInfo)window.setCoreInfo("
        + json.dumps(pending["core_info"], ensure_ascii=True)
        + ");}catch(e){console.error('setCoreInfo',e);}"
    )
```

### 5.6 Что НЕ делается в этой итерации

- `jniLibs` с ядром, `VpnService`, Kotlin-исходники, `tun2socks`
  (см. раздел 6.2 — схема готова, реализация следующая).
- Подпись release-ключом.
- Автообновление APK (в `auto_update.get_platform_asset_name()` остаётся
  `None` → UI пишет «нет установщика для вашей платформы»).

### 5.7 Платформенные заглушки, без которых Android ломается

Это не «улучшения», а места, где текущий код на Android ведёт себя
неправильно. Каждое проверено по исходникам.

**1. `main_window._toga_on_close` — приложение «зависает» в скрытом
состоянии.** Сейчас: `request_hide_to_tray()` → `_hide_to_tray()`.
На Android `native.Hide`/`native.Visible` отсутствуют, но
`self.window.hide()` — no-op, который не бросает исключение, поэтому
`hidden = True` и `_is_hidden_to_tray` остаётся `True`. Все JS-пушы
(`_push_js_safe`, `_schedule_js`, `_poll_js_message_queue`) начинают
молча выходить, UI замирает.

Правка: в начале `_toga_on_close`:

```python
if is_mobile():
    self.prepare_for_exit()
    self.app.exit()
    return True
```

**2. `network_watcher._probe_network` — на Android всегда «сети нет».**
`sys.platform.startswith("linux")` истинно, `ip route` отсутствует,
`_probe_psutil_physical` возвращает `is_up=True`, но ветка
`if sys.platform.startswith("linux"): return NetworkState(..., is_up=False)`
гасит результат. Итог: watcher шлёт `DOWN`, Xray останавливается,
автоподключение не срабатывает никогда.

Правка: в `_probe_network` первой строкой

```python
if is_mobile():
    return NetworkState(iface="android", is_up=True)
```

и в `_probe_physical_default` — тот же ранний выход. Реальная проверка
сети на Android появится вместе с `VpnService` (через `ConnectivityManager`).

**3. `ui_watchdog` — на Android бесполезен и опасен.** Сторож поднимает
поток и в случае «зависания» делает `os._exit(0)`. На Android UI-поток —
это главный поток Chaquopy, а `os._exit` убивает процесс без
`onDestroy`, оставляя `VpnService` (в будущем) в подвешенном состоянии.

Правка: `App._start_watchdog` — `if is_mobile(): return`.

На Linux сторож нужен, но писать в `APP_DIR/logs` нельзя (в `/usr/lib`
каталог read-only). `UIWatchdog.__init__` получает необязательный
`logs_dir`:

```python
def __init__(self, app_dir, logs_dir=None, ...):
    self._app_dir = Path(app_dir)
    self._logs_dir = Path(logs_dir) if logs_dir else self._app_dir / "logs"
```

`_dump_stacks` пишет в `self._logs_dir / "ui-hang.log"`. В `main.py`:

```python
self._watchdog = UIWatchdog(
    _APP_DIR, logs_dir=app_paths.logs_dir(), on_restart=self._watchdog_restart
)
```

**4. `single_instance` — на Linux нет защиты от второго экземпляра.**
`acquire()` возвращает `True` для всего, что не `win32`. Два процесса
подерутся за `instance.json` и за порт supervisor'а.

Правка: Linux-ветка на `fcntl.flock` по фиксированному пути
`/tmp/obxod-box.lock` (режим `0o666`):

```python
_lock_fd: int | None = None

def acquire(retries: int = 0, delay: float = 0.2) -> bool:
    global _lock_fd
    if sys.platform == "win32":
        ...  # как сейчас
    if is_mobile():
        return True          # Android: один процесс на приложение
    import fcntl
    for attempt in range(retries + 1):
        old = os.umask(0)
        try:
            fd = os.open("/tmp/obxod-box.lock", os.O_CREAT | os.O_RDWR, 0o666)
        finally:
            os.umask(old)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            if attempt < retries:
                time.sleep(delay)
                continue
            return False
        _lock_fd = fd
        return True
    return False

def release() -> None:
    global _lock_fd
    if _lock_fd is not None:
        try:
            os.close(_lock_fd)
        except OSError:
            pass
        _lock_fd = None
```

`os.umask(0)` вокруг `os.open` обязателен: без него umask превратит `0o666`
в `0o644`, и если файл первым создал root, пользовательский процесс не
откроет его на запись. `os.fchmod` не подходит — на чужом файле вернёт
`EPERM`. `global _lock_fd` обязателен, иначе fd закроется по GC и лок
снимется сразу.

Почему фиксированный путь, а не `$XDG_RUNTIME_DIR`: приложение может
работать и от пользователя, и от root (после `pkexec`). Если путь зависит
от uid, два процесса с разными uid возьмут разные файлы и оба станут
«единственным экземпляром». Режим `0o666` нужен, чтобы root-процесс
не заблокировал файл для пользовательского.

`release()` закрывает fd. `pid_alive`/`terminate_pid` уже имеют
POSIX-ветки (`os.kill`), их не трогаем.

**5. `network_diagnostics.run_diagnostics` — на Android нечего проверять.**
Функция целиком построена на Windows-командах (`Get-NetAdapter`,
`Get-NetTCPConnection`, службы Radmin). На Android она вернёт пустой
отчёт, но потратит время на таймауты PowerShell.

Правка: в начале `run_diagnostics`:

```python
if is_mobile():
    return DiagnosticReport(
        ok=True,
        mode="mobile",
        issues=[],
        summary="Диагностика недоступна на этой платформе",
    )
```

`ok` и `mode` — обязательные поля `DiagnosticReport`, без них `TypeError`.

На Linux оставляем как есть (функция уже проверяет `sys.platform`).

**6. `autostart` — на Linux не работает.** `_supported()` возвращает
`False` для всего, кроме Windows, поэтому галочка автозапуска просто
скрыта (`autostart_supported = sys.platform == "win32"`).

Правка: Linux-ветка через XDG autostart —
`~/.config/autostart/obxod-box.desktop`:

```
[Desktop Entry]
Type=Application
Name=Obxod-BOX
Exec=<APP_DIR>/start.sh --tray
X-GNOME-Autostart-enabled=true
```

`Exec` — абсолютный путь к `start.sh` из `app_paths.APP_DIR`, а не
`/usr/bin/obxod-box`: для tar.gz-установки такого пути нет.

`_supported()` → `sys.platform == "win32" or get_platform() == Platform.LINUX`
(нужен импорт `from platform_info import Platform, get_platform`).
`is_enabled()` → проверка существования файла.
`enable()`/`disable()`/`sync()` — запись/удаление файла.
`command_line()` остаётся Windows-only; для Linux отдельная функция
`_linux_desktop_entry(background)`.
`_push_settings`: `autostart_supported` → `supports_autostart()`
(новая функция в `platform_info`).

`_bootstrap` в `main_window.py` синхронизирует галочку только на Windows
(`if sys.platform == "win32"`). Заменить на `if supports_autostart():`,
иначе на Linux галочка не будет сверяться с реальным состоянием файла.

**7. `auto_update` — на Linux нет установщика.** Уже корректно:
`get_platform_asset_name()` возвращает `None` для не-Windows, UI пишет
«нет установщика для вашей платформы». Правок не требуется.

**8. `platform_tray` — на Android уже `NoOpTray`.** Правок не требуется.

**9. `_handle_open_url` — на Android ссылка не откроется.**
Сейчас `webbrowser.open(url)`; на Android модуль `webbrowser` не находит
браузер и молча ничего не делает. Правка:

```python
async def _handle_open_url(self, url) -> None:
    ...
    if is_mobile():
        self.app.open_in_browser(url)
        return
    await asyncio.to_thread(webbrowser.open, url)
```

`toga.App.open_in_browser` на Android уходит в `Intent.ACTION_VIEW`.

**10. `on_navigation_starting` на Android — проверено, работает.**
`toga_android` вызывает `shouldOverrideUrlLoading` и возвращает
`not allow`, то есть `True` из нашего обработчика = «разрешить переход».
`set_content` использует `loadData`, навигация при этом не возникает,
поэтому обработчик не мешает загрузке UI. Правок не требуется.

---

## 6. Ядро: две стула

| | Desktop (Win/Linux/macOS) | Android (MVP) | Android (следующая итерация) |
|---|---|---|---|
| Механизм | supervisor + `bin/xray` | нет | `exec` из `nativeLibraryDir` |
| Версия | переключаемая, `bin/cores/` | — | переключаемая, набор `.so` в APK |
| UI выбора версии | показан | скрыт | показан |
| `xray_version` в конфиге | источник истины | только чтение | источник истины |

### 6.1 Почему на Android нельзя просто `exec` из `bin/`

Android 10+ (API 29) запрещает исполнять файлы из каталогов, доступных
приложению на запись (`filesDir`, `cacheDir`, `dataDir`). Единственный
каталог с правом на исполнение — `nativeLibraryDir`
(`/data/app/<pkg>/lib/<abi>/`), и он доступен только на чтение.

### 6.2 Обход: `.so` в `jniLibs`

`nativeLibraryDir` наполняется из `jniLibs/<abi>/*.so` при установке APK.
Имя файла обязано начинаться с `lib` и заканчиваться на `.so`, но
содержимое не проверяется — это может быть обычный ELF-бинарник.
Так работает v2rayNG: `libv2ray.so` — это исполняемый файл.

Схема для следующей итерации:

1. В `packaging/android/jniLibs/arm64-v8a/` кладутся
   `libxray_<version_underscored>.so` — распакованные `xray` из
   `Xray-android-arm64-v8a.zip` нужных версий.
2. В `pyproject.toml` → `android.build_gradle_extra_content`:
   ```
   android {
       packagingOptions { jniLibs { useLegacyPackaging = true } }
   }
   ```
   Это выставляет `android:extractNativeLibs="true"` в манифесте.
   Без него `.so` остаются внутри APK и `exec` невозможен.
3. `XrayManager` на Android:
   - `bin_dir` → `Path(app._impl.native.getApplicationInfo().nativeLibraryDir)`;
   - `xray_binary_name()` → `libxray_<version>.so`;
   - `install_core(version)` → не копирует файл, а проверяет наличие
     `libxray_<version>.so` в `nativeLibraryDir` и пишет выбор в конфиг;
   - `prune_core_cache` → no-op (каталог read-only).
4. `net_utils._xray_release_asset()` → `Xray-android-arm64-v8a.zip` /
   `Xray-android-amd64.zip` по `platform.machine()`.
5. `download_xray_version` на Android не нужен: версии приходят с APK.
   Если выбранной версии в APK нет — `RuntimeError` с текстом
   «эта версия ядра не входит в сборку».

Ограничение: набор версий фиксируется при сборке APK. Добавить новую
версию без пересборки нельзя — это цена обхода W^X. В UI список версий
на Android строится из фактически присутствующих `.so`, а не из
`XRAY_RELEASES`.

### 6.3 MVP: ядра нет

В этой итерации `jniLibs` пустой, `ensure_xray_exe` бросает
`RuntimeError("Ядро Xray не встроено в эту сборку Android")`,
`core_switch_supported = False`, блок выбора версии скрыт.

---

## 7. CI

`.github/workflows/build-release.yml` перестраивается:

```
jobs:
  version      (ubuntu-latest)  → outputs: new_version
  windows      (windows-latest) → SFX + bundle zip
  linux-runtime(ubuntu-24.04)   → runtime-linux-x86_64.tar.gz
  linux-deb    (ubuntu-24.04)   → obxod-box_<v>_amd64.deb
  linux-arch   (archlinux:latest container) → obxod-box-<v>-1-x86_64.pkg.tar.zst
  linux-src    (ubuntu-latest)  → obxod-box-<v>-linux-src.tar.gz
  android      (ubuntu-latest)  → obxod-box-<v>-android.apk
  release      (ubuntu-latest)  → один GitHub Release
```

`version` job: логика bump'а переносится из текущей Windows-job без изменений
(merge-коммит → `y`/`z`, прямой коммит → `x`, `workflow_dispatch` → input).
Пишет версию через `scripts/set_version.py <v>` и отдаёт `new_version`.

`scripts/set_version.py`:

- заменяет строку `version = "..."` в секции `[tool.briefcase]`
  файла `pyproject.toml` (регэксп по строке, не полный парсинг TOML —
  чтобы не переформатировать файл);
- `version.py` не трогает — его пишет `mkbuild.ps1` в Windows-job.

Каждая build-job делает `checkout` + `python scripts/set_version.py <v>`
перед сборкой.

`android` job:

```
pip install briefcase==0.4.7
briefcase create android
briefcase build android
cp android/gradle/app/build/outputs/apk/debug/app-debug.apk \
   dist/obxod-box-<v>-android.apk
```

Перед `briefcase create` нужны JDK 17 и Android SDK:

```yaml
- uses: actions/setup-java@v4
  with:
    distribution: temurin
    java-version: '17'
- uses: android-actions/setup-android@v3
```

Briefcase 0.4.7 сам доставит нужные SDK-компоненты через `sdkmanager`.

`release` job: `needs: [windows, linux-deb, linux-arch, linux-src, android]`,
скачивает все артефакты, `softprops/action-gh-release@v2` с одним тегом.
`linux-deb` и `linux-arch` дополнительно `needs: linux-runtime` — они
забирают его артефакт.

`version` job пишет только `pyproject.toml`; `version.py` пишет
`mkbuild.ps1` (он уже это делает). Иначе два процесса перезаписывают
один файл.

---

## 8. Точки правок

| Файл | Символ / место | Что делаем |
|---|---|---|
| `app_paths.py` | новый модуль | пути код/данные, `bind`, `fix_owner` |
| `config.py` | `Config.__init__`, `save` | путь из `app_paths`, `fix_owner` |
| `xray_manager.py` | `XrayManager.__init__` | `cfg_path`/`logs_dir`/`bin_dir`/`geo_dir` из `app_paths` |
| `xray_manager.py` | `_build_runtime_config` | `routing_dir` из `app_paths` |
| `xray_manager.py` | `probe_core_version` | `is_mobile()` → `None` |
| `xray_manager.py` | `ensure_xray_exe` | `is_mobile()` → `RuntimeError` |
| `main_window.py` | `_routing_dir`, `_providers_dir` | `app_paths` |
| `main_window.py` | `_load_ui_html`, `_install_tray` | `app_paths.assets_dir()` |
| `main_window.py` | `__init__` | параметр `show_loading`, `_loading_phase`, `_core_error` |
| `main_window.py` | `_on_webview_load` | ветка `_loading_phase` → `_swap_to_main_ui` |
| `main_window.py` | новый `_swap_to_main_ui` | geo + проверка ядра + `set_content` |
| `main_window.py` | новый `_seed_builtin_routing` | копия `RU-auto-routing.json` в `data_dir` |
| `main_window.py` | `_handle_toggle_connection` | ранний выход при `_core_error` |
| `main_window.py` | `_push_settings` | `core_switch_supported`, `autostart_supported` через `platform_info` |
| `main_window.py` | `_push_core_info` | пустой payload на mobile, через `_queue_js_state` |
| `main_window.py` | `_poll_js_message_queue` | ветка `core_info` |
| `main_window.py` | `_handle_open_url` | `is_mobile()` → `app.open_in_browser` |
| `main_window.py` | `_bootstrap` | `supports_autostart()` вместо `sys.platform == "win32"` |
| `main_window.py` | импорты | `shutil`, `app_paths`, `is_mobile`, `supports_autostart` |
| `main_window.py` | `_toga_on_close` | `is_mobile()` → `prepare_for_exit` + `app.exit()` |
| `main.py` | импорт-тайм логирование | только `StreamHandler` |
| `main.py` | `App.startup` | `app_paths.bind`, `_setup_file_logging` |
| `main.py` | `App.startup` | ветка `is_mobile()` → `_start_main_window(show_loading=True)` |
| `main.py` | `_start_main_window` | параметр `show_loading` |
| `main.py` | `_can_start_in_tray` | `app_paths.bin_dir()/geo_dir()` |
| `main.py` | `_start_instance_server` | `is_mobile()` → `return` |
| `main.py` | `_start_watchdog` | `is_mobile()` → `return`; `logs_dir=app_paths.logs_dir()` |
| `main.py` | `main()` | Linux: `_ensure_admin()` до `single_instance.acquire` |
| `main.py` | `_ensure_admin` | ветка Linux (`pkexec`) |
| `loading_window.py` | `run_download_stages` | `app_paths.bin_dir/geo_dir` |
| `loading_window.py` | `_check_update_stage` | `app_paths.APP_DIR` |
| `loading_window.py` | новый `build_loading_html(assets_dir)` | вынести HTML из класса |
| `ui_watchdog.py` | `__init__`, `_dump_stacks` | параметр `logs_dir` |
| `net_utils.py` | `relaunch_as_admin` | ветка Linux (`pkexec` + DISPLAY/XAUTHORITY) |
| `net_utils.py` | импорты | `app_paths` |
| `network_watcher.py` | `_probe_network`, `_probe_physical_default` | `is_mobile()` → `is_up=True` |
| `network_diagnostics.py` | `run_diagnostics` | `is_mobile()` → пустой отчёт |
| `single_instance.py` | `_instance_file` | `is_mobile()` → `app_paths.data_dir()` |
| `single_instance.py` | `acquire`, `release` | Linux: `fcntl.flock` |
| `auto_update.py` | `get_downloads_folder` | `is_mobile()` → `app_paths.data_dir()/downloads` |
| `autostart.py` | `_supported`, `is_enabled`, `enable`, `disable`, `sync` | Linux: XDG autostart |
| `autostart.py` | импорты | `from platform_info import Platform, get_platform` |
| `platform_info.py` | `get_platform` | `sys.platform == "android"` первой строкой, затем `getandroidapilevel` |
| `platform_info.py` | новые `supports_core_switch`, `supports_autostart`, `tun_backend` | — |
| `start.sh` | `sync_requirements`, логи | маркер `.packaged`, XDG-логи |
| `pyproject.toml` | новые секции | `[tool.briefcase]`, `[tool.briefcase.app.obxod-box]`, `.android` |
| `pyproject.toml` | `sources` | только `cfg/routing/RU-auto-routing.json`, без `cfg/providers/` |
| `obxod_box.py` | новый файл | точка входа Briefcase |
| `assets/main_ui.html` | `window.setSettings` (~2681) | скрыть строку `setCoreVersion` и `coreResetBtn` при `core_switch_supported=false` |
| `scripts/set_version.py` | новый файл | версия в `version.py` + `pyproject.toml` |
| `packaging/linux/debian/DEBIAN/control` | новый файл | метаданные `.deb` |
| `packaging/linux/org.obxod.box.policy` | новый файл | polkit |
| `packaging/linux/obxod-box.desktop` | новый файл | ярлык |
| `packaging/arch/PKGBUILD` | новый файл | Arch-пакет |
| `.github/workflows/build-release.yml` | целиком | 8 job'ов, один релиз |
| `tests/test_app_paths.py` | новый файл | Windows/Linux/Android пути |
| `tests/test_platform_info.py` | новый файл | детект Android (`get_platform.cache_clear()` в `setUp`) |
| `tests/test_set_version.py` | новый файл | запись версии в `pyproject.toml` |

---

## 9. Порядок реализации

1. `app_paths.py` + правки `config.py`, `xray_manager.py`, `main_window.py`,
   `main.py`, `loading_window.py`, `single_instance.py`, `auto_update.py`,
   `start.sh`. Проверка: на Windows пути не изменились (тест `test_app_paths`).
2. `platform_info.py`: детект Android, `supports_core_switch`,
   `supports_autostart`, `tun_backend`.
3. Платформенные заглушки (5.7): `_toga_on_close`, `network_watcher`,
   `ui_watchdog`, `single_instance` (Linux flock), `network_diagnostics`,
   `autostart` (XDG).
4. `net_utils.relaunch_as_admin` + `main._ensure_admin` + порядок в `main()`
   — Linux-ветка.
5. `build_loading_html(assets_dir)` + `MainWindow(show_loading)` + `_swap_to_main_ui`
   + ветка `is_mobile()` в `App.startup`.
6. Честная деградация ядра на Android (`probe_core_version`,
   `ensure_xray_exe`, `_push_core_info`, `_push_settings`, UI).
7. `pyproject.toml` + `obxod_box.py` + `scripts/set_version.py`.
8. `packaging/linux/*` (control, policy, desktop, PKGBUILD).
9. `.github/workflows/build-release.yml` — 8 job'ов.
10. Тесты, `ruff`, прогон `python -m unittest discover -s tests`.

---

## 10. Открытые вопросы

Нет.

## 10.1 Проверка на устройстве (adb)

Телефон подключён (`adb devices` → `00151155B004330`). После `briefcase build android`:

```bash
adb install -r android/gradle/app/build/outputs/apk/debug/app-debug.apk
adb shell am start -n org.obxod.obxod_box/.MainActivity
adb logcat -s python:V Obxod:V AndroidRuntime:E
```

Что проверяем в MVP:

1. Приложение стартует, загрузочный экран сменяется основным UI.
2. Настройки открываются, строка «Версия ядра» скрыта.
3. Клик по кубу даёт «Ядро Xray не встроено в эту сборку Android».
4. Импорт подписки работает (сеть есть).
5. Кнопка «Назад» не оставляет приложение в скрытом состоянии (5.7, п. 1).

`adb logcat` — единственный способ увидеть `PermissionError`/`ImportError`
на старте: файловый лог на Android пишется в `app.paths.logs`, но до
`app_paths.bind()` его нет.

---

## 11. Закрытые вопросы

1. **Когда просить root на Linux.** Решено: всегда при запуске, если прав
   ещё нет. Один запрос пароля за сессию, не зависит от текущего `mode`.
   Порядок в `main()` — см. 4.1.
2. **Arch и root в CI.** Решено: GitHub Actions позволяет создать
   пользователя внутри job'а (`useradd -m builder`), поэтому `makepkg`
   запускается от непривилегированного пользователя. Контейнеризация
   не нужна — достаточно `container: archlinux:latest` в job'е.
3. **Трансмутация окна на Android.** Решено: переиспользуем единственное
   окно, `set_content` дважды (загрузка → основной UI). Пара кадров
   недогруженных элементов допустима.
4. **Детект Android.** Решено: `sys.platform == "android"` первой строкой
   (подтверждено метаданными `toga`: `Requires-Dist: toga-android==0.5.7;
   sys_platform == "android"`), затем `hasattr(sys, "getandroidapilevel")`
   как страховка (функция объявлена в CPython `Python/sysmodule.c` под
   `#ifdef ANDROID_API_LEVEL`).
5. **Версия ядра на Android.** Решено: не статическая. В APK кладётся
   набор `.so` в `jniLibs`, запуск из `nativeLibraryDir` (обход W^X,
   как в v2rayNG). В MVP набор пуст — честная ошибка.
6. **Имя пакета Arch.** Решено: `obxod-box` — совпадает с `.deb`
   и с именем в `.desktop`.
7. **`author_email` в `pyproject.toml`.** Решено: `noreply@example.com`
   (заглушка, Briefcase требует непустое поле).
8. **`on_navigation_starting` на Android.** Решено: поддерживается.
   `toga_android/widgets/webview.py` выставляет
   `SUPPORTS_ON_NAVIGATION_STARTING = True` при наличии `staticProxy`
   (5.2), поэтому обработчик можно передавать без изменений.
9. **`androidx.webkit`.** Решено: оставляем в `build_gradle_dependencies`.
   Основной UI ≈ 400 КБ, загрузочный экран ≈ 1.2 МБ — оба под лимитом
   `set_content` (2 МБ), библиотека пока не используется, но не мешает.
   Мёртвые зависимости вычищаются после MVP.
10. **`psutil` на Android.** Решено: убрать из Android-зависимостей.
    `network_watcher` работает без него, C-расширение под Chaquopy
    может не собраться.
11. **База Linux-рантайма.** Решено: ubuntu-24.04. `toga-gtk==0.5.7`
    требует `pygobject>=3.55.1`, а PyGObject 3.56 собирается только против
    `girepository-2.0` (glib ≥ 2.80). На 22.04 glib 2.72 — сборка падает.
    Следствие: glibc 2.39, минимальные дистрибутивы — Ubuntu 24.04+,
    Debian 13+, Fedora 40+.
