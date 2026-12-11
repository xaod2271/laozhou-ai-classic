"""百炼与语音配置，以及可按环境覆盖的本地记忆库位置。"""
import os
import stat
from pathlib import Path

from dotenv import dotenv_values

from backend.paths import PROJECT_ROOT

def device_mode():
    return os.environ.get("LAOZHOU_DEVICE") == "1"


def load_cloud_config():
    keys = ("DASHSCOPE_API_KEY", "DASHSCOPE_MODEL", "DASHSCOPE_VOICE_ID")
    if device_mode():
        values = {}
        if location := os.environ.get("LAOZHOU_CONFIG"):
            path = Path(location).expanduser()
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise PermissionError("设备配置须为当前账户拥有、权限 0600 的普通文件")
            values = dotenv_values(path, interpolate=False)
    else:
        values = dotenv_values(PROJECT_ROOT / ".env")
    return {key: os.environ.get(key, values.get(key)) for key in keys}


def device_data_dir():
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "laozhou"


config = load_cloud_config()
CHAT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
TTS_URL = "https://dashscope.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer"
VOICE_STYLE = "请用自然的普通话，像面对面聊天一样，根据内容调整轻重和停顿。"
DIALOGUE_STYLE = '用自然的普通话面对面聊天，整段保持连贯的语气。按意思安排轻重、换气和停顿。'


def memory_path() -> Path:
    return Path(os.environ.get("PEOPLE_MEMORY_PATH") or PROJECT_ROOT / "data" / "conversations.sqlite3")


def identity_path() -> Path:
    configured = os.environ.get("PEOPLE_IDENTITY_PATH")
    if configured:
        return Path(configured).expanduser()
    if device_mode():
        return device_data_dir() / "identity.sqlite3"
    # A macOS Desktop can sync to iCloud. Keep biometric records outside it.
    return Path.home() / "Library" / "Application Support" / "LaoZhou" / "identity.sqlite3"


def legacy_mode() -> bool:
    return not device_mode() and os.environ.get("ZHOU_LEGACY_MODE") == "1"
