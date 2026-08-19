# nas-media-renamer

媒体文件规范化重命名工具（Docker 镜像）。递归扫描挂载目录下的图片/视频，
用元数据（拍摄/录制时间优先，修改时间/创建时间其次）规范化重命名，并按
`年 / 年-月 / 年-月-日` 归档。常驻容器，内置定时调度。

## 功能

- 命名格式：`小写后缀_年月日_时分秒_序号.后缀`
- 按 `年 / 年-月 / 年-月-日` 层级归档（可由环境变量关闭，改为原地改名）
- 重命名即移动、删除原文件；已规范文件幂等跳过
- 内置调度器，默认每 24 小时扫描一次，容器启动即执行一次
- 图片：jpg/jpeg/png/webp/tif/tiff/heic/heif/bmp/gif 等
- 视频：mp4/mov/avi/mkv/webm/wmv/flv/m4v 等（ffprobe 读录制时间，读不到回退修改时间）

## 在 Docker Hub 自动构建（无需本机 docker）

1. 把本仓库推到 GitHub
2. 登录 hub.docker.com → **Create Repository** → 命名 `nas-media-renamer`
3. **Builds** 标签 → 连接 GitHub → 选择本仓库 → Dockerfile 路径填 `/`
4. 保存并 **Trigger Build**，状态变 `Success` 后镜像即：
   `docker.io/<你的用户名>/nas-media-renamer:latest`

> 国内拉取 Docker Hub 慢/超时，可改用阿里云容器镜像服务 ACR（免费个人版）：
> 控制台「绑定 GitHub → 自动构建」，极空间再从阿里云 ACR 拉取，速度稳定。

## 运行

把媒体目录挂载到容器 `/data`，并设置环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MEDIA_ROOT` | `/data` | 扫描根目录（即挂载点） |
| `SCAN_INTERVAL_HOURS` | `24` | 扫描间隔（小时） |
| `MIN_AGE_MINUTES` | `2` | 跳过近 N 分钟修改的文件（避免重命名写入中的文件） |
| `ORGANIZE_BY_DATE` | `true` | `true`=按日期归档；`false`=原地改名、输入输出同目录 |
| `TZ` | `Asia/Shanghai` | 时区 |

命令行示例：

```bash
docker run -d --restart unless-stopped \
  -v /你的/媒体/路径:/data \
  -e MEDIA_ROOT=/data \
  -e SCAN_INTERVAL_HOURS=24 \
  -e MIN_AGE_MINUTES=2 \
  -e ORGANIZE_BY_DATE=true \
  -e TZ=Asia/Shanghai \
  <你的用户名>/nas-media-renamer:latest
```

极空间 NAS：Docker 应用里拉取镜像 → 创建容器 → 挂载媒体目录到 `/data` →
填入上方 5 个环境变量 → 重启策略选「始终重启」即可。
