"""Build the Pi display track and artist-selected mouth poses from the existing actor footage."""
import argparse
import json
import math
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory

import av
import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_SIZE = (1280, 800)
PATCH_SIZE = (144, 88)


def mouth_anchor(image, detector):
    # All assets use the same central, front-facing subject. Detect on a crop at
    # native scale so landmark jitter remains below a screen pixel after tracking.
    height, width = image.shape[:2]
    x, y = width // 2 - 320, int(height * .09)
    crop = image[y:y + 640, x:x + 640]
    detector.setInputSize((crop.shape[1], crop.shape[0]))
    _, faces = detector.detect(crop)
    if faces is None or len(faces) != 1:
        raise ValueError("Expected a single visible face in the avatar source")
    a, b = faces[0, 10:12], faces[0, 12:14]
    delta = b - a
    centre = (a + b) / 2 + (x, y)
    return np.array([*centre, np.linalg.norm(delta), math.atan2(delta[1], delta[0])])


def mouth_patch(frame, anchor):
    x, y, span, angle = anchor
    width, height = PATCH_SIZE
    scale = width / (1.53 * span)
    matrix = cv2.getRotationMatrix2D((float(x), float(y)), math.degrees(angle), scale)
    matrix[:, 2] += (width / 2 - x, height / 2 - y)
    image = cv2.warpAffine(frame, matrix, PATCH_SIZE, flags=cv2.INTER_CUBIC)
    yy, xx = np.ogrid[:height, :width]
    r = np.sqrt(((xx - width/2) / (width * .48))**2 + ((yy - height/2) / (height * .47))**2)
    alpha = np.clip((1 - r) / .34, 0, 1)
    alpha = alpha * alpha * (3 - 2 * alpha)
    return np.dstack((image, (alpha*255).astype(np.uint8)))


def pose_sheet(detector, frames, target, gallery):
    tiles = {}
    with av.open(str(ROOT/'assets/source/老周1.mp4')) as clip:
        for index, frame in enumerate(clip.decode(video=0)):
            if index not in frames:
                continue
            image = frame.to_ndarray(format="bgr24")
            tiles[index] = mouth_patch(image, mouth_anchor(image, detector))
            if len(tiles) == len(frames):
                break
    if gallery:
        columns = 10
        width, height = PATCH_SIZE
        canvas = np.zeros((math.ceil(len(tiles)/columns)*(height+22), columns*width, 3),np.uint8)
        for i, (key, tile) in enumerate(tiles.items()):
            y = (i//columns)*(height+22)
            x = (i%columns)*width
            canvas[y:y+height,x:x+width] = tile[:,:,:3]
            cv2.putText(canvas,str(key),(x+5,y+height+15),cv2.FONT_HERSHEY_SIMPLEX,.5,(255,255,255),1)
        cv2.imwrite(str(target),canvas)
    else:
        if len(tiles) != len(frames):
            raise ValueError("Selected mouth pose is outside the source clip")
        if not cv2.imwrite(str(target), np.hstack([tiles[i] for i in frames])):
            raise OSError("Cannot write mouth atlas")


def repeat_without_encoding(source, destination, count=12):
    """Amortise browser seeks; each repeated interval uses identical H.264 packets."""
    with av.open(str(source)) as template, av.open(
        str(destination), "w", options={"movflags": "+faststart"}
    ) as target:
        stream = target.add_stream_from_template(template.streams.video[0])
        offset = 0
        for _ in range(count):
            with av.open(str(source)) as part:
                original = part.streams.video[0]
                for packet in part.demux(original):
                    if packet.pts is None or packet.dts is None:
                        continue
                    packet.pts += offset
                    packet.dts += offset
                    packet.stream = stream
                    target.mux(packet)
                offset += original.duration


def build(output, detector, poses, scratch):
    output.mkdir(parents=True,exist_ok=True)
    pose_sheet(detector, poses, output/'mouth.png', False)
    track = []
    history = deque(maxlen=3)
    with av.open(str(ROOT/'assets/avatar/listening.mp4')) as source, av.open(str(scratch/'cycle.mp4'), 'w', options={'movflags':'+faststart'}) as destination:
        source_video = source.streams.video[0]
        fps = int(source_video.average_rate)
        video = destination.add_stream('libx264',rate=fps)
        video.width, video.height = OUTPUT_SIZE
        video.pix_fmt = 'yuv420p'
        video.options = {'preset':'medium','crf':'17','tune':'fastdecode','profile':'baseline','bf':'0','refs':'1'}
        for i, frame in enumerate(source.decode(source_video)):
            image = frame.to_ndarray(format='bgr24')
            h, w = image.shape[:2]
            crop_width = min(w, round(h*video.width/video.height))
            left = (w-crop_width)//2
            resized = cv2.resize(image[:,left:left+crop_width], OUTPUT_SIZE, interpolation=cv2.INTER_AREA)
            anchor = mouth_anchor(image, detector)
            anchor[0] -= left
            anchor[:3] *= video.height/h
            history.append(anchor)
            x, y, span, angle = np.mean(history, axis=0)
            track.append([round(x,2),round(y,2),round(span*1.53,2),round(angle,4)])
            out = av.VideoFrame.from_ndarray(resized,format='bgr24')
            out.pts = i
            for packet in video.encode(out):
                destination.mux(packet)
        for packet in video.encode(None):
            destination.mux(packet)
    repeat_without_encoding(scratch/'cycle.mp4', output/'idle.mp4')
    (output/'track.json').write_text(json.dumps(dict(width=1280,height=800,fps=fps,patchWidth=144,patchHeight=88,poses=len(poses),frames=track),separators=(',',':'))+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT/'device/avatar')
    parser.add_argument('--gallery', type=Path)
    args = parser.parse_args()
    detector = cv2.FaceDetectorYN.create(str(ROOT/'device/vision/face_models/face_detection_yunet_2023mar.onnx'),'',(640,640),.8)
    if args.gallery:
        pose_sheet(detector,list(range(0,900,12)),args.gallery,True)
    else:
        with TemporaryDirectory() as directory:
            build(args.output, detector, [228, 132, 312, 36, 636, 624], Path(directory))
