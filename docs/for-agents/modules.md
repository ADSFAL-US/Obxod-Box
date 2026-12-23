# modules.md — ключевые Python-модули

## notification_design.py

Система настраиваемых дизайнов уведомления VPN.

- Дизайн — JSON с полями: `type`, `version`, `name`, `title` (шаблон с плейсхолдерами), `body`, `icon`, `show_pause`, `show_disconnect`, `stats`.
- Дизайны хранятся в `<config_dir>/ui/notification/notify-design-{name}.json`.
- Иконки: shield (по умолчанию), bolt, globe, lock, cube, rocket — с SVG-путями.
- Плейсхолдеры: `{config}`, `{state}`, `{speed}`, `{down}`, `{up}`, `{total}`, `{volume}`, плюс статистические (`{inbound_up}`, `{proxy_down}`, `{online_users}`, `{system}` и др.).
- `stats_for_templates()` анализирует плейсхолдеры в шаблоне и включает только нужные категории мониторинга Xray.
- API: `list_designs()`, `read_design(name)`, `save_design(name, design)`, `delete_design(name)`, `active_name(config)`, `active_design(config)`, `render(design, ...)`, `sample_preview(design)`, `ensure_default()`, `ICONS`.

## xray_stats.py

Каталог статистики Xray для мониторинга и уведомлений.

- `STATS_CATALOG` — категории: `state`, `speed`, `volume`, `inbound_up`, `inbound_down`, `proxy_up`, `proxy_down`, `outbound_up`, `outbound_down`, `user_up`, `user_down`, `online_users`, `system`.
- Каждая категория: `id`, `label`, `group`, `description`, `placeholders`.
- `DEFAULT_ENABLED` — `("state", "speed", "volume")`.
- API: `default_stats()`, `normalize_stats(src)`, `required_ids(title, body)`, `stats_for_templates(title, body)`, `enabled_ids(stats)`, `placeholders_for(stats)`.

## iface_io.py

Импорт/экспорт конфигов интерфейса через системный проводник.

- Desktop: Toga `OpenFileDialog` / `SaveFileDialog` (файлы `.json`).
- Android: `ACTION_OPEN_DOCUMENT` / `ACTION_CREATE_DOCUMENT` через `start_activity`.
- API: `pick_open_text(app, window, title)`, `pick_save_text(app, window, filename, text, title)`.

## xray_manager.py

Управление Xray-ядром.

- Сборка runtime-конфига Xray с API-инбаундом и StatsService.
- `query_traffic()` — трафик TUN-инбаунда (uplink/downlink в байтах).
- `query_stats(enabled)` — счётчики по включённым категориям мониторинга.
- `_run_statsquery(pattern)` — выполнение `xray api statsquery` с заданным паттерном.
- `_query_online_users()`, `_query_system_stats()` — дополнительные метрики.
- `_enabled_stats_ids()` — категории статистики из активного дизайна уведомления.

## net_utils.py

Сетевые утилиты.

- `ensure_stats_api(config, listen, socket_path, stats)` — добавляет API-инбаунд и StatsService в конфиг Xray, настраивает `policy.system` с селективными счётчиками.
- Проверка портов, версии ядра, сетевые утилиты.

## debug_server.py

Локальный HTTP debug-сервер для MCP-агентов.

- Эндпоинты: `/health`, `/status`, `/stats`, `/logs`, `/ui/state`, `/ui/eval`, `/ui/call`, `/action`, `/settings`, `/files/*`, `/routing/*`, `/runtime-config`, `/geo/categories`, `/connect`, `/disconnect`, `/restart_core`, `/update_geofiles`, `/probe`, `/ui/refresh`, `/notification/*`, `/iface/*`, `/access/*`, `/log`.
- Аутентификация в стиле adb: запрос доступа → подтверждение пользователем → токен.

## scripts/debug_mcp.py

MCP-сервер для отладки Obxod-BOX.

- Инструменты: `obxod_health`, `obxod_request_access`, `obxod_status`, `obxod_stats`, `obxod_logs`, `obxod_ui_state`, `obxod_ui_eval`, `obxod_ui_call`, `obxod_action`, `obxod_set_setting`, `obxod_settings`, `obxod_files_list`, `obxod_file_read`, `obxod_file_write`, `obxod_file_delete`, `obxod_routing_list`, `obxod_routing_activate`, `obxod_routing_validate`, `obxod_routing_decide`, `obxod_runtime_config`, `obxod_geo_categories`, `obxod_connect`, `obxod_disconnect`, `obxod_restart_core`, `obxod_update_geofiles`, `obxod_probe`, `obxod_refresh_ui`, `obxod_notification_list`, `obxod_notification_get`, `obxod_notification_save`, `obxod_notification_delete`, `obxod_notification_select`, `obxod_notification_export`, `obxod_notification_import`, `obxod_notification_preview`, `obxod_notification_stats`, `obxod_iface_import`, `obxod_iface_export`, `obxod_grants`, `obxod_revoke`, `obxod_log`.

## main_window.py

Главное окно приложения.

- Состояние VPN, обработка сообщений из WebView (actions), интеграция с debug-сервером.
- Обработка действий: `notification_design_save`, `notification_design_delete`, `notification_design_select`, `iface_import`, `iface_export`.
- Рендер уведомления VPN через `notification_design.render` с актуальными статами Xray.
- `FLAG_SECURE` включается только для окна подтверждения MCP и вкладки прокси.

## android_vpn.py

Android-специфичный код VPN.

- `update_notification(title, up, down, speed_up, speed_down, *, content, subtext, body, icon, show_pause, show_disconnect, stats)` — обновление уведомления с расширенными полями.
- TUN-интерфейс, пауза, отключение, состояние подключения.

## packaging/android/java/.../ObxodVpnService.java

Android-сервис VPN.

- Читает EXTRA-поля из интента: `EXTRA_CONTENT`, `EXTRA_SUBTEXT`, `EXTRA_BODY`, `EXTRA_ICON`, `EXTRA_SHOW_PAUSE`, `EXTRA_SHOW_DISCONNECT`, `EXTRA_STATS`.
- Рендерит уведомление через шаблон дизайна вместо автоматической вставки состояния/скорости.
- Поддерживает иконки: bolt, globe, lock, cube, rocket, shield.
