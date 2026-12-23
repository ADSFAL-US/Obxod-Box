"""Дополняет сгенерированный Briefcase Android-проект.

Briefcase не переносит `android { packagingOptions { ... } }` из
`build_gradle_extra_content` в build.gradle, поэтому правим файлы напрямую:

1. build.gradle — `useLegacyPackaging = true` (иначе .so остаются в APK и
   exec из nativeLibraryDir невозможен).
2. res/values/colors.xml — тёмный фон первого кадра.
3. res/drawable/splash_screen_background.xml — тёмный splash.
4. res/mipmap-* — иконки приложения (ic_launcher, adaptive, splash).
5. jniLibs/<abi>/libxray_*.so — встроенные ядра Xray.
6. signing config — постоянная подпись релизного APK из переменных окружения.

Запуск: python scripts/patch_android_build.py <gradle-app-dir>
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging" / "android"

PACKAGING_OPTIONS = """
android {
    packagingOptions {
        jniLibs {
            useLegacyPackaging = true
        }
    }
}
"""

RELEASE_SIGNING = """
// OBXOD_ANDROID_RELEASE_SIGNING
def releaseKeystorePath = System.getenv("ANDROID_KEYSTORE_PATH")
if (releaseKeystorePath) {
    def releaseStorePassword = System.getenv("ANDROID_KEYSTORE_PASSWORD")
    def releaseKeyAlias = System.getenv("ANDROID_KEY_ALIAS")
    def releaseKeyPassword = System.getenv("ANDROID_KEY_PASSWORD")
    if (!releaseStorePassword || !releaseKeyAlias || !releaseKeyPassword) {
        throw new GradleException("Android release signing environment is incomplete")
    }
    android {
        signingConfigs {
            release {
                storeFile file(releaseKeystorePath)
                storePassword releaseStorePassword
                keyAlias releaseKeyAlias
                keyPassword releaseKeyPassword
            }
        }
        buildTypes {
            release {
                signingConfig signingConfigs.release
            }
        }
    }
}
"""


def patch_build_gradle(app_dir: Path) -> None:
    path = app_dir / "build.gradle"
    text = path.read_text(encoding="utf-8")
    if "useLegacyPackaging" in text:
        return
    path.write_text(text.rstrip() + "\n" + PACKAGING_OPTIONS, encoding="utf-8")
    print(f"patched {path}")


def patch_release_signing(app_dir: Path) -> None:
    path = app_dir / "build.gradle"
    text = path.read_text(encoding="utf-8")
    if "OBXOD_ANDROID_RELEASE_SIGNING" in text:
        return
    path.write_text(text.rstrip() + "\n" + RELEASE_SIGNING, encoding="utf-8")
    print(f"configured release signing in {path}")


def copy_resources(app_dir: Path) -> None:
    res_src = PACKAGING / "res"
    res_dst = app_dir / "src" / "main" / "res"
    for src in res_src.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(res_src)
        dst = res_dst / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        print(f"copied res/{rel}")


def copy_jnilibs(app_dir: Path) -> None:
    src_root = PACKAGING / "jniLibs"
    if not src_root.exists():
        return
    dst_root = app_dir / "src" / "main" / "jniLibs"
    for src in src_root.rglob("*.so"):
        rel = src.relative_to(src_root)
        dst = dst_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        print(f"copied jniLibs/{rel}")


def copy_java(app_dir: Path) -> None:
    src_root = PACKAGING / "java"
    if not src_root.exists():
        return
    dst_root = app_dir / "src" / "main" / "java"
    for src in src_root.rglob("*.java"):
        rel = src.relative_to(src_root)
        dst = dst_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        print(f"copied java/{rel}")


VPN_SERVICE_XML = """
        <service
            android:name="org.obxod.obxod_box.ObxodVpnService"
            android:permission="android.permission.BIND_VPN_SERVICE"
            android:exported="false"
            android:foregroundServiceType="specialUse">
            <intent-filter>
                <action android:name="android.net.VpnService" />
            </intent-filter>
            <property
                android:name="android.app.PROPERTY_SPECIAL_USE_FGS_SUBTYPE"
                android:value="vpn" />
        </service>
"""

VPN_PERMISSIONS = """    <uses-permission android:name="android.permission.FOREGROUND_SERVICE"/>
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE_SPECIAL_USE"/>
    <uses-permission android:name="android.permission.POST_NOTIFICATIONS"/>
    <uses-permission android:name="android.permission.VIBRATE"/>
"""

BACK_HANDLER = """
    private static boolean handleBackInPython() {
        try {
            PyObject handled = Python.getInstance()
                    .getModule("android_back")
                    .callAttr("handle_back");
            return handled != null && handled.toBoolean();
        } catch (Exception e) {
            Log.w("MainActivity", "onBackPressed: " + e);
            return false;
        }
    }

    private void registerBackCallback() {
        // targetSdk 33+: onBackPressed больше не вызывается системой —
        // без OnBackInvokedCallback «назад» сразу закрывает активность.
        if (Build.VERSION.SDK_INT < 33) {
            return;
        }
        getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
            OnBackInvokedDispatcher.PRIORITY_DEFAULT,
            new OnBackInvokedCallback() {
                @Override
                public void onBackInvoked() {
                    if (!handleBackInPython()) {
                        finish();
                    }
                }
            }
        );
    }

    @Override
    public void onBackPressed() {
        // Системная «назад» должна закрывать настройки, а не приложение.
        if (handleBackInPython()) {
            return;
        }
        super.onBackPressed();
    }
"""

BACK_IMPORTS = """import android.os.Build;
import android.window.OnBackInvokedCallback;
import android.window.OnBackInvokedDispatcher;
"""


def patch_main_activity(app_dir: Path) -> None:
    path = app_dir / "src" / "main" / "java" / "org" / "beeware" / "android" / "MainActivity.java"
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    marker = "    protected void onStart() {"
    if marker not in text:
        print(f"не найден маркер для onBackPressed в {path}")
        return

    # Идемпотентность: вырезаем ранее вставленный блок обработчика целиком.
    cut = -1
    for needle in (
        "private static boolean handleBackInPython()",
        "public void onBackPressed()",
    ):
        idx = text.find(needle)
        if idx != -1:
            line_start = text.rfind("\n", 0, idx) + 1
            if cut == -1 or line_start < cut:
                cut = line_start
    if cut != -1:
        end = text.index(marker)
        head = text[:cut].rstrip()
        if head.endswith("@Override"):
            head = head[: -len("@Override")].rstrip()
        text = head + "\n\n" + text[end:]

    text = text.replace(marker, BACK_HANDLER.strip("\n") + "\n\n" + marker, 1)

    if "registerBackCallback();" not in text:
        text = text.replace(
            "        singletonThis = this;",
            "        singletonThis = this;\n        registerBackCallback();",
            1,
        )

    if "android.window.OnBackInvokedCallback" not in text:
        text = text.replace(
            "import android.os.Bundle;",
            BACK_IMPORTS + "import android.os.Bundle;",
            1,
        )

    path.write_text(text, encoding="utf-8")
    print(f"patched {path}")

def patch_manifest(app_dir: Path) -> None:
    path = app_dir / "src" / "main" / "AndroidManifest.xml"
    text = path.read_text(encoding="utf-8")
    changed = False
    if "FOREGROUND_SERVICE" not in text:
        text = text.replace(
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" >',
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" >\n'
            + VPN_PERMISSIONS,
            1,
        )
        changed = True
    if "android.permission.VIBRATE" not in text:
        text = text.replace(
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" >',
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" >\n'
            '    <uses-permission android:name="android.permission.VIBRATE"/>\n',
            1,
        )
        changed = True
    if "ObxodVpnService" not in text:
        text = text.replace("    </application>", VPN_SERVICE_XML + "    </application>", 1)
        changed = True
    if changed:
        path.write_text(text, encoding="utf-8")
        print(f"patched {path}")


def _find_app_dir(gradle_root: Path) -> Path:
    """Ищет директорию приложения с build.gradle внутри gradle-корня.

    Briefcase кладёт build.gradle и в корень gradle-проекта, и в поддиректорию
    app/. Нам нужна именно app/ — там src/main/res, src/main/java,
    AndroidManifest.xml.
    """
    app_subdir = gradle_root / "app"
    if app_subdir.is_dir() and (app_subdir / "build.gradle").exists():
        return app_subdir
    direct = gradle_root / "build.gradle"
    if direct.exists():
        return gradle_root
    for child in gradle_root.iterdir():
        if child.is_dir() and (child / "build.gradle").exists():
            return child
    return gradle_root


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: patch_android_build.py <gradle-root-dir>", file=sys.stderr)
        return 2
    gradle_root = Path(argv[1])
    app_dir = _find_app_dir(gradle_root)
    if not (app_dir / "build.gradle").exists():
        print(f"build.gradle не найден в {gradle_root}", file=sys.stderr)
        return 1
    patch_build_gradle(app_dir)
    patch_release_signing(app_dir)
    copy_resources(app_dir)
    copy_jnilibs(app_dir)
    copy_java(app_dir)
    patch_manifest(app_dir)
    patch_main_activity(app_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
