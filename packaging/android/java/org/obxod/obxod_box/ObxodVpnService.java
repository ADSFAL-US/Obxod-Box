package org.obxod.obxod_box;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Intent;
import android.net.VpnService;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelFileDescriptor;
import android.util.Log;

import org.beeware.android.MainActivity;

/**
 * TUN-интерфейс для ядра Xray.
 *
 * Сервис только создаёт VPN-интерфейс и держит его файловый дескриптор:
 * адрес, маршруты и DNS задаёт VpnService, а пакеты читает и пишет Xray
 * (tun-инбаунд, fd передаётся через XRAY_TUN_FD). Само приложение из VPN
 * исключено, поэтому outbound-сокеты ядра идут напрямую.
 */
public class ObxodVpnService extends VpnService {
    private static final String TAG = "ObxodVpnService";

    public static final String ACTION_START = "org.obxod.obxod_box.vpn.START";
    public static final String ACTION_STOP = "org.obxod.obxod_box.vpn.STOP";
    public static final String ACTION_PAUSE = "org.obxod.obxod_box.vpn.PAUSE";
    public static final String ACTION_RESUME = "org.obxod.obxod_box.vpn.RESUME";
    public static final String ACTION_UPDATE = "org.obxod.obxod_box.vpn.UPDATE";
    public static final String ACTION_REPOST = "org.obxod.obxod_box.vpn.REPOST";
    /** Python закрыл ядро — можно снимать TUN, сервис остаётся жить. */
    public static final String ACTION_RELEASE_TUN = "org.obxod.obxod_box.vpn.RELEASE_TUN";
    /** Текст состояния в уведомлении («Переподключение...» и т.п.). */
    public static final String ACTION_STATE = "org.obxod.obxod_box.vpn.STATE";

    public static final String EXTRA_TITLE = "title";
    public static final String EXTRA_UP = "up";
    public static final String EXTRA_DOWN = "down";
    public static final String EXTRA_PAUSED = "paused";
    public static final String EXTRA_STATE = "state";
    public static final String EXTRA_SPEED_UP = "speedUp";
    public static final String EXTRA_SPEED_DOWN = "speedDown";
    public static final String EXTRA_CONTENT = "content";
    public static final String EXTRA_SUBTEXT = "subtext";
    public static final String EXTRA_BODY = "body";
    public static final String EXTRA_ICON = "icon";
    public static final String EXTRA_SHOW_PAUSE = "showPause";
    public static final String EXTRA_SHOW_DISCONNECT = "showDisconnect";
    public static final String EXTRA_STATS = "stats";

    private static final String CHANNEL_ID = "obxod-vpn";
    private static final int NOTIFICATION_ID = 0x0B0D;

    private static final String ADDRESS = "10.10.10.2";
    private static final int PREFIX = 30;
    private static final String DNS_V4 = "1.1.1.1";
    private static final String DNS_V4_ALT = "8.8.8.8";
    private static final int MTU = 1500;

    private static ObxodVpnService instance;

    private ParcelFileDescriptor tunFd;
    private String title = "Obxod-BOX";
    private long up = 0;
    private long down = 0;
    private long speedUp = 0;
    private long speedDown = 0;
    private String customContent = "";
    private String customSubtext = "";
    private String customBody = "";
    private String iconId = "shield";
    private boolean showPause = true;
    private boolean showDisconnect = true;
    private String statsMask = "state,speed,volume";
    private boolean paused = false;
    /** Время (мс) последнего запроса паузы; 0 — пауза не запрошена. */
    private long pauseRequestedAt = 0;
    /** Время (мс) последнего запроса «продолжить»; 0 — не запрошено. */
    private long resumeRequestedAt = 0;
    /** Время (мс) последнего запроса «отключить» из уведомления; 0 — не запрошено.
     *  Статическое: переживает stopSelf(), чтобы Python успел погасить ядро. */
    private static long stopRequestedAt = 0;
    /** Доп. текст состояния («Переподключение...»), пусто — обычный. */
    private String stateText = "";
    /** pid ядра Xray, чтобы клиент мог «усыновить» его после перезапуска. */
    private int corePid = 0;
    private boolean foregroundStarted = false;
    /** Сторож TUN: снимает интерфейс, если ядро умерло или не стартовало. */
    private final Handler watchdogHandler = new Handler(Looper.getMainLooper());
    private int tunWithoutCoreTicks = 0;
    private static final int WATCHDOG_INTERVAL_MS = 2000;
    private static final int TUN_WITHOUT_CORE_LIMIT = 10;

    /** fd активного TUN или -1, если интерфейс ещё не создан. */
    public static int getTunFd() {
        ObxodVpnService service = instance;
        if (service == null || service.tunFd == null) {
            return -1;
        }
        return service.tunFd.getFd();
    }

    public static boolean isEstablished() {
        return getTunFd() >= 0;
    }

    /** Сервис жив (даже если TUN уже снят). */
    public static boolean isAlive() {
        return instance != null;
    }

    /**
     * Полное отключение из Python (тот же процесс).
     *
     * stopService() не уничтожает сервис, пока его держит система как
     * VpnService, поэтому закрываем TUN и зовём stopSelf() напрямую.
     */
    public static void shutdown() {
        ObxodVpnService service = instance;
        if (service == null) {
            return;
        }
        service.stopRequestedAt = System.currentTimeMillis();
        service.paused = false;
        service.pauseRequestedAt = 0;
        service.resumeRequestedAt = 0;
        service.stateText = "";
        service.closeTun();
        service.foregroundStarted = false;
        service.stopForeground(STOP_FOREGROUND_REMOVE);
        service.stopSelf();
    }

    public static boolean isPaused() {
        ObxodVpnService service = instance;
        return service != null && service.paused;
    }

    /** Когда пользователь последний раз жал «Пауза» (0 — не жал). */
    public static long getPauseRequestedAt() {
        ObxodVpnService service = instance;
        return service == null ? 0 : service.pauseRequestedAt;
    }

    /** Когда пользователь последний раз жал «Продолжить» (0 — не жал). */
    public static long getResumeRequestedAt() {
        ObxodVpnService service = instance;
        return service == null ? 0 : service.resumeRequestedAt;
    }

    /** Когда пользователь последний раз жал «Отключить» (0 — не жал). */
    public static long getStopRequestedAt() {
        return stopRequestedAt;
    }

    /** pid ядра, запущенного клиентом (0 — не запущено). */
    public static int getCorePid() {
        ObxodVpnService service = instance;
        return service == null ? 0 : service.corePid;
    }

    public static void setCorePid(int pid) {
        ObxodVpnService service = instance;
        if (service != null) {
            service.corePid = pid;
        }
    }

    /** FLAG_SECURE: окно нельзя снять скриншотом/записью экрана. */
    public static void setSecure(final boolean secure) {
        try {
            final android.app.Activity activity =
                    org.beeware.android.MainActivity.singletonThis;
            if (activity == null) {
                return;
            }
            activity.runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    try {
                        if (secure) {
                            activity.getWindow().addFlags(
                                    android.view.WindowManager.LayoutParams.FLAG_SECURE);
                        } else {
                            activity.getWindow().clearFlags(
                                    android.view.WindowManager.LayoutParams.FLAG_SECURE);
                        }
                    } catch (Exception e) {
                        Log.w(TAG, "setSecure ui: " + e);
                    }
                }
            });
        } catch (Exception e) {
            Log.w(TAG, "setSecure: " + e);
        }
    }

    /** Экран включён и разблокирован (true на десктопе). */
    public static boolean isScreenInteractive() {
        try {
            android.app.Activity activity =
                    org.beeware.android.MainActivity.singletonThis;
            if (activity == null) {
                return false;
            }
            android.os.PowerManager pm = (android.os.PowerManager)
                    activity.getSystemService(android.content.Context.POWER_SERVICE);
            if (pm == null) {
                return true;
            }
            return pm.isInteractive();
        } catch (Exception e) {
            Log.w(TAG, "isScreenInteractive: " + e);
            return true;
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        instance = this;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null) {
            // Система перезапустила сервис (START_STICKY) без команды:
            // fd TUN потерян, ядра нет. Поднимать интерфейс без читателя
            // нельзя — он заморозит все соединения устройства.
            Log.i(TAG, "рестарт сервиса без intent — снимаю TUN");
            closeTun();
            foregroundStarted = false;
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
            return START_NOT_STICKY;
        }
        String action = intent.getAction() != null ? intent.getAction() : ACTION_START;

        if (ACTION_STOP.equals(action)) {
            // Кнопка «Отключить» в уведомлении: это полное отключение, а не
            // пауза. Снимаем TUN, убираем уведомление и убиваем сервис.
            // stopRequestedAt статический — Python увидит его и погасит ядро.
            stopRequestedAt = System.currentTimeMillis();
            paused = false;
            pauseRequestedAt = 0;
            resumeRequestedAt = 0;
            stateText = "";
            closeTun();
            foregroundStarted = false;
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
            return START_NOT_STICKY;
        }

        if (ACTION_RELEASE_TUN.equals(action)) {
            // Ядро остановлено клиентом (пауза/стоп/переподключение):
            // TUN без читателя копит пакеты и «замораживает» соединения.
            closeTun();
            if (foregroundStarted) {
                startForegroundNotification();
            }
            return START_STICKY;
        }

        if (ACTION_STATE.equals(action)) {
            if (intent != null) {
                String text = intent.getStringExtra(EXTRA_STATE);
                stateText = text == null ? "" : text;
            }
            if (foregroundStarted) {
                startForegroundNotification();
            }
            return START_STICKY;
        }

        if (ACTION_UPDATE.equals(action) || ACTION_REPOST.equals(action)) {
            if (intent != null) {
                String newTitle = intent.getStringExtra(EXTRA_TITLE);
                if (newTitle != null) {
                    title = newTitle;
                }
                up = intent.getLongExtra(EXTRA_UP, up);
                down = intent.getLongExtra(EXTRA_DOWN, down);
                speedUp = intent.getLongExtra(EXTRA_SPEED_UP, speedUp);
                speedDown = intent.getLongExtra(EXTRA_SPEED_DOWN, speedDown);
                String newContent = intent.getStringExtra(EXTRA_CONTENT);
                if (newContent != null) {
                    customContent = newContent;
                }
                String newSubtext = intent.getStringExtra(EXTRA_SUBTEXT);
                if (newSubtext != null) {
                    customSubtext = newSubtext;
                }
                String newBody = intent.getStringExtra(EXTRA_BODY);
                if (newBody != null) {
                    customBody = newBody;
                }
                String newIcon = intent.getStringExtra(EXTRA_ICON);
                if (newIcon != null && !newIcon.isEmpty()) {
                    iconId = newIcon;
                }
                if (intent.hasExtra(EXTRA_SHOW_PAUSE)) {
                    showPause = intent.getIntExtra(EXTRA_SHOW_PAUSE, 1) != 0;
                }
                if (intent.hasExtra(EXTRA_SHOW_DISCONNECT)) {
                    showDisconnect = intent.getIntExtra(EXTRA_SHOW_DISCONNECT, 1) != 0;
                }
                String newStats = intent.getStringExtra(EXTRA_STATS);
                if (newStats != null) {
                    statsMask = newStats;
                }
            }
            if (foregroundStarted) {
                startForegroundNotification();
            }
            return START_STICKY;
        }

        if (ACTION_PAUSE.equals(action)) {
            paused = true;
            pauseRequestedAt = System.currentTimeMillis();
            resumeRequestedAt = 0;
            stateText = "";
            // Пауза = снять интерфейс. Иначе пакеты продолжают уходить в
            // мёртвый TUN и все соединения приложения зависают.
            closeTun();
            startForegroundNotification();
            return START_STICKY;
        }

        if (ACTION_RESUME.equals(action)) {
            paused = false;
            pauseRequestedAt = 0;
            resumeRequestedAt = System.currentTimeMillis();
            stateText = "";
            startForegroundNotification();
            return START_STICKY;
        }

        if (tunFd == null) {
            try {
                tunFd = establish();
            } catch (Exception e) {
                Log.e(TAG, "не удалось создать TUN", e);
                stopSelf();
                return START_NOT_STICKY;
            }
            if (tunFd == null) {
                Log.e(TAG, "establish() вернул null — VPN не разрешён или занят");
                stopSelf();
                return START_NOT_STICKY;
            }
        }
        // Новый старт всегда снимает паузу: флаг мог остаться от прошлой сессии.
        paused = false;
        pauseRequestedAt = 0;
        resumeRequestedAt = 0;
        stopRequestedAt = 0;
        stateText = "";
        Log.i(TAG, "TUN готов, fd=" + tunFd.getFd());
        // Уведомление показываем после TUN: startForeground на некоторых
        // устройствах задерживается на секунды, а fd нужен ядру сразу.
        startForegroundNotification();
        tunWithoutCoreTicks = 0;
        scheduleWatchdog();
        return START_STICKY;
    }

    private void scheduleWatchdog() {
        watchdogHandler.removeCallbacksAndMessages(null);
        watchdogHandler.postDelayed(new Runnable() {
            @Override
            public void run() {
                checkTunHealth();
            }
        }, WATCHDOG_INTERVAL_MS);
    }

    private void checkTunHealth() {
        if (tunFd == null) {
            return;
        }
        if (corePid <= 0) {
            tunWithoutCoreTicks++;
            if (tunWithoutCoreTicks >= TUN_WITHOUT_CORE_LIMIT) {
                Log.w(TAG, "TUN без ядра дольше лимита — снимаю интерфейс");
                closeTun();
                if (foregroundStarted) {
                    startForegroundNotification();
                }
                return;
            }
        } else {
            tunWithoutCoreTicks = 0;
            if (!new java.io.File("/proc/" + corePid).exists()) {
                Log.w(TAG, "ядро pid=" + corePid + " умерло — снимаю TUN");
                corePid = 0;
                closeTun();
                if (foregroundStarted) {
                    startForegroundNotification();
                }
                return;
            }
        }
        scheduleWatchdog();
    }

    private ParcelFileDescriptor establish() {
        Builder builder = new Builder();
        builder.setSession("Obxod-BOX");
        builder.setMtu(MTU);
        builder.addAddress(ADDRESS, PREFIX);
        builder.addRoute("0.0.0.0", 0);
        builder.addRoute("::", 0);
        builder.addDnsServer(DNS_V4);
        builder.addDnsServer(DNS_V4_ALT);
        builder.setBlocking(false);
        // Ядро и сам UI не должны попадать в собственный туннель.
        try {
            builder.addDisallowedApplication(getPackageName());
        } catch (Exception e) {
            Log.w(TAG, "addDisallowedApplication: " + e);
        }
        return builder.establish();
    }

    private void startForegroundNotification() {
        NotificationManager manager =
                (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (manager == null) {
            return;
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                    CHANNEL_ID, "VPN", NotificationManager.IMPORTANCE_LOW);
            channel.setShowBadge(false);
            manager.createNotificationChannel(channel);
        }

        Intent open = new Intent(this, MainActivity.class);
        open.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        PendingIntent pending = PendingIntent.getActivity(
                this, 0, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        Intent stop = new Intent(this, ObxodVpnService.class);
        stop.setAction(ACTION_STOP);
        PendingIntent stopPending = PendingIntent.getService(
                this, 1, stop,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        Intent pause = new Intent(this, ObxodVpnService.class);
        String toggleLabel;
        if (paused) {
            pause.setAction(ACTION_RESUME);
            toggleLabel = "Продолжить";
        } else if (tunFd == null) {
            // Сервис жив, но интерфейса нет — это «Отключено»: даём включить.
            pause.setAction(ACTION_START);
            toggleLabel = "Подключить";
        } else {
            pause.setAction(ACTION_PAUSE);
            toggleLabel = "Пауза";
        }
        PendingIntent pausePending = PendingIntent.getService(
                this, 2, pause,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        // Смахнули уведомление — сразу возвращаем его обратно.
        Intent repost = new Intent(this, ObxodVpnService.class);
        repost.setAction(ACTION_REPOST);
        PendingIntent repostPending = PendingIntent.getService(
                this, 3, repost,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        // Текст уведомления полностью задаётся шаблоном дизайна:
        // никаких автоматических вставок состояния/скорости/объёма.
        String contentText = customContent != null ? customContent : "";
        String subText = customSubtext != null ? customSubtext : "";
        // Развёрнутый вид: весь body с сохранёнными переносами строк.
        String bigText = (customBody != null && !customBody.isEmpty())
                ? customBody
                : contentText;

        Notification.Builder builder = (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);
        builder.setContentTitle(title)
                .setContentText(contentText)
                .setSubText(subText)
                .setStyle(new Notification.BigTextStyle().bigText(bigText))
                .setSmallIcon(iconRes(iconId))
                .setOngoing(true)
                .setAutoCancel(false)
                .setOnlyAlertOnce(true)
                .setShowWhen(false)
                .setContentIntent(pending)
                .setDeleteIntent(repostPending);
        if (showPause) {
            builder.addAction(new Notification.Action.Builder(
                    null, toggleLabel, pausePending).build());
        }
        if (showDisconnect) {
            builder.addAction(new Notification.Action.Builder(
                    null, "Отключить", stopPending).build());
        }
        // FLAG_NO_CLEAR: уведомление нельзя смахнуть, пока VPN работает.
        builder.setFlag(Notification.FLAG_NO_CLEAR, true);
        Notification notification = builder.build();
        if (!foregroundStarted) {
            startForeground(NOTIFICATION_ID, notification);
            foregroundStarted = true;
        } else {
            // С Android 13 FGS-уведомление можно смахнуть, а FLAG_NO_CLEAR
            // для него игнорируется. Повторный notify() возвращает его.
            manager.notify(NOTIFICATION_ID, notification);
        }
    }

    private int iconRes(String id) {
        int res = 0;
        if ("bolt".equals(id)) {
            res = getResources().getIdentifier("ic_notify_bolt", "drawable", getPackageName());
        } else if ("globe".equals(id)) {
            res = getResources().getIdentifier("ic_notify_globe", "drawable", getPackageName());
        } else if ("lock".equals(id)) {
            res = getResources().getIdentifier("ic_notify_lock", "drawable", getPackageName());
        } else if ("cube".equals(id)) {
            res = getResources().getIdentifier("ic_notify_cube", "drawable", getPackageName());
        } else if ("rocket".equals(id)) {
            res = getResources().getIdentifier("ic_notify_rocket", "drawable", getPackageName());
        } else {
            res = getResources().getIdentifier("ic_notify_shield", "drawable", getPackageName());
        }
        return res != 0 ? res : getApplicationInfo().icon;
    }

    private static String formatSpeed(long bytesPerSec) {
        return formatBytes(bytesPerSec) + "/с";
    }

    private static String formatBytes(long bytes) {
        if (bytes < 1024) {
            return bytes + " B";
        }
        double value = bytes;
        String[] units = {"КБ", "МБ", "ГБ", "ТБ"};
        for (String unit : units) {
            value /= 1024.0;
            if (value < 1024.0) {
                return String.format("%.1f %s", value, unit);
            }
        }
        return String.format("%.1f ПБ", value / 1024.0);
    }

    private void closeTun() {
        watchdogHandler.removeCallbacksAndMessages(null);
        tunWithoutCoreTicks = 0;
        ParcelFileDescriptor fd = tunFd;
        tunFd = null;
        if (fd != null) {
            try {
                fd.close();
            } catch (Exception e) {
                Log.w(TAG, "close tun: " + e);
            }
        }
    }

    @Override
    public void onRevoke() {
        Log.i(TAG, "VPN отозван системой");
        closeTun();
        foregroundStarted = false;
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    @Override
    public void onDestroy() {
        // Сервис умер (stopService, отзыв, выгрузка) — Python должен узнать
        // об этом, даже если ACTION_STOP не дошёл.
        if (stopRequestedAt == 0) {
            stopRequestedAt = System.currentTimeMillis();
        }
        closeTun();
        instance = null;
        super.onDestroy();
    }
}
