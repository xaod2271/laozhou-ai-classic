"""Generate original geometric sample assets for the classic device renderer.

Requires NumPy, OpenCV and the FFmpeg CLI with libx264. No camera or network.
Use an empty output directory. The output contains no real person's likeness.
"""
import argparse
import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np

WIDTH, HEIGHT = 1280, 800
PATCH_W, PATCH_H = 144, 88
FPS, FRAMES = 24, 96
INK = (70, 60, 38)
SHELL = (222, 235, 233)
SCREEN = (98, 93, 49)
GLOW = (168, 235, 217)
PUNCH = (92, 151, 224)
AA = cv2.LINE_AA


def panel(frame, x, y, width, height, radius, color):
    cv2.rectangle(frame, (x + radius, y), (x + width - radius, y + height), color, -1)
    cv2.rectangle(frame, (x, y + radius), (x + width, y + height - radius), color, -1)
    for cx in (x + radius, x + width - radius):
        for cy in (y + radius, y + height - radius):
            cv2.circle(frame, (cx, cy), radius, color, -1, AA)


def backdrop():
    canvas = np.empty((HEIGHT, WIDTH, 3), np.uint8)
    for y in range(HEIGHT):
        fraction = y / HEIGHT
        canvas[y] = (209 - 32 * fraction, 227 - 24 * fraction, 238 - 18 * fraction)
    cv2.circle(canvas, (143, 80), 175, (212, 233, 241), -1, AA)
    cv2.circle(canvas, (1174, 777), 233, (181, 214, 219), -1, AA)
    cv2.ellipse(canvas, (640, 746), (210, 14), 0, 0, 360, (168, 186, 185), -1, AA)
    return canvas


def draw_mouth(frame, x, y, pose):
    if pose == 0:
        cv2.ellipse(frame, (x, y-10), (26, 13), 0, 22, 158, GLOW, 4, AA)
        return
    radius = [(0, 0), (22, 5), (26, 14), (10, 9), (29, 4), (15, 18)][pose]
    cv2.ellipse(frame, (x, y), radius, 0, 0, 360, GLOW, -1, AA)


def draw_frame(base, i):
    frame = base.copy()
    phase = 2 * math.pi * i / FRAMES
    dy = round(3 * math.sin(phase))
    panel(frame, 490, 506, 300, 225, 70, INK)
    panel(frame, 497, 508, 286, 215, 65, SHELL)
    panel(frame, 609, 543, 62, 15, 7, PUNCH)
    y = 203 + dy
    cv2.line(frame, (653, y+13), (689, y-61), INK, 9, AA)
    cv2.circle(frame, (689, y-61), 18, INK, -1, AA)
    cv2.circle(frame, (689, y-61), 13, PUNCH, -1, AA)
    panel(frame, 423, y, 434, 305, 85, INK)
    panel(frame, 430, y+7, 420, 290, 80, SHELL)
    panel(frame, 458, y+42, 364, 212, 58, SCREEN)
    blink = 1 - max(0, 1-abs(i-67)/3)
    for x in (553, 725):
        cv2.ellipse(frame, (x, y+118), (14, max(2, round(20*blink))), 0, 0, 360, GLOW, -1, AA)
    mouth_y = y + 188
    draw_mouth(frame, 640, mouth_y, 0)
    return frame, [640, mouth_y, PATCH_W, 0]


def build(output, ffmpeg):
    output = output.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("Use a new or empty output directory to protect existing assets.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        root = Path(scratch) / 'sample'
        device = root / 'device/avatar'
        avatar = root / 'assets/avatar'
        device.mkdir(parents=True)
        avatar.mkdir(parents=True)
        base = backdrop()
        args = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-f', 'rawvideo',
                '-pix_fmt', 'bgr24', '-s', f'{WIDTH}x{HEIGHT}', '-r', str(FPS),
                '-i', 'pipe:0', '-an', '-c:v', 'libx264', '-profile:v', 'baseline',
                '-pix_fmt', 'yuv420p', '-preset', 'fast', '-crf', '18',
                '-movflags', '+faststart', str(device/'idle.mp4')]
        positions = []
        with subprocess.Popen(args, stdin=subprocess.PIPE) as encoder:
            try:
                for i in range(FRAMES):
                    frame, anchor = draw_frame(base, i)
                    if i == 0 and not cv2.imwrite(str(avatar/'poster.jpg'), frame):
                        raise OSError('Could not write poster')
                    positions.append(anchor)
                    encoder.stdin.write(frame.tobytes())
            finally:
                encoder.stdin.close()
            if encoder.wait():
                raise RuntimeError('Could not encode H.264. Check FFmpeg and its libx264 encoder.')
        poses = []
        for index in range(6):
            tile = np.full((PATCH_H, PATCH_W, 3), SCREEN, dtype=np.uint8)
            draw_mouth(tile, PATCH_W//2, PATCH_H//2, index)
            poses.append(tile)
        if not cv2.imwrite(str(device/'mouth.png'), np.hstack(poses)):
            raise OSError('Could not write mouth atlas')
        track = dict(width=WIDTH, height=HEIGHT, fps=FPS, patchWidth=PATCH_W,
                     patchHeight=PATCH_H, poses=6, frames=positions)
        (device/'track.json').write_text(json.dumps(track, separators=(',', ':'))+'\n')
        shutil.copyfile(device/'idle.mp4', avatar/'listening.mp4')
        root.rename(output)


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('output', type=Path)
    cli.add_argument('--ffmpeg', default='ffmpeg')
    args = cli.parse_args()
    build(args.output, args.ffmpeg)
