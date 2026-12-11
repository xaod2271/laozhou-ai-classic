# 来访者人脸模型

在仓库根目录运行 `python tools/fetch_face_models.py`。脚本从 OpenCV Zoo 下载固定版本，逐个校验 SHA-256。已有且校验一致的文件会直接复用。

| 模型 | 用途 | 上游许可 |
| --- | --- | --- |
| [YuNet 2023mar](https://github.com/opencv/opencv_zoo/tree/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_detection_yunet) | 检测人脸和定位五个关键点 | [MIT](LICENSE) |
| [SFace 2021dec](https://github.com/opencv/opencv_zoo/tree/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_recognition_sface) | 人脸对齐，提取 128 维身份特征 | [Apache-2.0](LICENSE-SFace) |

下载完成后可用程序构造的图像验证两个模型能在本机运行。命令在仓库根目录执行。

```sh
python deploy/pi/check_models.py device/vision/face_models
```
