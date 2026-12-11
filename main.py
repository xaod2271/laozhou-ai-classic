"""Uvicorn 入口：python -m uvicorn main:app --port 18765。"""
from backend.app import app

__all__ = ["app"]
