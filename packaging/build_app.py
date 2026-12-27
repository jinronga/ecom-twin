#!/usr/bin/env python3
"""打出「电商分身.app」和 DMG。在 macOS 上运行，需要 uv 和 Xcode 命令行工具：

    python3 packaging/build_app.py            # 产物在 dist/
    python3 packaging/build_app.py --sign "Developer ID Application: …"

包里自带 Python 和所有依赖，对方不用装任何东西。打出来的只能在同一种芯片的 Mac 上用。
没有 Developer ID 时用临时签名：别人第一次打开要去「系统设置 → 隐私与安全性」点「仍要打开」。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import platform
import plistlib
import shutil
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD, DIST = ROOT / "build" / "app", ROOT / "dist"
TEMPLATES = ROOT / "packaging" / "memory-templates.sha256"
NAME, PYTHON = "电商分身", "3.13"
EXTRAS = "evidence,pet"
FEISHU_SDK = "lark-oapi>=1.4,<2"      # 和 tooling.py 一致；装进包里，免得运行时往包里装东西弄坏签名
RESOURCES = ["skills", "memory", "config/adapters", "config/compliance.toml", "config/settings.example.toml"]
PRUNE = ["share", "include", "lib/tcl*", "lib/tk*", "lib/itcl*", "lib/thread*", f"lib/python{PYTHON}/test",
         f"lib/python{PYTHON}/idlelib", f"lib/python{PYTHON}/tkinter", f"lib/python{PYTHON}/ensurepip"]


def run(*cmd: object, **kw) -> str:
    return subprocess.run([str(c) for c in cmd], check=True, text=True, stdout=subprocess.PIPE, **kw).stdout.strip()


def in_git() -> bool:
    """这份代码自己就是仓库根目录才算；解开在别的仓库里面的 zip 不算。"""
    top = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return top.returncode == 0 and Path(top.stdout.strip()).resolve() == ROOT


def tracked(*paths: str) -> list[str]:
    """只打包 Git 里有的文件：本机的记忆、配置、数据库不能跟着发出去。

    从 zip 解开的代码没有 Git 记录，就按目录里有的来；缓存、隐藏文件和记忆的历史版本不带。"""
    if not in_git():
        found = [f for p in paths for f in ([ROOT / p] if (ROOT / p).is_file() else (ROOT / p).rglob("*"))]
        names = [f.relative_to(ROOT) for f in found if f.is_file()]
        return sorted(str(n) for n in names if not any(part.startswith(".") or part == "__pycache__" or part.endswith(".egg-info")
                                                       for part in n.parts))
    return [f for f in run("git", "-C", ROOT, "ls-files", "-z", *paths).split("\0") if f]


def check_memory() -> None:
    """memory/ 在源码目录里跑过以后会有店铺自己的规则和经验，这些不能打进发给别人的包：
    只认清单里的模板，多一个文件、改过一个字都停下。有意更新模板时加 --update-templates。"""
    known = {name: digest for digest, name in (line.split("  ", 1) for line in TEMPLATES.read_text(encoding="utf-8").splitlines())}
    found = {str(f.relative_to(ROOT)): hashlib.sha256(f.read_bytes()).hexdigest() for f in (ROOT / "memory").rglob("*")
             if f.is_file() and not any(p.startswith(".") for p in f.relative_to(ROOT).parts)}
    wrong = sorted(n for n in found if found[n] != known.get(n)) + sorted(f"{n}（缺）" for n in known if n not in found)
    if wrong:
        raise SystemExit("memory/ 里有和自带模板不一样的内容，可能是你店铺的规则，没有打包：\n  " + "\n  ".join(wrong)
                         + "\n先把自己的内容移走，用原来的模板再打")


def write_templates() -> None:
    names = [n for n in tracked("memory")]
    TEMPLATES.write_text("".join(f"{hashlib.sha256((ROOT / n).read_bytes()).hexdigest()}  {n}\n" for n in names), encoding="utf-8")


def check_clean() -> None:
    """要打进包的目录里有没加进 Git 的文件就停下：不然包里会悄悄少一个模块，装好了才发现打不开。"""
    check_memory()
    if not in_git():
        return
    missing = run("git", "-C", ROOT, "-c", "core.quotepath=off", "ls-files", "--others", "--exclude-standard", "src", *RESOURCES)
    if missing:
        raise SystemExit(f"这些文件还没加进 Git，不会被打进包里：\n{missing}\n先 git add，或者删掉再打包")


def copy_python(target: Path) -> None:
    run("uv", "python", "install", PYTHON, "--install-dir", BUILD / "python", "--no-bin")
    source = next(p for p in sorted((BUILD / "python").glob(f"cpython-{PYTHON}*")) if not p.is_symlink())
    shutil.copytree(source, target, symlinks=True)
    (target / "lib" / f"python{PYTHON}" / "EXTERNALLY-MANAGED").unlink(missing_ok=True)
    source_copy = BUILD / "source"
    for name in tracked("src", "pyproject.toml", "README.md"):
        (source_copy / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, source_copy / name)
    run("uv", "pip", "install", "-q", "--python", target / "bin" / "python3",
        f"{source_copy}[{EXTRAS}]", FEISHU_SDK)
    for pattern in PRUNE:
        for path in target.glob(pattern):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    # 全部提前编译好：运行时再写缓存会改动包的内容，签名就坏了
    run(target / "bin" / "python3", "-m", "compileall", "-q", "-j", "0", "--invalidation-mode", "unchecked-hash",
        target / "lib" / f"python{PYTHON}")


def icon(target: Path) -> None:
    folder = BUILD / "icon.iconset"
    folder.mkdir(parents=True)
    for size in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            run("sips", "-z", size * scale, size * scale, ROOT / "packaging" / "icon.png",
                "--out", folder / f"icon_{size}x{size}{'@2x' if scale == 2 else ''}.png")
    run("iconutil", "-c", "icns", folder, "-o", target)


def sign(app: Path, identity: str) -> None:
    """从里往外签：先签包里的动态库和程序，最后签整个包。"""
    options = ["--force", "--sign", identity] + ([] if identity == "-" else ["--options", "runtime", "--timestamp"])
    if identity != "-":
        rights = BUILD / "entitlements.plist"
        rights.write_bytes(plistlib.dumps({"com.apple.security.device.audio-input": True,
                                           "com.apple.security.cs.disable-library-validation": True,
                                           "com.apple.security.cs.allow-unsigned-executable-memory": True}))
        options += ["--entitlements", str(rights)]
    binaries = [p for p in (app / "Contents" / "Resources").rglob("*") if p.is_file() and not p.is_symlink()
                and (p.suffix in (".so", ".dylib") or p.parent.name == "bin") and p.read_bytes()[:4] == b"\xcf\xfa\xed\xfe"]
    for start in range(0, len(binaries), 50):
        run("codesign", *options, *binaries[start:start + 50], stderr=subprocess.DEVNULL)
    run("codesign", *options, app, stderr=subprocess.DEVNULL)
    run("codesign", "--verify", "--deep", "--strict", app)


def build(identity: str) -> Path:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    check_clean()
    shutil.rmtree(BUILD, ignore_errors=True)
    app = BUILD / "dmg" / f"{NAME}.app"
    contents = app / "Contents"
    resources = contents / "Resources"
    (contents / "MacOS").mkdir(parents=True)
    resources.mkdir()
    copy_python(resources / "python")
    for name in tracked(*RESOURCES):
        (resources / "app" / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, resources / "app" / name)
    icon(resources / "icon.icns")
    run("clang", "-O2", "-Wall", "-mmacosx-version-min=12.0", f'-DPYLIB="python{PYTHON}"', ROOT / "packaging" / "launcher.c",
        "-o", contents / "MacOS" / "ecom-twin")
    (contents / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleName": NAME, "CFBundleDisplayName": NAME, "CFBundleIdentifier": "com.ecomtwin.app",
        "CFBundleExecutable": "ecom-twin", "CFBundleIconFile": "icon", "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version, "CFBundleVersion": version, "CFBundleDevelopmentRegion": "zh_CN",
        "LSMinimumSystemVersion": "12.0", "LSUIElement": True, "NSHighResolutionCapable": True,
        "NSMicrophoneUsageDescription": "按住小人说话时用来听你说的内容，只在这台电脑上处理",
        "NSAppleEventsUsageDescription": "你打开「操作电脑」后，分身用它操作你指定的软件",
    }))
    sign(app, identity)
    os.symlink("/Applications", BUILD / "dmg" / "应用程序")
    DIST.mkdir(exist_ok=True)
    dmg = DIST / f"ecom-twin-{version}-{platform.machine()}.dmg"
    dmg.unlink(missing_ok=True)
    run("hdiutil", "create", "-volname", NAME, "-srcfolder", BUILD / "dmg", "-format", "ULFO", "-ov", dmg)
    return dmg


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sign", default="-", help="Developer ID 证书名；不填用临时签名")
    parser.add_argument("--update-templates", action="store_true", help="改了自带的记忆模板后，更新清单（不打包）")
    options = parser.parse_args()
    if options.update_templates:
        write_templates()
        raise SystemExit(f"清单已更新：{TEMPLATES}")
    result = build(options.sign)
    print(f"{result}（{result.stat().st_size / 1e6:.0f} MB）")
