# 打包与发布

## 发布相关文件

- `.github/workflows/build.yml`：监听 `v*` tag，运行测试、同步更新文件、打包并创建 GitHub Release。
- `pyappify.yml`：定义应用名称、入口、图标、Python 版本和更新仓库。
- `pyproject.toml`：定义 Qt、Web 和文档依赖 profile。
- `requirements.txt`、`requirements-web.txt`：由 TOML profile 编译的安装锁定文件。
- `deploy.txt`：定义同步到独立更新仓库的文件。
- `.github/workflows/mirrorchyan_*.yml`：可选的 Mirror酱上传和更新日志工作流。

## 修改构建工作流

首次发布前，根据自己的项目修改 `.github/workflows/build.yml`：

- 更新 Git 用户信息。
- 更新源码库和更新库地址。
- 更新安装包名称和 Release 下载链接。
- 配置工作流需要的 GitHub Actions Secrets。
- 删除不使用的 CNB、网盘或其他模板专用内容。

## Mirror酱

### 接入 Mirror酱

保留并修改：

- `.github/workflows/mirrorchyan_uploading.yml`
- `.github/workflows/mirrorchyan_release_note.yml`

更新其中的 `owner`、`repo`、`mirrorchyan_rid` 和安装包文件名，保留 `build.yml` 中触发这两个工作流的步骤，并配置 `MirrorChyanUploadToken`。

### 不接入 Mirror酱

删除两个 MirrorChyan workflow 文件，并删除 `build.yml` 中的 `Trigger MirrorChyanUploading` 步骤。

## 推送版本 tag

提交并推送初始化结果，再创建符合 `v*` 规则的 tag：

```bash
git add .
git commit -m "Initialize project"
git push origin HEAD
git tag v0.1.0
git push origin v0.1.0
```

GitHub Actions 会运行测试、打包 EXE，并创建对应的 GitHub Release。发布前再次搜索 `.github/workflows`，确认没有遗留的模板仓库地址、项目名或未配置的 Secrets。

修改依赖后，使用项目虚拟环境重新编译锁定文件：

```powershell
python -m piptools compile --extra qt --strip-extras --no-header --output-file requirements.txt pyproject.toml
python -m piptools compile --extra web --strip-extras --no-header --output-file requirements-web.txt pyproject.toml
python -m piptools compile --extra docs --strip-extras --no-header --output-file requirements-docs.txt pyproject.toml
```

Qt 锁定文件使用 `--no-deps` 安装。编译完成后，删除生成的 `pyside6` 和
`pyside6-addons` 条目，但保留 `pyside6-essentials`，避免 Fluent Widgets
重新引入未使用的完整 PySide6 组件。

## 本地打包（复刻 CI 流程）

不推 tag 也能在本地产出与 GitHub Release 一致的安装包。前置条件：Node.js + pnpm、Rust stable（≥1.85，crates 依赖 edition2024）、Git、约 20 GB 磁盘空间（Rust target + 三份 data 副本）。

### 步骤

1. 克隆 pyappify 源码并 checkout 最新稳定 tag（本仓库验证时为 v1.2.4）：

   ```bash
   git clone https://github.com/ok-oldking/pyappify.git ../pyappify-src
   git -C ../pyappify-src checkout v1.2.4
   ```

2. 拷贝配置与图标到 pyappify 源码树：

   - `pyappify.yml` → `../pyappify-src/src-tauri/assets/pyappify.yml`
   - `icons/` → `../pyappify-src/src-tauri/icons/`

3. 按 pyappify-action 的逻辑打补丁：

   - `src-tauri/tauri.conf.json`：字符串 `"pyappify"` → `"supermario"`、`"0.0.1"` → pyappify 版本号（去 `v` 前缀），`mainBinaryName` 设为应用名。
   - `src-tauri/Cargo.toml`：`name = "pyappify"` → `name = "supermario"`。
   - `src-tauri/build.rs`：`pyappify.yml` 配了 `uac: true` 时，把 `const UAC: bool = false;` 改为 `true`。
   - `package.json`：`pnpm.onlyBuiltDependencies` 加入 `"esbuild"`。

4. 编译 launcher：

   ```bash
   pnpm install --no-frozen-lockfile
   pnpm tauri build   # 产物: src-tauri/target/release/supermario.exe
   ```

5. 准备 profile 数据并出安装包（对每个 profile 重复）：

   ```bash
   # 把 launcher 放到独立目录，构建目录布局必须是 <root>/supermario.exe + data/
   ../pyappify-src/src-tauri/target/release/supermario.exe -c setup -p <Profile>
   # setup 产物在 ./data/，整目录拷到 ../pyappify-src/src-tauri/data
   pnpm tauri bundle  # 产物: src-tauri/target/release/bundle/nsis/supermario_<ver>_x64-setup.exe
   ```

   三个 profile 依次执行：China → Web → Global（每次 setup 前把 `data/apps/supermario/app.json` 的 `current_profile` 改成目标 profile）。

### 踩坑记录

- **Rust 版本**：crates（如 `block-buffer 0.12`）已要求 edition2024，Cargo < 1.85 直接报 `feature 'edition2024' is required`。scoop 装的 rust 可能停留在旧版，用独立安装的 Rust 1.98+ 并前置其 bin 目录到 PATH。注意 bash 里 `/c/...` 风格的 PATH 前置对 shim 解析不生效，要用 `C:\\...` 风格并 `hash -r`。
- **GitHub git 协议经代理不通**：本机代理（172.16.100.254:7893）对 `git-upload-pack` 端点间歇性连接重置，`git ls-remote`、`git clone` 卡死或超时，但 codeload/api 端点正常。pyappify 的 launcher 内嵌 libgit2 同样受影响，`-c setup` 会卡在 "Attempting to clone"。对策：等待窗口期重试，或先用 `https://codeload.github.com/<owner>/<repo>/tar.gz/refs/tags/<tag>` 下载 tarball，解压到 `data/apps/supermario/repo` 后 `git init` + commit + `git tag`，launcher 检测到合法 repo 会走 fetch 分支跳过 clone。
- **repo 必须是合法 git 仓库且带版本 tag**：手工放置的源码目录若不是 git 仓库，setup 会删除重新 clone；`app.json` 的 `current_version` 取自 repo 的 tag，手工造 repo 后需要手动把 `app.json` 里 `current_version` 补成 tag 名。
- **安装包内 repo 的 tag 必须与远程一致**：launcher 启动时会 fetch 远程并做 auto-update 对齐；若包内 tag 与远程同名但指向不同 commit（如本地临时打的修复 tag），首次启动会把 repo/working 强制重置到远程 commit，本地修复随之丢失（表现为打好的包一启动就报依赖错误）。修复代码必须推远程并打**新** tag（如 v1.0.1），setup 用 `--setup-version v1.0.1` 锁定版本后重打包。setup 走 git 协议卡代理时，可从本地 dev repo `git clone` 构造 launcher repo（`remote set-url origin` 指回 GitHub），launcher 检测到合法 repo 即跳过网络 clone。
- **requirements 裁剪与入口 import 冲突**：Qt 锁定文件删除 `pyside6`/`pyside6-addons` 后，`QtWebChannel`/`QtWebEngine*` 模块在打包环境缺失。入口 `main.py`/`main_debug.py` 曾无条件 `from src.ui.HtmlExplorerTab import _ensure_webengine_runtime` 导致打包版首次启动即 `ModuleNotFoundError` 退出。已改为 try/except 惰性初始化（HtmlExplorerTab 在 `src/config.py` 的 custom_tabs 中是禁用状态）。以后若启用 HtmlExplorerTab，需把 `pyside6-addons` 加回 requirements 并重打全部 profile 的包。
- **NSIS 首次下载可能报 `拒绝访问 (os error 5)`**：Tauri 从 GitHub 下载 NSIS 3.11 到 `%LOCALAPPDATA%\tauri\` 时偶发失败。缓存目录已完整时直接重跑 `pnpm tauri bundle` 即可（Rust 产物已编译好，bundle 阶段只需几十秒）。
- **pnpm 锁文件不匹配**：改过 `package.json` 后 `pnpm install` 会报 `ERR_PNPM_LOCKFILE_CONFIG_MISMATCH`，加 `--no-frozen-lockfile`。
- **setup 的 pip 源**：launcher 按系统 locale（zh-CN）自动选 `https://mirrors.aliyun.com/pypi/simple/`，无需额外配置。

### 产物清单

打包完成后的 `pyappify_dist/` 与 CI Release 一致：

- `supermario-win32-<Profile>-setup.exe`：每个 profile 一个完整安装包（内置 Python + 依赖，离线可用）。
- `supermario-win32.zip`：轻量 launcher 包（约 5 MB），用户首次启动时在线安装。
- `win32_sha256.txt`：launcher exe 的 sha256。
