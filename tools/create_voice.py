"""使用项目中已准备的声音样本登记云端自定义音色。"""
import argparse
import base64
from pathlib import Path
import os

import httpx
from dotenv import dotenv_values

from backend.paths import PROJECT_ROOT


def main():
    cli = argparse.ArgumentParser(description="使用本人或已获授权的 WAV 样本创建百炼音色。")
    cli.add_argument("sample", type=Path)
    cli.add_argument("--prefix", default="classic")
    args = cli.parse_args()
    api_key = os.environ.get("DASHSCOPE_API_KEY") or dotenv_values(PROJECT_ROOT / ".env").get("DASHSCOPE_API_KEY")
    if not api_key:
        raise SystemExit("请检查项目 .env 里的 DASHSCOPE_API_KEY")
    sample = base64.b64encode(args.sample.read_bytes()).decode("ascii")
    response = httpx.post(
        "https://dashscope.aliyuncs.com/api/v1/services/audio/tts/customization",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "voice-enrollment",
            "input": {
                "action": "create_voice",
                "target_model": "qwen-audio-3.0-tts-flash",
                "prefix": args.prefix,
                "audio": f"data:audio/wav;base64,{sample}",
            },
        },
        timeout=60,
    )
    result = response.json()
    if response.is_success:
        print("DASHSCOPE_VOICE_ID=" + result["output"]["voice_id"])
    else:
        print("创建失败", response.status_code, result.get("code"), result.get("message"))


if __name__ == "__main__":
    main()
