# 树莓派设备安装与维护

目标为树莓派 4B、Raspberry Pi OS 64 位 Debian 13、系统 Python 3.13、Chromium 和 labwc 图形自动登录。生产界面、音视频素材、人脸模型、SQLite 和调度进程均在树莓派上运行。本地 HTTP 服务监听 127.0.0.1:18866。语音生成、大模型和联网转写依赖设备自身访问服务商。

## 离线安装和升级

在开发机从本项目根目录制作归档。准备 wheelhouse 时选用 CPython 3.13 Linux aarch64，并覆盖 requirements-device.lock 的全部哈希。通过 SSH 或移动介质传送生成物。建议通过独立可信渠道比对构建时输出的归档 SHA-256。

```sh
python3 -m pip --isolated download --index-url https://pypi.org/simple \
  --only-binary=:all: --require-hashes --platform manylinux2014_aarch64 \
  --platform manylinux_2_17_aarch64 --platform manylinux_2_28_aarch64 \
  --implementation cp --python-version 3.13 --abi cp313 --abi abi3 \
  -r requirements-device.lock -d /tmp/laozhou-arm64-wheels
python3 deploy/pi/build_release.py /tmp/laozhou-device.tar.gz --wheels /tmp/laozhou-arm64-wheels
```

在树莓派桌面用户的终端或 SSH 会话运行下列命令。归档路径可改为实际接收位置。每次使用新的解压目录，保证新旧文件分开。

```sh
stage=$(mktemp -d "$HOME/laozhou-install.XXXXXX")
tar -xzf "$HOME/laozhou-device.tar.gz" -C "$stage"
"$stage/laozhou/deploy/pi/manage" install
device="$HOME/.local/share/laozhou/current/deploy/pi/manage"
"$device" status
```

安装器先校验逐文件 SHA-256，在用户目录创建按依赖锁版本隔离的 Python 环境，然后切换 release。离线包使用随包的 PyPI wheel。仅源码包安装依赖需要网络和 python3-venv。运行环境可重复使用，旧版本目录可用来恢复。后台定时器和服务在用户会话启动，推理所需的数据随设备登录自动加载。安装或升级不需要重启整机。

## 本地云端凭据

首次安装会创建权限为 0600 的 ~/.config/laozhou/device.env。用设备上的编辑器填入自己的 DASHSCOPE_API_KEY、DASHSCOPE_VOICE_ID，按项目需要可填 DASHSCOPE_MODEL。文件内容只保存在目标设备。保存后执行以下命令。

```sh
systemctl --user restart laozhou-backend.service
curl --noproxy '*' -fsS http://127.0.0.1:18866/api/ready
```

ready=true 表示设备本地资源检查成功。cloud_configured=true 仅表示必需配置存在。云端连通性、余额和模型响应需要单独进行实际交互验收。人员资料和已获同意的记忆保存在 ~/.local/share/laozhou/identity.sqlite3；应用更新和版本回退保留该文件。升级发生不兼容数据库变更之前，应使用 SQLite 在线备份或关停服务后执行一致备份。

## 预览、上电自启和回退

在已经启动的 labwc 图形会话中，系统用户服务需要取得该会话实际的 WAYLAND_DISPLAY。若现有桌面从未将它导入，可在树莓派桌面的终端执行 systemctl --user import-environment WAYLAND_DISPLAY。专用登录脚本会自动完成导入。

```sh
device="$HOME/.local/share/laozhou/current/deploy/pi/manage"
"$device" preview
"$device" enable-kiosk
```

preview 立即打开专用 Chromium 档案。enable-kiosk 为桌面账户安装可恢复的下次登录启动脚本。树莓派厂商默认 rpd-labwc 会合并系统脚本，仍可能拉起面板和文件管理器。切换为专用登录会话可让这两项退出开机启动链。先确认软件包和预览验收通过，再执行一次：

```sh
sudo /usr/bin/python3 "$HOME/.local/share/laozhou/current/deploy/pi/graphical-session" enable "$(id -un)"
```

此命令为 LightDM 增加 laozhou-device 会话，将原配置完整备份到 /var/lib/laozhou-device-session/lightdm.original，并修改现有桌面账户的自动登录会话名称。设备下一次图形登录使用普通 labwc，仅运行账户自己的启动脚本，启动本地海报、专用界面和屏幕键盘。当前会话、SSH 和用户浏览器资料均可继续使用。升级时无需重复设置。若现场另行修改了 LightDM 配置，恢复工具会保留备份并报告冲突。

```sh
"$device" logs
"$device" status
"$device" rollback
```

rollback 切回上一健康 release 并在后台就绪后重开运行中的专用界面。首次安装只有一个版本。需要还原通用桌面时，先还原系统登录选择，再恢复用户脚本：

```sh
sudo /usr/bin/python3 "$HOME/.local/share/laozhou/current/deploy/pi/graphical-session" disable "$(id -un)"
"$device" disable-kiosk
```

需要停用后台服务时执行 systemctl --user disable --now laozhou-health.timer laozhou-backend.service。恢复可重新执行 install。以上操作均保留本地身份与记忆。

## 诊断与模型复测

status 输出本机就绪项目、当前 USB 音频节点、摄像头路径、CPU 温度、供电/降频标记以及可用内存和磁盘。如有进程异常，systemd 将重新启动。后台连续三次主动健康探针失败会触发服务重启。日志可用 journalctl --user -u laozhou-backend -u laozhou-kiosk -u laozhou-health 查看。长期运行质量须通过真机计时检查丢帧、温度、内存及音频连续性。

```sh
release="$HOME/.local/share/laozhou/current"
"$release/.venv/bin/python" "$release/deploy/pi/check_models.py" "$release/device/vision/face_models"
```

该检查在随机用户、姓名、摄像头、真实照片和身份数据库均无需参与的条件下，用程序构造的画面与几何坐标执行两套 ONNX 模型。成功输出空场景检测数 0、特征维数 128 与接近 1 的自身相似度。实际识别率仍需本人同意后多次独立入镜测量。模型和许可详见 device/vision/face_models/SOURCES.md。系统图形会话及输入法参考 [labwc 配置说明](https://labwc.github.io/labwc-config.5.html)以及 [树莓派屏幕键盘项目](https://github.com/raspberrypi-ui/squeekboard)。

## 24 小时运行记录

```sh
device="$HOME/.local/share/laozhou/current/deploy/pi/manage"
"$device" start-soak
"$device" soak-status
```

每分钟记录一次 UTC、开机标识、单调时间、CPU 区间占用、温度、可用内存、后端及前台进程组内存、供电降频标志、磁盘空间，以及本地就绪探针。系统提供 V3D 忙碌率计数时记录 GPU 占用，缺失项为 null。每轮默认持续 24 小时，日志为 ~/.local/state/laozhou/soak.jsonl，最多 4 个 1 MiB 文件。采样不录音录像。整机重启会结束本轮测量，重新 start-soak 可在相同日志中凭 boot_id 区分轮次。可用 stop-soak 提前结束。CPU 的第一行没有上一时间窗口，内存的 basis 字段区分 cgroup 值与可见进程 PSS 之和。
