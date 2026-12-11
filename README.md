# 老周 · 桌面对话数字人经典版

用麦克风和桌面上的数字人聊天。用户可以插话、用文字输入，也可以在同意后登记面孔，让设备在下次见面时叫出姓名、接着上次的话题聊。运行目标是 Mac 本地浏览器或配有触摸屏、USB 摄像头和扬声器的树莓派 4B。

这个版本来自 2026 年 11 月 28 日新角色建模之前的设备发布包。它用循环待机视频、六种嘴形和逐帧位置轨迹驱动角色，音频连续播放时更新口型。仓库自带当时设备上使用的真人老周待机画面、海报、六种嘴形和跟踪坐标。下载后可以离线查看同一个角色，播放一段声音即可看到嘴形跟着变化。

![真人老周的待机画面](assets/avatar/poster.jpg)

## 先看真人老周和说话口型

[下载 ZIP](https://github.com/xaod2271/laozhou-ai-classic/archive/refs/heads/main.zip)，解压后进入含有 README 的目录。电脑上有 Python 3 即可运行预览，无需安装依赖或填写 API 密钥。

```sh
python3 tools/preview_classic.py
```

打开 [真人老周离线预览](http://127.0.0.1:18770/)。点 **播放示例口型**，先用短促的合成元音观察嘴唇开合。要看整句中文的效果，点 **用本机音频试口型**，选择一段自己录的普通话 WAV 或 MP3。音频由浏览器本地读取，点击 **停止** 后嘴形收回，待机画面继续。预览复用正式页面的设备口型驱动。老周原来的克隆音色保存在原使用者的账号里，在线对话请配置你自己的音色。

如果用 Windows，启动命令也可写成 `py -3 tools/preview_classic.py`。要直接和老周聊天，请继续配置下方的完整应用。

## 在 Mac 上运行

使用 Python 3.13。在终端执行：

```sh
git clone https://github.com/xaod2271/laozhou-ai-classic.git
cd laozhou-ai-classic
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python tools/fetch_face_models.py
LAOZHOU_DEVICE=1 python -m uvicorn main:app --host 127.0.0.1 --port 18766
```

打开 [本地页面](http://127.0.0.1:18766/) 查看待机人物。需要会面识别时再在页面上点「开启见面识别」并允许摄像头。终端按 Control+C 停止。设备渲染模式在 Mac 和 Pi 上均可运行。下载的两个公开 OpenCV 模型首次安装合计约 39 MB，下载程序会核对文件摘要。

### 启用语音和在线对话

在首次运行对话前，进入项目目录，以当前用户运行以下命令创建私有配置，再用本地编辑器填写。已有配置时直接编辑。

```sh
(umask 077; test -e .env || cp .env.example .env)
chmod 600 .env
```

在 .env 内填入自己的 DASHSCOPE_API_KEY、适用的 DASHSCOPE_MODEL 及与这版 TTS 模型兼容、获授权使用的 DASHSCOPE_VOICE_ID。停止刚才的服务并使用下列命令重启，可继续打开同一个地址。

```sh
LAOZHOU_DEVICE=1 LAOZHOU_CONFIG="$PWD/.env" python -m uvicorn main:app --host 127.0.0.1 --port 18766
```

待机和本地视觉推理可离线运行。语音识别、语言模型和语音合成需要访问百炼，按使用者账号的服务条款和计费规则运行。访客的注册照片和特征在本机保存，参与对话的音频、文字和已启用的相关记忆会按功能发送给相应云服务。设备模式下 SQLite 默认在 `~/.local/share/laozhou/`，可用 `PEOPLE_IDENTITY_PATH` 指定位置。本服务按单设备本机访问设计。

## 树莓派与自定义人物

按[树莓派安装与运维说明](deploy/pi/README.md)构建设备包并运行。打包前先执行模型下载命令。树莓派本地服务默认监听 127.0.0.1:18866。硬件样机采用 Pi 4B、微雪 DSI 触摸屏、C270 和 USB 音频。

- 设备模式直接使用 `device/avatar/idle.mp4`、`mouth.png`、`track.json` 与 `assets/avatar/poster.jpg`。替换素材时需要相同人物、构图和坐标系。可用 `tools/build_device_avatar.py` 标定自己的真人素材，该可选工具还需要 PyAV。
- 如需把真人替换为原创几何机器人，仓库另外提供了 `tools/build_demo_avatar.py`。安装带 libx264 的 FFmpeg 后运行 `python tools/build_demo_avatar.py /tmp/laozhou-demo-assets`，传入新的输出目录即可复建。
- Mac 传统神经口型工作进程保留在 `backend/avatar/`。使用此路径需要单独准备有相应使用权的语音口型权重、人物素材以及 PyAV、SciPy、ONNX Runtime。上面的快速开始使用设备音频渲染路径。

## 复测

```sh
python -m unittest discover -s tests -v
python deploy/pi/check_models.py device/vision/face_models
python deploy/pi/build_release.py /tmp/laozhou-device.tar.gz
```

默认测试用合成图像、音频及模拟云端响应。要测试真人正样本，可把 `LAOZHOU_TEST_FACE` 指向自己获授权使用的一张清晰正脸。单元测试不会把它加入版本控制或上传。浏览器测试和真机长测见 `tests/` 与设备安装说明。

## 许可

原创应用代码和可选的几何机器人生成脚本采用 [MIT 许可证](LICENSE)。本次发布提供的真人画面和嘴部素材供随项目下载、运行及展示老周，见[角色素材说明](assets/avatar/使用说明.txt)。OpenCV 模型由使用者从上游下载，[来源、校验及各自许可证](device/vision/face_models/SOURCES.md)随项目提供。第三方口型权重和云端音色各有其自己的许可。
