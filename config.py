"""
config.py - Settings persistence, theme presets and defaults for Pravda Translations.
"""

import os
import sys
import math
import copy
import json
import shutil
import logging

logger = logging.getLogger(__name__)

APP_VERSION = "2.3.5"
GITHUB_REPO = "progamer132/pravda-translations"
RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"

UI_SCALE_MIN = 0.75
UI_SCALE_MAX = 1.50
UI_SCALE_STEP = 0.05

CC_WIDTH_MIN = 360
CC_WIDTH_MAX = 1400
CC_WIDTH_DEFAULT = 760
CC_HEIGHT_MIN = 56
CC_HEIGHT_MAX = 240
CC_HEIGHT_DEFAULT = 96
CC_FONT_MIN = 14
CC_FONT_MAX = 38
CC_FONT_DEFAULT = 22


def clamp_cc_font_size(value) -> int:
    """Clamps CC overlay font size to [14, 38] px; invalid inputs return 22."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return CC_FONT_DEFAULT
    if not math.isfinite(num):
        return CC_FONT_DEFAULT
    return int(max(CC_FONT_MIN, min(CC_FONT_MAX, round(num))))


def clamp_cc_width(value) -> int:
    """Clamps CC overlay width to [360, 1400] px; invalid inputs return 760."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return CC_WIDTH_DEFAULT
    if not math.isfinite(num):
        return CC_WIDTH_DEFAULT
    return int(max(CC_WIDTH_MIN, min(CC_WIDTH_MAX, round(num))))


def clamp_cc_height(value) -> int:
    """Clamps CC overlay height to [56, 240] px; invalid inputs return 96."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return CC_HEIGHT_DEFAULT
    if not math.isfinite(num):
        return CC_HEIGHT_DEFAULT
    return int(max(CC_HEIGHT_MIN, min(CC_HEIGHT_MAX, round(num))))


def parse_optional_int(value):
    """Returns int for finite numeric values (excluding bool), or None otherwise."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return int(round(num))


def clamp_ui_scale(value) -> float:
    """Clamps UI scale to [0.75, 1.50] in 0.05 steps; invalid inputs return 1.0."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(num):
        return 1.0
    clamped = max(UI_SCALE_MIN, min(UI_SCALE_MAX, num))
    snapped = round(clamped / UI_SCALE_STEP) * UI_SCALE_STEP
    return round(snapped, 2)

IS_FROZEN = bool(getattr(sys, "frozen", False))
# APP_DIR: folder containing the .exe (or script)
APP_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if IS_FROZEN
    else os.path.dirname(os.path.abspath(__file__))
)
# BUNDLE_DIR: PyInstaller _internal / _MEIPASS folder for bundled read-only assets/DLLs
BUNDLE_DIR = (
    getattr(sys, "_MEIPASS", APP_DIR)
    if IS_FROZEN
    else os.path.dirname(os.path.abspath(__file__))
)
BASE_DIR = APP_DIR


def resolve_data_dir(is_frozen: bool = IS_FROZEN, app_dir: str = APP_DIR, appdata_dir: str = None) -> str:
    """Returns %APPDATA%\\Pravda Translations when frozen, or app_dir in dev mode."""
    if not is_frozen:
        return app_dir
    base = appdata_dir if appdata_dir is not None else (os.environ.get("APPDATA") or app_dir)
    return os.path.join(base, "Pravda Translations")


def migrate_legacy_settings(legacy_path: str, target_path: str) -> bool:
    """Copies legacy settings.json into the new target directory once if absent."""
    if not legacy_path or not target_path:
        return False
    if os.path.abspath(legacy_path) == os.path.abspath(target_path):
        return False
    if os.path.exists(target_path) or not os.path.isfile(legacy_path):
        return False
    try:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        shutil.copy2(legacy_path, target_path)
        logger.info("Migrated legacy settings from %s to %s", legacy_path, target_path)
        return True
    except Exception as e:
        logger.warning("Could not migrate legacy settings (%s -> %s): %s", legacy_path, target_path, e)
        return False


DATA_DIR = resolve_data_dir()
if IS_FROZEN:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except Exception as e:
        logger.warning("Could not create data dir %s: %s", DATA_DIR, e)
    migrate_legacy_settings(
        os.path.join(APP_DIR, "settings.json"),
        os.path.join(DATA_DIR, "settings.json"),
    )

CONFIG_FILE = os.path.join(DATA_DIR, "settings.json")

# Each theme defines the whole palette in one place.
THEMES = {
    "Pravda": {
        "bg_color": "#161616",
        "card_color": "#1E1E1E",
        "border_color": "#2E2E2E",
        "text_color": "#F4F1EA",
        "muted_color": "#9E9A92",
        "accent_color": "#E5533D",
        "trans_color": "#F4F1EA",
    },
    "Night Glass": {
        "bg_color": "#070A14",
        "card_color": "#0E1322",
        "border_color": "#1E2638",
        "text_color": "#F3F5FB",
        "muted_color": "#7D8599",
        "accent_color": "#60A5FA",
        "trans_color": "#FDBA74",
    },
    "Midnight": {
        "bg_color": "#0B0D12",
        "card_color": "#151821",
        "border_color": "#232838",
        "text_color": "#E9ECF4",
        "muted_color": "#7C8398",
        "accent_color": "#7C9CFF",
        "trans_color": "#8FE3C5",
    },
    "Graphite": {
        "bg_color": "#101113",
        "card_color": "#1A1B1F",
        "border_color": "#2A2C32",
        "text_color": "#F2F2F4",
        "muted_color": "#8A8D96",
        "accent_color": "#A3A8B8",
        "trans_color": "#E5E7EB",
    },
    "Emerald": {
        "bg_color": "#0A100D",
        "card_color": "#121A15",
        "border_color": "#1F2D24",
        "text_color": "#E7F5EC",
        "muted_color": "#7D9A88",
        "accent_color": "#34D399",
        "trans_color": "#A7F3D0",
    },
    "Violet": {
        "bg_color": "#0E0B14",
        "card_color": "#171221",
        "border_color": "#2A2140",
        "text_color": "#F1EDFA",
        "muted_color": "#8F84A8",
        "accent_color": "#A78BFA",
        "trans_color": "#D8B4FE",
    },
    "Amber": {
        "bg_color": "#120E09",
        "card_color": "#1C160E",
        "border_color": "#3A2E1A",
        "text_color": "#FBF3E4",
        "muted_color": "#A08A64",
        "accent_color": "#FBBF24",
        "trans_color": "#FDE68A",
    },
}

DEFAULT_SETTINGS = {
    "theme": "Pravda",
    **THEMES["Pravda"],
    "font_family": "Segoe UI Variable Text, Segoe UI",
    "font_size": 15,
    "ui_scale": 1.0,
    "opacity": 0.96,
    # Closed Caption (CC) floating overlay on primary display
    "cc_enabled": False,
    "cc_position": "bottom",
    "cc_show_original": False,
    "cc_font_size": 22,
    "cc_width": 760,
    "cc_height": 96,
    "cc_custom_pos": False,
    "cc_x": None,
    "cc_y": None,
    # "auto" = large-v3-turbo on a CUDA GPU, small on CPU-only machines
    "whisper_model": "auto",
    "beam_size": 2,
    "src_lang": "auto",
    "tgt_lang": "en",
    # Keep only the last N sentences in each pane (0 = never auto-delete)
    "history_limit": 20,
    # Silence (seconds) that ends a sentence. Lower = faster output, more splits
    "silence_pause": 0.6,
    # Music / Lyrics mode: bypass Silero VAD and transcribe rolling ~3.5s overlapping windows
    "music_mode": False,
    # Optional Whisper initial prompt to steer gaming vocabulary / suppress subtitle credits
    "initial_prompt": "",
    # Use recent finalized sentences to help Whisper & LLM translators infer unclear/missed words
    "context_assist": True,
    "context_window": 4,
    "window_width": 1120,
    "window_height": 640,
    "split_ratio": 0.5,
    "always_on_top": False,
    "has_seen_tutorial": False,
    "has_seen_settings_tutorial": False,
    # Global hotkeys (keyboard-library syntax). Empty string = disabled.
    "hotkeys": {
        "toggle_click_through": "ctrl+shift+l",
        "clear_chat": "ctrl+shift+x",
        "stop": "ctrl+shift+s",
        "voice_mic": "ctrl+shift+m",
        "speak_last": "ctrl+shift+r",
    },
    # Translation: google (free default) | local_ct2 | deepl | deepseek | openai | anthropic
    "translator_backend": "google",
    "local_ct2_model": "JustFrederik/nllb-200-distilled-600M-ct2-int8",
    "deepseek_model": "deepseek-chat",
    "openai_base_url": "https://api.openai.com/v1",
    "openai_model": "gpt-4o-mini",
    "anthropic_model": "claude-haiku-5-5",
    # API keys are optional: DEEPL_API_KEY, DEEPSEEK_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY also work
    "api_keys": {"deepl": "", "deepseek": "", "openai": "", "anthropic": ""},
    # Text-to-speech (Windows SAPI voices)
    "tts_enabled": True,
    "tts_auto_read": False, # automatically speak incoming finalized translations aloud
    "tts_voice": "auto",
    "tts_rate": 0,
    "tts_mic_auto": True,   # speak every finished translation of my microphone
}


def load_settings() -> dict:
    settings = copy.deepcopy(DEFAULT_SETTINGS)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if isinstance(v, dict) and isinstance(settings.get(k), dict):
                        settings[k] = {**settings[k], **v}
                    else:
                        settings[k] = v
        except Exception as e:
            logger.exception("Error loading settings.json: %s", e)
    return settings


def save_settings(settings: dict):
    try:
        os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=4, ensure_ascii=False)
    except Exception as e:
        logger.exception("Error saving settings.json: %s", e)


def apply_theme(settings: dict, theme_name: str) -> dict:
    """Copies a theme's palette into the settings dict."""
    if theme_name in THEMES:
        settings.update(THEMES[theme_name])
        settings["theme"] = theme_name
    return settings
