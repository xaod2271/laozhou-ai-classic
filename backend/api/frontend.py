"""Serve the scene and its public assets through their existing browser URLs."""
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from backend.paths import AVATAR_DIR, FRONTEND_DIR, MEDIA_DIR, PROJECT_ROOT
from backend.settings import legacy_mode

router = APIRouter()
REVALIDATE = {"Cache-Control": "no-cache"}


def scene_file(*parts):
    if legacy_mode():
        previous = FRONTEND_DIR.joinpath("legacy", *parts)
        if previous.is_file():
            return previous
    return FRONTEND_DIR.joinpath(*parts)


@router.get("/")
def home():
    return FileResponse(scene_file("index.html"), headers=REVALIDATE)


@router.get("/avatar.glb")
def avatar_file():
    return FileResponse(MEDIA_DIR / "my-avatar.glb", media_type="model/gltf-binary")


@router.get("/office.png")
def office_background():
    return FileResponse(MEDIA_DIR / "现代奢华行政办公室.png", media_type="image/png")


@router.get("/zhou/body/index.json")
def body_index():
    path = AVATAR_DIR / "body-index.json"
    if not path.is_file():
        raise HTTPException(404, "原始人物帧尚未就绪")
    return FileResponse(path, media_type="application/json", headers=REVALIDATE)


@router.get("/zhou/body/source.mp4")
def body_frames():
    path = Path(os.environ.get("ZHOU_SOURCE_VIDEO") or MEDIA_DIR / "老周1.mp4")
    if not path.is_file():
        raise HTTPException(404, "原始人物帧尚未就绪")
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, no-cache"})


@router.get("/zhou/body-frames.js")
def body_frame_module():
    return FileResponse(FRONTEND_DIR / "js" / "body-frames.js", media_type="text/javascript",
                        headers=REVALIDATE)


@router.get("/scene.css")
def scene_styles():
    return FileResponse(scene_file("css", "scene.css"), media_type="text/css", headers=REVALIDATE)


@router.get("/device/avatar/{filename}")
def device_avatar(filename: str):
    if filename not in {"track.json", "mouth.png"}:
        raise HTTPException(404)
    path = PROJECT_ROOT / "device" / "avatar" / filename
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, headers=REVALIDATE)


@router.get("/device-health.js")
@router.get("/device-pcm.js")
@router.get("/device-mouth.js")
@router.get("/meeting.js")
@router.get("/memory-controls.js")
@router.get("/scene-controls.js")
@router.get("/captions.js")
@router.get("/roi-view.js")
@router.get("/local-mse.js")
@router.get("/chat-ui.js")
@router.get("/mic.js")
@router.get("/mic-worklet.js")
def frontend_script(request: Request):
    filename = request.scope["route"].path.lstrip("/")
    return FileResponse(scene_file("js", filename), media_type="text/javascript", headers=REVALIDATE)
