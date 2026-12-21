# V3 群文件与隔离 Python 工作区

## 开启范围

群文件默认关闭。服务端使用 Python 3.11 和项目的 `v3-files`、`v3-sandbox` 扩展依赖。启动时在原有参数上加 `--native-read --files --sandbox --workspace --workspace-workers 1`。图像预览需要支持图像输入的连接与 `--vision`，计算出图还需 `--charts`。缺少本地 Docker 或镜像时，显式指定工作区的启动会失败。仅开启 `--sandbox` 时使用 Monty。

`--files` 只在创建单群演练库时初始化群开关与指定成员权限。已有群由管理员开启 `files` 并单独授予 `files.read`。发送生成物另需 `files.send`。引用同群他人的材料还需 `history.read`，上传者的授权仍须有效。执行计算需 `sandbox.run`，出图需 `charts.draw`，外查仍走原有权限和配额。

Windows 设备使用 `--media files` 或 `--media preview` 读取已落地文件。仅在双向模式显式开启 `--file-output` 且设备支持 `send_file` 时发送生成文档。入站只认同账号、同群、同消息的原生文件卡片，按消息月份、文件名、大小和原生摘要核对。缺少可验证文件时不猜路径。设备不支持交付时退为文字并记录原因。发送后缺少匹配的原生消息回执不能认定送达。

## 材料与产物

- 每条消息最多 4 个文件，每个 4 MiB，合计 12 MiB。上传票据有效 120 秒，缓存授权有效 15 分钟，入站文件缓存上限 64 MiB。仅绑定明确引用或本人 180 秒内紧邻的上一条文件消息。文件尚在传输时最多等 15 秒。
- 支持 UTF-8 文本、矩形 CSV、XLSX、DOCX、PDF。拒绝宏、公式、外链关系、隐藏工作表、加密或含活动内容的 PDF。每张表最多 1,200 行含表头、64 列、18,000 个单元格，PDF 最多 80 页。扫描页文本可能为空。
- 输入在工作区内只读，原文件名不交给模型。用 `web_fetch(target=asset_id)` 本地读取，`focus="metadata"` 只读统计，`focus="sheet:2"` 选择第二张表。`range=[0,2]` 选前两页、两条数据或两个字符。单次最多返回 5 页、30 行或 6,000 字符。请求的片段会作为材料给主模型，原文件不交给公共搜索。表格隐私列参与出站检查。
- `render_page(asset_id, page)` 页码从 1 开始。注册点是 `plugins.FILE_PLUGINS`。移除注册后仍可读取文档。导出走独立、限时的解码子进程。
- `sandbox` 的 `inputs` 接受本轮句柄。文件转换成 `/work/in/1.xlsx` 这类只读路径。代码在 `/work/out` 写出已声明的产物，例如 `outputs={"kind":"files","names":["cost.png","delta.csv"]}`。最多三件，支持 PNG、JPEG、XLSX、DOCX、CSV、TXT、PDF。静态图转 PNG。宿主复验内容、大小、授权及版本，预览后才可用 `attach` 选件。输入句柄不能直接转发。
- 文档解码器使用固定程序、隔离 Python 环境和临时目录。Linux 限制 CPU 和地址空间。模型代码只进入 Monty 或 Docker。不要将宿主 Python 作为工作区降级后端。

## Linux 隔离环境验收

仅在已授权的隔离测试机操作。构建上下文只包含镜像定义、锁定依赖与入口程序。使用同一服务用户和并发设置。2 核、1.9 GiB 内存的目标机保留默认单并发，先检查磁盘余量。

```sh
df -h /var/lib/docker
docker build --platform linux/amd64 -t wechat-v3-workspace:1 deploy/v3-sandbox
docker image inspect wechat-v3-workspace:1 --format '{{.Size}}'
docker system df
python -m pytest -q -rs tests/v3/test_workspace_container.py::test_live_docker_isolation_and_recovery
```

容器按本地镜像 ID 启动，禁拉取、断网、只读根文件系统、非 root、无附加能力，禁提权。每容器 1 核、384 MiB 内存、含交换空间共 512 MiB、64 个进程。唯一宿主挂载是任务专属输入目录。临时空间和输出分别使用 64 MiB、16 MiB 的限额 tmpfs，输出通过受限管道回收。每次最长 25 秒，超时走强制清理。挂载不包含微信目录、宿主凭据或 Docker 套接字。

实机测试会检查容器身份、文件系统与网络、cgroup v2 资源限制、ffmpeg、真实 Excel 计算与出图、超时清理。需在没有其他工作区任务的测试机运行。合成设备测试仅模拟微信消息与回执。镜像体积、峰值内存、原生文件卡片兼容性须分别测量。
