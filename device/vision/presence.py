"""练习一：本地检测人脸是否出现；加 --preview 可以同时看取景和检测框。"""

import argparse
from pathlib import Path
import sys
import time

import cv2


WINDOW = "Face preview"


def open_detector():
    path = Path(__file__).with_name("face_models") / "face_detection_yunet_2023mar.onnx"
    if path.exists():
        return "YuNet", cv2.FaceDetectorYN.create(str(path), "", (320, 320), 0.80)
    # 单独复制本脚本时也可以用 OpenCV 自带的检测器。
    path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
    detector = cv2.CascadeClassifier(str(path))
    if detector.empty():
        raise RuntimeError("本地人脸检测器未能加载。")
    return "Haar", detector


def prepare_frame(frame):
    height, width = frame.shape[:2]
    if width <= 640:
        return frame
    return cv2.resize(frame, (640, max(1, round(height * 640 / width))),
                      interpolation=cv2.INTER_AREA)


def detect_face_details(frame, detector):
    """Return YuNet's box, five landmarks and confidence for each face."""
    height, width = frame.shape[:2]
    detector.setInputSize((width, height))
    _, faces = detector.detect(frame)
    return faces


def detect_faces(frame, name, detector):
    if name == "YuNet":
        faces = detect_face_details(frame, detector)
        return [] if faces is None else faces[:, :4].round().astype(int)
    gray = cv2.equalizeHist(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    return detector.detectMultiScale(gray, scaleFactor=1.05, minNeighbors=5, minSize=(28, 28))


def draw_preview(frame, boxes, camera_id):
    for x, y, width, height in boxes:
        cv2.rectangle(frame, (x, y), (x + width, y + height), (60, 230, 60), 2)
    view = cv2.flip(frame, 1)
    label = f"Camera {camera_id}  |  Faces: {len(boxes)}  |  Q: quit"
    cv2.rectangle(view, (0, 0), (min(view.shape[1], 430), 32), (30, 30, 30), -1)
    cv2.putText(view, label, (8, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 1,
                cv2.LINE_AA)
    return view


def monitor(camera_id, preview):
    name, detector = open_detector()
    backend = cv2.CAP_AVFOUNDATION if sys.platform == "darwin" else cv2.CAP_ANY
    print(f"正在打开摄像头 {camera_id}。检测器：{name}。", flush=True)
    capture = cv2.VideoCapture(camera_id, backend)
    window_open = False
    try:
        if not capture.isOpened():
            raise RuntimeError("无法打开摄像头，请检查相机权限或设备编号。")
        if preview:
            cv2.namedWindow(WINDOW, cv2.WINDOW_AUTOSIZE)
            window_open = True
        last_frame = time.monotonic()
        first_frame = True
        announced = None
        previous_hit = None
        absent_since = None
        while True:
            ok, frame = capture.read()
            now = time.monotonic()
            if not ok or frame is None or not frame.size:
                previous_hit = absent_since = None
                if now - last_frame > 8:
                    raise RuntimeError("连续 8 秒未读到画面。请检查所选摄像头。")
                if preview and cv2.waitKey(50) & 0xff in (27, ord("q"), ord("Q")):
                    break
                if not preview:
                    time.sleep(0.1)
                continue
            last_frame = now
            if first_frame:
                print("已读到画面。先坐着正视镜头，确认能检测到脸后再离开。", flush=True)
                first_frame = False
            frame = prepare_frame(frame)
            boxes = detect_faces(frame, name, detector)
            if len(boxes):
                absent_since = None
                # 允许中间偶尔漏一帧；一秒内两次命中才播报。
                if previous_hit is not None and now - previous_hit <= 1.0 and announced is not True:
                    print("检测到正脸", flush=True)
                    announced = True
                previous_hit = now
            else:
                if absent_since is None:
                    absent_since = now
                if now - absent_since >= 2.0 and announced is not False:
                    print("未检测到正脸", flush=True)
                    announced = False
            if preview:
                cv2.imshow(WINDOW, draw_preview(frame, boxes, camera_id))
                if cv2.waitKey(70) & 0xff in (27, ord("q"), ord("Q")):
                    break
                if cv2.getWindowProperty(WINDOW, cv2.WND_PROP_VISIBLE) == 0:
                    break
            else:
                time.sleep(0.12)
    finally:
        capture.release()
        if window_open:
            cv2.destroyAllWindows()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera", type=int, default=0, help="摄像头编号（默认 0）")
    parser.add_argument("--preview", action="store_true", help="打开本地取景窗口；按 Q 或 Esc 关闭")
    args = parser.parse_args()
    try:
        monitor(args.camera, args.preview)
    except KeyboardInterrupt:
        print("\n测试结束，已释放摄像头。")
    except (RuntimeError, cv2.error) as error:
        sys.exit(str(error))
