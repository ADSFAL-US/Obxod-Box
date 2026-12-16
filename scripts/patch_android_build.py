"""Дополняет сгенерированный Briefcase Android-проект.

Briefcase не переносит `android { packagingOptions { ... } }` из
`build_gradle_extra_content` в build.gradle, поэтому правим файлы напрямую:

1. build.gradle — `useLegacyPackaging = true` (иначе .so остаются в APK и
   exec из nativeLibraryDir невозможен).
2. res/values/colors.xml — тёмный фон первого кадра.
3. res/drawable/splash_screen_background.xml — тёмный splash.
4. res/mipmap-* — иконки приложения (ic_launcher, adaptive, splash).
5. jniLibs/<abi>/libxray_*.so — встроенные ядра Xray.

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

def patch_build_gradle(app_dir: Path) -> None:
    path = app_dir / "build.gradle"
    text = path.read_text(encoding="utf-8")
    if "useLegacyPackaging" in text:
        return
    path.write_text(text.rstrip() + "\n" + PACKAGING_OPTIONS, encoding="utf-8")
    print(f"patched {path}")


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

def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: patch_android_build.py <gradle-app-dir>", file=sys.stderr)
        return 2
    app_dir = Path(argv[1])
    if not (app_dir / "build.gradle").exists():
        print(f"build.gradle не найден в {app_dir}", file=sys.stderr)
        return 1
    patch_build_gradle(app_dir)
    copy_resources(app_dir)
    copy_java(app_dir)
    patch_manifest(app_dir)
    copy_jnilibs(app_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
