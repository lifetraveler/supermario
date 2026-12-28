# ok-script 二次开发：多窗口 + 多 ADB 并行改造方案

> 目标：基于本项目（supermario，基于 ok-script 框架）的代码与架构经验，改造框架支持**多窗口（Windows 原生游戏）与多 ADB 设备（模拟器/真机）同时并行运行**。
> 本文分两部分：①现状单目标架构分析与改造方案；②本项目沉淀的全部开发经验文档索引与要点。

---

## 第一部分：现状架构总结

### 1.1 框架支持的连接类型

ok-script 框架本身支持三类目标，本项目当前只启用了 ADB：

| 类型 | 配置块 | 说明 |
|---|---|---|
| Windows 原生窗口 | `config['windows']` | `exe` / `hwnd_class` / `top_hwnd_class` / `interaction` / `capture_method` / HDR / 后台截图 |
| Android（模拟器/真机） | `config['adb']` | `packages`；MuMu 可用原生截图与输入（nemu_ipc），其余走 ADB |
| 浏览器游戏 | `config['browser']` | `url` / `nick` / `resolution` |

三者至少配置一种，可同时配置多种。本项目 `src/config.py` 只配置了 `'adb': {'packages': ['com.got.china']}`，`browser` 被注释，`windows` 块不存在（框架能力在，项目未启用）。

### 1.2 配置的作用：启动时发现并锁定唯一操作对象

运行时模型（`.venv/Lib/site-packages/ok/device/DeviceManager.py`）：

1. **枚举候选**：`DeviceManager.device_dict` 汇总所有可选目标——
   - PC 窗口：`update_pc_device()` 按 `exe`/`title`/`hwnd_class` 枚举，key 为 `pc` / `pc_*`；
   - ADB 设备：`refresh_phones()` / `refresh_emulators()`，key 为 imei/serial；
   - browser：key 为 `browser`。
2. **匹配与持久化选中**：GUI 中用户选中一个设备 → 写入 `Config("devices", {'preferred': '', 'pc_full_path': '', 'capture': ..., 'selected_exe': '', 'selected_hwnd': 0, 'interaction': ''})`。窗口查找用 `exe_names` + `selected_hwnd` + `hwnd_class`（`find_hwnd`，DeviceManager.py:240-243）。
3. **运行期唯一绑定**：一切操作经过 `self.device`（property，DeviceManager.py:727-738）——只有一个 `preferred` 设备、一个 `capture_method`、一个 `interaction`。`device_connected()` 也只检查 preferred。启动控制器在无选中时报 `'No game selected!'`（start_controller.py:290）。

结论：**配置 = 发现与匹配规则；GUI 选择 = 锁定单一操作对象；之后整个脚本生命周期所有截图/点击都只针对这一个窗口或设备。** 框架不支持同时操作多个对象。

### 1.3 单目标绑定的关键代码点

| # | 位置 | 现状 |
|---|---|---|
| 1 | `DeviceManager._device` / `capture_method` / `interaction` | 各只有一个实例 |
| 2 | `devices` 持久化 config：`preferred` / `selected_hwnd` / `selected_exe` | 单选字段 |
| 3 | `og` 全局单例（`og.my_app` / `og.executor` / `og.device_manager`） | 所有 Task 通过全局 og 访问设备 |
| 4 | `supported_resolution` 校验、`start_controller` 启动检查 | 按唯一 capture 检查 |
| 5 | 输入通道 `PynputInteraction`（全局鼠标键盘）/ `PostMessageInteraction`（窗口消息）/ `ADBInteraction` | Pynput 天然全局互斥 |
| 6 | 截图通道 BitBlt（需窗口可见）/ WGC（可后台）/ DXGI / nemu_ipc / ADB | 单窗口假设 |
| 7 | UnifiedQueue 多账号轮转（`QueueTaskBase`） | **同一 ADB 环境里** `adb_stop_package` → `adb_start_package(package, user_id)` 切 Android user 分身，串行，非并行多设备 |

### 1.4 多开改造方案

```mermaid
flowchart LR
    subgraph 旧架构（单目标）
    A1[config] --> B1[DeviceManager 单例] --> C1[preferred 单选] --> D1[唯一 capture+interaction] --> E1[og 全局] --> F1[Task]
    end
    subgraph 新架构（多实例）
    A2[config 多 target] --> B2[DeviceInstance xN<br/>每实例独立 device/capture/interaction/config] --> C2[实例调度器<br/>每实例一线程+队列] --> D2[Task 构造注入所属实例<br/>API 不变]
    end
```

改造点：

1. **DeviceManager 实例化**：拆出 `DeviceInstance`（或允许多个 DeviceManager），每实例持有 `{device_type, address/hwnd, capture_method, interaction, config, device_dict}`。key 为 adb serial 或 hwnd。
2. **Task 上下文解耦**：Task 基类当前经全局 `og` 拿 device/capture——改为构造/注册时注入所属实例。`self.click` / `self.wait` / `self.adb_shell` / `self.get_box_by_name` 等 API 不变，业务任务代码零改动。
3. **调度层**：每实例一个执行线程 + 独立任务队列；上层全局调度器管理实例间的排队/负载。本项目已有 `src/scheduler/task_queue.py`（事件驱动循环，见 1.5 经验索引）可直接按实例实例化。
4. **GUI**：设备列表多选 / 实例卡片，每实例独立启停、独立日志（log 按实例分文件）。
5. **adb serial 隔离**：确认所有 shell 调用走 `shell_device(device, ...)` 且 device 来自实例——现在 `DeviceManager.shell()` 用 `self.device`（全局），改造后必须传实例的 device，adb 命令均需 `-s <serial>`。
6. **输入通道选择**：多窗口并行时禁用 Pynput（全局鼠标键盘互斥），改用 PostMessage（后台消息）或每窗口独立 WGC+消息；ADB 并行无此限制。
7. **截图通道**：多窗口用 WGC / DXGI 每窗口独立实例；BitBlt 要求窗口前台可见，不适合多开。MuMu 用 nemu_ipc 按模拟器实例端口区分。
8. **共享资源**：OCR 模型、模板缓存（coco 特征图）跨实例只读共享；`screenshots_folder` 按实例分子目录。
9. **全局事件与暂停**：`communicate` 事件总线、`executor.pause()`、`HwndWindow` 的 `pos_valid` 暂停逻辑是全局的，多实例会串台，需按实例隔离（每实例独立 executor 与事件）。
10. **分阶段实施**：
    - 阶段一：多 ADB 设备并行（冲突面小，纯 serial 隔离；`refresh_phones` 已能枚举多设备，主要改绑定与调度）。
    - 阶段二：多窗口并行（受 PostMessage 兼容性限制，先验证目标游戏是否接受后台消息）。
    - 阶段三：混合目标 + GUI 多实例管理。

风险清单：

- 模拟器多开：MuMu 多实例 adb 端口不同，`refresh_emulators` 枚举逻辑需适配多端口。
- 窗口类匹配：多个同 exe 窗口时 `selected_hwnd` 匹配策略要改成按实例持久化。
- UnifiedQueue 现有"同一环境切 user 分身"逻辑保留，可作为单设备多账号方案与多设备方案并存。
- Resolution check（`start_controller`）：每实例独立校验，避免一个实例分辨率失败阻塞其他。

---

## 第二部分：本项目开发经验文档索引

以下文档均可直接复制到新项目使用，按用途分类：

### 2.1 框架学习（讲透 ok-script 基类，二次开发必读）

| 文档 | 内容 |
|---|---|
| `docs/4.DEV_EXAMPLE.md` | **最重要**。逐段讲解 ok-script `BaseTask` 基类全部能力：点击、识别、等待、OCR、滑动、暂停、ADB（`adb_shell`/`is_adb`/`is_browser`）、场景等待、Debug 框、日志。含分辨率适配（1080×1920 等比缩放）与能力对照表 |
| `.agents/skills/ok-script-tasks/SKILL.md` | 创建/修改自动化任务类的技能规范：BaseTask 一次性任务、TriggerTask 后台任务、任务配置 UI 元数据、注册到 app config、自定义 ok_tasks 脚本、中英双语 |
| `.agents/skills/ok-script-tasks/references/task-api.md` | ok-script Task API 参考（核心类、方法签名） |
| `.agents/skills/ok-script-tasks/references/templates.md` | 任务模板代码（最小一次性任务等） |

### 2.2 项目架构与设计

| 文档 | 内容 |
|---|---|
| `docs/2.SCENE_ARCHITECTURE.md` | 场景架构设计：场景识别、元素组织、任务分层 |
| `docs/1.BENBEN_RESOURCES.md` | 场景与任务资源拆解方法论（场景识别、UI 元素识别、任务设计、扩展方法） |
| `docs/DESIGN.md` | 需求设计文档 + 设计决策记录表（C-00x 编号，含变更原因与风险，如"去特征匹配改 resource_id bbox"、"Mica 透明背板与 WebEngine 黑条"等实战坑） |
| `docs/PROJECT_REQUIREMENTS.md` | 需求归档（只追加不覆盖），每个任务的原始需求、变更点、验证结论、遗留风险——**最完整的实战经验库**，含 ADB 多 user 分身启动、队列轮转、OCR 兼容千分位、特征模板真机验证教训等 |
| `src/sg/tasks/设计说明.md` | 队列调度（Queue Task）设计说明 |
| `.agents/plans/scheduler-event-driven.md` | TaskQueue 调度循环优化开发计划：固定轮询 → 事件驱动、消除 O(N²)；配套 `scheduler-event-driven-CHANGELOG.md` |

### 2.3 任务需求文档范例（新任务需求怎么写）

| 文档 | 内容 |
|---|---|
| `src/sg/tasks/daily/ClaimMailRewardTask-需求文档.md` | 消息中心领奖任务需求文档范例 |
| `src/sg/tasks/league/LeagueTechDonateTask-需求文档.md` | 联盟捐献任务需求文档范例 |

### 2.4 元素与标注规范

| 文档 | 内容 |
|---|---|
| `src/sg/element/readme.md` | 元素对象目录组织（city=主校界面等领域分类） |
| `.agents/skills/coco-to-elements/SKILL.md` | 根据 `coco_annotations.json` 的 categories 生成 `elements.py` 的 SceneElement 常量（UI 标注 → 代码同步） |
| `src/config.py` 中 `template_matching` | coco 特征 json + 默认偏移/阈值配置方式 |

### 2.5 工程化（构建、打包、发布、文档站）

| 文档 | 内容 |
|---|---|
| `docs/getting-started.md` | 快速开始：从模板创建仓库 |
| `docs/configuration.md` | 应用与运行目标配置（windows/adb/browser 三类、分辨率、OCR 配置） |
| `docs/documentation.md` | 文档网站构建（mkdocs） |
| `docs/release.md` | 打包与发布：win32 安装包、launcher 包、sha256；**含大量实战坑**：Rust edition2024 要求、git 协议被代理断连用 codeload、repo 必须 git+tag、requirements 裁剪导致 QtWebEngine 缺失的 ModuleNotFoundError、入口惰性初始化修复 |
| `docs/tasks.md` | 任务开发说明（一次性任务/后台触发任务示例位置） |
| `.agents/skills/deploy/SKILL.md` | 部署技能规范 |
| `.agents/skills/initialize-ok-script-app/SKILL.md` | 初始化 ok-script 应用技能 |
| `.agents/skills/ok-script-codegen/SKILL.md` | 代码生成技能 |
| `.agents/skills/ok-script-i18n/SKILL.md` | 中英双语 i18n 技能 |

### 2.6 其他

| 文档 | 内容 |
|---|---|
| `docs/superpowers/specs/2026-09-26-session-bootstrap-design.md` | session-bootstrap 技能规格（会话引导设计） |
| `README.md` / `README_en.md` | 项目定位说明 |
| `src/sg/test.py` | ADB 多用户启动游戏辅助脚本（手工工具，未纳入任务框架） |

### 2.7 建议的复制清单（最小集合）

新项目启动必带：

1. `docs/4.DEV_EXAMPLE.md` —— 基类能力全解
2. `.agents/skills/ok-script-tasks/`（SKILL.md + references/）—— 任务开发规范与 API
3. `docs/configuration.md` + `src/config.py` 作配置参考
4. `docs/PROJECT_REQUIREMENTS.md` 的条目格式（需求→变更→验证→风险 归档法）作为新项目的过程记录模板
5. `docs/2.SCENE_ARCHITECTURE.md` + `docs/1.BENBEN_RESOURCES.md` —— 场景/元素/任务拆解方法论
6. `docs/release.md` —— 打包发布坑位清单
7. `.agents/plans/scheduler-event-driven.md` + `src/sg/tasks/设计说明.md` —— 调度器设计（多实例化的直接改造对象）
