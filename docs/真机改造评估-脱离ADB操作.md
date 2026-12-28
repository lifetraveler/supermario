# 真机改造评估：脱离 ADB 的操作与复用现有脚本

> 日期：2026-11-23
> 背景：现有脚本基于 ok-script，通过 ADB 驱动安卓模拟器/真机（点击、滑动、截图）。目标：真机上不走 ADB 完成输入，同时复用现有任务脚本，仅替换设备操作层。

---

## 1. 现状架构

```
PC (ok-script)
├── 截图        adb screencap（MuMu 走原生加速，真机走 adb，2~5 FPS）
├── 输入        adb shell input tap/swipe
├── 识别        OpenCV 模板匹配（.tmp_*.png）+ PaddleOCR v5 ONNX（OpenVINO CPU 推理）
└── 任务层      src/sg/tasks/*、scene_detector、gather_searcher
                （只调 ok-script 抽象 API：click / swipe / frame，不直接摸 adb）
```

关键事实：

- ok-script 的 OpenCV 不随框架打包，需自装变体（`opencv-python-headless` 等）。
- OCR 与 OpenCV 无关，是独立 ONNX 推理（`onnxocr-ppocrv5`）。
- ok-script 无条件依赖一组 Windows-only 包（`comtypes`、`pywin32`、`pycaw`、`ok-d3dshot`、`pydirectinput`、`mouse`），脚本整体移植到手机端不可行。

---

## 2. 手机端输入驱动方式对比

| 方案 | 机制 | 部署 | 实时性 | 反作弊风险 | 备注 |
|---|---|---|---|---|---|
| **uiautomator2** (atx-agent) | 设备端 agent，PC 经 HTTP 调 uiautomator 注入事件 | 首次 adb 安装，之后端口转发 | 快（毫秒级） | 低（Instrumentation 层） | Python 生态，与现脚本同语言 |
| **minitouch** | 设备端 socket 服务注入触摸事件 | adb 推送一次 | 最快，支持多点 | 低 | 需匹配 ABI 的二进制 |
| **AutoX.js / Hamibot** | 无障碍服务，设备端 HTTP/文件通道接指令 | 装 APK + 手动授权 | 快 | **高**（游戏易检测无障碍） | 运行期完全脱离 adb |
| **scrcpy-server / ws-scrcpy** | 视频流 + 事件双向 socket | adb push 一次 | 极低延迟 | 低 | 一套同时解决截图与输入 |
| **adb over WiFi** | 仍是 adb | 零改动 | 慢 | 同现况 | 只解决"不插线"，不解决速度 |

---

## 3. 核心判断：截图才是瓶颈

`adb exec-out screencap` 真机通常 **2~5 FPS**，直接决定任务节奏上限。只换输入不换截图，整体速度不变。

截图的免 adb 替代：

- **minicap**：设备端 native 截屏，JPEG 推流，约 30 FPS。
- **scrcpy 视频流**：H.264 解码拿帧，延迟最低，且 scrcpy-server 可同时接管输入（一套解决两半问题）。

---

## 4. 改造方案（按推荐排序）

### 方案 A：无线 adb（保底，改动最小）
真机 `adb tcpip 5555` + connect。零代码改动，只解决不插线，不解决速度。

### 方案 B：uiautomator2 + minicap（推荐）
- 输入 → uiautomator2，截图 → minicap。
- 改动集中在 ok-script device 层 / `src/config.py` 的 `adb` 配置对应后端。
- 任务逻辑（`src/sg/tasks/*`、scene_detector、gather_searcher）**完全不动**——它们只依赖 ok-script 抽象 API。

### 方案 C：ws-scrcpy（收益最大）
capture + input 都走 scrcpy 的 socket，改造集中，延迟最低，但接入工作量最大。

### 不推荐
- 无障碍类方案（AutoX.js/Hamibot）：需先确认目标游戏不检测无障碍服务，风险不可控。
- 脚本整体移植到 OpenMinis/手机端：ok-script 的 Windows-only 依赖 + OpenVINO + PySide6 在端侧容器跑不了。

---

## 5. 改造评估结论

| 维度 | 评估 |
|---|---|
| 可行性 | **可行**，输入层有成熟免 adb 通道（uiautomator2/minitouch） |
| 复用范围 | 任务层 100% 复用；替换范围仅 ok-script device 层（capture + interaction） |
| 真正瓶颈 | **截图帧率**，必须随输入一起换（minicap/scrcpy），否则速度不变 |
| 工作量 | 方案 A ≈ 0；方案 B 中等（device 层适配 + 真机验证）；方案 C 最大 |
| 风险 | 模板匹配分辨率适配（真机分辨率/密度与模拟器不同）；OCR CPU 推理速度 |

---

## 6. 下一步：10 分钟验证

1. 真机安装 uiautomator2：`python -m uiautomator2 init`
2. 实测 `d.click()` 延迟与 `d.screenshot()` 帧率
3. 确认速度达标后，再动 ok-script 的 device 层（方案 B）
