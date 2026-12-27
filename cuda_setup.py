"""
cuda_setup.py - Locate and register NVIDIA CUDA/cuBLAS/cuDNN DLLs
Works both from source (site-packages) and inside PyInstaller --onedir bundles.
Must be imported BEFORE ctranslate2 / faster_whisper.
"""

import os
import sys
import site
import warnings


def _register_dir(path: str, registered: list[str]) -> None:
    if not path or not os.path.isdir(path):
        return
    if hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(path)
        except Exception:
            pass
    current_path = os.environ.get("PATH", "")
    parts = current_path.split(os.pathsep) if current_path else []
    if path not in parts:
        os.environ["PATH"] = path + (os.pathsep + current_path if current_path else "")
    if path not in registered:
        registered.append(path)


def init_cuda_environment():
    """
    Registers NVIDIA cuBLAS/cuDNN/CUDA runtime DLL directories from PyInstaller's
    _internal/_MEIPASS folder when frozen, or from site-packages when run from source.
    """
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    warnings.filterwarnings("ignore", message=".*HF_TOKEN.*")
    warnings.filterwarnings("ignore", message=".*huggingface_hub.*")
    try:
        import huggingface_hub.utils.logging as hf_logging
        hf_logging.set_verbosity_error()
    except Exception:
        pass

    registered_paths: list[str] = []
    nvidia_subs = ["cublas", "cudnn", "cuda_nvrtc", "cuda_runtime"]

    # 1. Frozen PyInstaller --onedir layout (_MEIPASS / _internal)
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        bundle_dir = getattr(sys, "_MEIPASS", os.path.join(exe_dir, "_internal"))
        candidates = [bundle_dir, os.path.join(exe_dir, "_internal"), exe_dir]
        for base in candidates:
            _register_dir(base, registered_paths)
            _register_dir(os.path.join(base, "ctranslate2"), registered_paths)
            _register_dir(os.path.join(base, "onnxruntime", "capi"), registered_paths)
            for sub in nvidia_subs:
                _register_dir(os.path.join(base, "nvidia", sub, "bin"), registered_paths)
                _register_dir(os.path.join(base, "nvidia", sub), registered_paths)

    # 2. Source / virtual environment site-packages
    search_dirs = []
    try:
        search_dirs.extend(site.getsitepackages())
    except Exception:
        pass
    if hasattr(site, "getusersitepackages"):
        try:
            user_site = site.getusersitepackages()
            if isinstance(user_site, str):
                search_dirs.append(user_site)
            elif isinstance(user_site, (list, tuple)):
                search_dirs.extend(user_site)
        except Exception:
            pass

    for base in search_dirs:
        for sub in nvidia_subs:
            _register_dir(os.path.join(base, "nvidia", sub, "bin"), registered_paths)

    return registered_paths


_initialized_paths = init_cuda_environment()
