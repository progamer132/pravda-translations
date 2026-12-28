# -*- mode: python ; coding: utf-8 -*-
# PyInstaller --onedir spec for Pravda Translations (size-trimmed).
# Bundles assets/ (logo, loading GIF, pravda.ico), PyQt6 (Core/Gui/Widgets/Network/Svg),
# faster-whisper (+ Silero VAD ONNX), CTranslate2, required NVIDIA cuBLAS runtime DLLs
# (cublas64_12.dll, cublasLt64_12.dll), ONNX Runtime (runtime only), proc-tap, pycaw,
# comtypes, certifi, sentencepiece, etc.
#
# Excludes unused heavy modules/DLLs verified unloaded at runtime:
# - nvidia/cudnn/bin/* (~1.03 GB) and nvidia/cuda_nvrtc/bin/* (~178 MB)
# - PyQt6/Qt6/bin/opengl32sw.dll (~19.7 MB)
# - onnxruntime.transformers / quantization / tools, torch, matplotlib, tkinter, etc.
# Does NOT bundle settings.json or Hugging Face model weights.

import os
import site
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_dynamic_libs, collect_submodules

block_cipher = None
SPEC_DIR = os.path.dirname(os.path.abspath(SPEC))

datas = []
binaries = []
hiddenimports = [
    "cuda_setup",
    "log_setup",
    "pipeline_sync",
    "audio_pipeline",
    "config",
    "loopback_capture",
    "app_audio_capture",
    "transcriber",
    "translators",
    "tts",
    "updater",
    "ui_components",
    "PyQt6.QtNetwork",
    "comtypes.stream",
    "comtypes.client._code_cache",
    "comtypes.gen",
    "pycaw.pycaw",
    "pyaudiowpatch",
    "keyboard",
    "psutil",
    "scipy.signal",
    "deep_translator",
    "requests",
    "certifi",
    "sentencepiece",
]

# Bundle Pravda assets/ folder (read from BUNDLE_DIR/assets when frozen)
assets_dir = os.path.join(SPEC_DIR, "assets")
if os.path.isdir(assets_dir):
    for fname in os.listdir(assets_dir):
        fpath = os.path.join(assets_dir, fname)
        if os.path.isfile(fpath):
            datas.append((fpath, "assets"))

for pkg in ("ctranslate2", "faster_whisper", "tokenizers", "proctap", "certifi", "sentencepiece"):
    try:
        pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
        datas += pkg_datas
        binaries += pkg_bins
        hiddenimports += pkg_hidden
    except Exception:
        pass

# Collect onnxruntime runtime files only (skip transformers, quantization, tools)
try:
    ort_datas, ort_bins, ort_hidden = collect_all("onnxruntime")
    _skip_ort = ("transformers", "quantization", "tools", "datasets")
    datas += [d for d in ort_datas if not any(f"onnxruntime{os.sep}{s}" in d[0].replace("/", os.sep).lower() or f"onnxruntime/{s}" in d[1].replace("\\", "/").lower() for s in _skip_ort)]
    binaries += [b for b in ort_bins if not any(s in b[0].replace("\\", "/").lower() for s in ("onnxruntime/transformers", "onnxruntime/quantization", "onnxruntime/tools"))]
    hiddenimports += [h for h in ort_hidden if not any(h.startswith(f"onnxruntime.{s}") for s in _skip_ort)]
except Exception:
    pass

for pkg in ("huggingface_hub", "pycaw", "comtypes", "pyaudiowpatch"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass
    try:
        binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

# Explicitly bundle only the NVIDIA cuBLAS DLLs loaded at runtime by ctranslate2
# (cublas64_12.dll + cublasLt64_12.dll). cudnn64_9.dll is already inside ctranslate2/.
_REQUIRED_CUBLAS_DLLS = {"cublas64_12.dll", "cublaslt64_12.dll"}
search_dirs = []
try:
    search_dirs.extend(site.getsitepackages())
except Exception:
    pass
if hasattr(site, "getusersitepackages"):
    try:
        us = site.getusersitepackages()
        search_dirs.extend([us] if isinstance(us, str) else list(us))
    except Exception:
        pass

seen_dlls = set()
for base in search_dirs:
    bin_dir = os.path.join(base, "nvidia", "cublas", "bin")
    if not os.path.isdir(bin_dir):
        continue
    for fname in os.listdir(bin_dir):
        low = fname.lower()
        if low not in _REQUIRED_CUBLAS_DLLS:
            continue
        if low in seen_dlls:
            continue
        seen_dlls.add(low)
        binaries.append((os.path.join(bin_dir, fname), os.path.join("nvidia", "cublas", "bin")))

excludes = [
    "torch",
    "torchvision",
    "torchaudio",
    "matplotlib",
    "tkinter",
    "pytest",
    "IPython",
    "notebook",
    "onnxruntime.transformers",
    "onnxruntime.quantization",
    "onnxruntime.tools",
    "onnxruntime.datasets",
    "PyQt6.QtWebEngineCore",
    "PyQt6.QtWebEngineWidgets",
    "PyQt6.QtWebEngineQuick",
    "PyQt6.Qt3DCore",
    "PyQt6.Qt3DRender",
    "PyQt6.Qt3DInput",
    "PyQt6.Qt3DLogic",
    "PyQt6.Qt3DExtras",
    "PyQt6.Qt3DAnimation",
    "PyQt6.QtQml",
    "PyQt6.QtQuick",
    "PyQt6.QtQuickWidgets",
    "PyQt6.QtQuick3D",
    "PyQt6.QtMultimedia",
    "PyQt6.QtMultimediaWidgets",
    "PyQt6.QtSql",
    "PyQt6.QtTest",
    "PyQt6.QtBluetooth",
    "PyQt6.QtNfc",
    "PyQt6.QtSensors",
    "PyQt6.QtSerialPort",
    "PyQt6.QtPositioning",
    "PyQt6.QtDesigner",
    "PyQt6.QtHelp",
    "PyQt6.QtOpenGL",
    "PyQt6.QtOpenGLWidgets",
    "PyQt6.QtPdf",
    "PyQt6.QtPdfWidgets",
    "PyQt6.QtPrintSupport",
    "PyQt6.QtSvgWidgets",
    "PyQt6.QtXml",
]

a = Analysis(
    [os.path.join(SPEC_DIR, "app.py")],
    pathex=[SPEC_DIR],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(dict.fromkeys(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# Defensive filter: ensure hooks do not re-add excluded DLLs or onnxruntime bloat.
def _keep_binary(entry):
    dest = entry[0].replace("\\", "/").lower()
    if dest.endswith("opengl32sw.dll"):
        return False
    if dest.startswith("nvidia/cudnn/") or dest.startswith("nvidia/cuda_nvrtc/") or dest.startswith("nvidia/cuda_runtime/"):
        return False
    if dest.endswith("nvblas64_12.dll"):
        return False
    return True

def _keep_data(entry):
    dest = entry[0].replace("\\", "/").lower()
    for bad in ("onnxruntime/transformers/", "onnxruntime/quantization/", "onnxruntime/tools/", "onnxruntime/datasets/"):
        if bad in dest:
            return False
    return True

a.binaries = [b for b in a.binaries if _keep_binary(b)]
a.datas = [d for d in a.datas if _keep_data(d)]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

icon_file = os.path.join(SPEC_DIR, "assets", "pravda.ico")
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Pravda Translations",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_file if os.path.isfile(icon_file) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Pravda Translations",
)
