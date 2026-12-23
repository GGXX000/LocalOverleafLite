# LocalOverleaf Lite

一个只绑定本机 `127.0.0.1` 的简易 Overleaf 替代工具：本地保存项目、编辑 TeX 源码、管理图片和参考文献，手动编译并在右侧预览 PDF。

## 启动

1. 先检查环境：

   ```bash
   ./setup.sh
   ```

如果已安装 Tectonic 或其他受支持的 LaTeX 编译器，`./setup.sh` 会显示环境可用，不需要 Overleaf 会员或额外安装 BasicTeX。

2. 如果以后在另一台电脑上运行，且提示没有 LaTeX 编译器，并且希望用 Homebrew 自动安装 BasicTeX：

   ```bash
   ./setup.sh --install
   ```

   安装后重新打开终端，再运行一次 `./setup.sh`。首次安装可能需要几分钟，并会安装 `latexmk` 与常用 LaTeX 扩展包。

3. 启动网页：

   ```bash
   ./run.sh
   ```

4. 浏览器打开 [http://127.0.0.1:8765](http://127.0.0.1:8765)。如果 8765 端口已被占用，可以使用 `LOCAL_OVERLEAF_PORT=8766 ./run.sh`。

### macOS 双击启动

在 Finder 中双击项目里的 `LocalOverleaf Lite.app`，即可在后台启动服务并自动打开浏览器，不需要手动输入命令。这个启动器会让 macOS 的 Terminal 在后台承载稳定的 `app.py` 服务，并自动隐藏 Terminal 窗口，不启动开发用的热重载窗口。第一次运行若 macOS 询问是否允许控制 Terminal，请选择允许。也可以双击 `start_localoverleaf.command` 作为备用启动方式。

需要停止服务时，双击同目录下的 `stop_localoverleaf.command`。如果 macOS 第一次阻止打开 `.app` 或 `.command`，请右键文件并选择“打开”。

## 工作方式

- 默认导入项目保存在 `data/projects/<project-id>/files/`，服务重启后仍可从“我的项目”打开；旧版本的 `data/jobs/` 会在首次启动时迁移。
- “打开本地项目文件夹”会弹出系统文件夹选择器，并创建一个直链项目：只在 `data/projects/<project-id>/project.json` 保存本地目录路径，不复制源码。网页中的保存、重命名、删除和上传文件会直接作用于该本地目录；删除直链项目只移除工作台记录和编译缓存，不删除原目录。系统选择器不可用时，网页会回退为手动输入绝对路径。
- 浏览器文件选择框不会向网页暴露原始绝对路径，因此 ZIP / 文件上传仍是导入副本；如果希望直接回写原文件，请使用“打开本地项目文件夹”并输入绝对路径。
- 工作区左侧是文件树，中间可编辑 `.tex`、`.bib`、`.sty`、`.cls` 等文本文件，右侧显示上一次成功编译的 PDF。
- 点击文件树中的 PNG/JPG/SVG 图片或项目内 PDF，右侧会直接预览对应资源；点击源码文件时恢复编译 PDF 预览。
- 源码修改会自动保存，但不会实时编译；点击顶部“编译”或按 `Cmd/Ctrl+Enter` 后才生成新的 PDF。
- `latexmk` 可用时优先使用它；如果只有 Tectonic，则使用 Tectonic 的自动多轮编译和 BibTeX 支持；两者都会自动处理参考文献更新。
- 如果只有 `pdflatex`/`xelatex`/`lualatex`，程序会自动运行 LaTeX、BibTeX 和后续两轮 LaTeX。
- 每次编译使用独立的 `data/projects/<project-id>/builds/<compile-id>/` 快照保存源码副本、日志和辅助文件。编译结束后，程序自动清理较旧的已完成快照，至少保留最近三次、当前预览和最近一次编译所需的记录；未完成或无法识别的记录会保留。旧快照清理后无法通过本程序恢复其中的历史源码和日志。
- 编译成功后，最终 PDF 会写回项目文件目录，与主 TeX 文件保持同级（例如 `main.tex` 对应 `main.pdf`），网页预览和项目 ZIP 都使用该文件。直链项目会直接写回用户选择的本地目录；普通导入项目会写回 `data/projects/<project-id>/files/`。清理编译快照不会删除这些项目原件。
- 可新建空白项目、导入 ZIP、上传额外文件、创建文件夹、重命名文件、删除文件，并下载整个项目 ZIP。
- 项目卡片和项目工作区都提供“删除项目”。普通导入项目会删除 `data/projects/<project-id>/` 下的项目记录、源码、图片、参考文献和所有编译缓存；直链项目只删除项目记录和编译缓存，不删除直链目录。当前版本使用文件系统 JSON 持久化，而不是 SQLite 数据库，因此不会留下孤立的数据库记录。
- 上传限制为 200 MB，ZIP 解压后限制为 400 MB；ZIP 路径会进行目录穿越检查。
- Tectonic 不支持 EPS。对 supplied IEEE/JBHI 模板，程序只在隔离的任务副本中禁用宽度为 0 的 `logo.eps` 页眉引用，不会修改上传 ZIP。

## 注意事项

这是本机轻量工具，不是完整的多人协作 Overleaf。它没有账号、实时协作、版本控制或云同步功能。服务只监听 `127.0.0.1`，不要改成公网地址；不要上传来源不明的 TeX 项目。编译时不启用 shell escape。

`data/` 包含本地项目、编译快照和日志，已被 Git 忽略，不会随源码提交。

如果编译失败，先看网页中的完整日志。常见原因是缺少 TeX Live 宏包，此时可在终端使用 `tlmgr install <package-name>` 安装缺少的宏包，然后重新编译。
