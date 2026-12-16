"""exe 版を作る（PyInstaller、フォルダ形式）。

    python tools/build_exe.py

できあがり：dist/LightTables/LightTables.exe（フォルダごと配る）。
1 ファイル形式はウイルス対策ソフトに誤検知されやすいので使わない（Seiton UI の README の注意）。
Seiton UI は隣のフォルダか、環境変数 SEITON_UI の場所から取り込む。
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEITON = Path(os.environ.get("SEITON_UI", ROOT.parent / "SeitonUI"))

if not (SEITON / "seiton" / "__init__.py").exists():
    sys.exit(f"Seiton UI が見つからない：{SEITON}（環境変数 SEITON_UI で場所を指す）")

cmd = [
    sys.executable, "-m", "PyInstaller", str(ROOT / "lighttables.py"),
    "--name", "LightTables",
    "--onedir", "--windowed", "--noconfirm", "--clean",
    "--paths", str(SEITON),
    "--distpath", str(ROOT / "dist"),
    "--workpath", str(ROOT / "build"),
    "--specpath", str(ROOT / "build"),
    # 使わない Qt の大物を外して小さくする
    *[a for m in ("PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtQuick", "PySide6.QtQml",
                  "PySide6.Qt3DCore", "PySide6.QtMultimedia", "PySide6.QtCharts", "PySide6.QtDataVisualization",
                  "PySide6.QtPdfWidgets", "tkinter")
      for a in ("--exclude-module", m)],
]
print(" ".join(cmd))
subprocess.run(cmd, check=True, cwd=ROOT)
print("できた：", ROOT / "dist" / "LightTables" / "LightTables.exe")
