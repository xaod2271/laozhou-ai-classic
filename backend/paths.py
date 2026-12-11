"""项目资源均按文件位置解析，启动目录不会改变数据位置。"""
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = PROJECT_ROOT / "frontend"
MEDIA_DIR = PROJECT_ROOT / "assets" / "source"
AVATAR_DIR = PROJECT_ROOT / "assets" / "avatar"
