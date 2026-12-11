"""百炼 HTTP 请求共用的认证和上游状态检查。"""
from fastapi import HTTPException

from backend.settings import config


def auth_headers():
    key = config.get("DASHSCOPE_API_KEY")
    if not key:
        raise HTTPException(500, "请在服务配置中设置 DASHSCOPE_API_KEY")
    return {"Authorization": f"Bearer {key}"}


def check_upstream(response, name):
    if not response.is_success:
        raise HTTPException(502, f"百炼{name}接口返回 HTTP {response.status_code}")
