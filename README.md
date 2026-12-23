# tomato-mofei

基于 [Tomato-Novel-Downloader](https://github.com/zhongbai2333/Tomato-Novel-Downloader) 官方镜像的 NAS 伴随服务，用于定时追更番茄小说，并在墨菲 M4（国内版原厂固件）打开「传输 - 网页」时自动比对并同步更新，同时保留阅读进度。

## 功能

- **定时追更**：按 Cron 计划调用官方下载器检查并更新已订阅的小说。
- **自动同步**：监控局域网内的墨菲 M4，打开「传输 - 网页」后自动比对差异并上传更新。
- **保留阅读记录**：支持 EPUB（默认）和 TXT，替换旧文件时自动保留阅读进度；两种格式间切换时也会迁移阅读位置。
- **统一管理界面**：在网页中搜索/导入订阅、切换格式、调整定时与段评开关、查看同步进度和日志。

> 本项目直接编排作者发布的官方 Docker 镜像，不修改或重新编译其源码，后续可通过 `docker compose pull` 正常升级下载器。

## 部署

### 1. 准备配置

```bash
git clone https://github.com/Zessi-C/tomato-mofei.git
cd tomato-mofei
cp .env.example .env
```

编辑 `.env`，按你的环境填写：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `MOFEI_HOST` | 墨菲 M4 的局域网固定 IP（建议在路由器绑定静态 IP） | `192.168.1.50` |
| `MOFEI_TARGET_DIR` | 同步到 M4 的目标目录 | `/番茄` |
| `DEFAULT_BOOK_FORMAT` | 默认格式，可选 `epub` 或 `txt` | `epub` |
| `UPDATE_CRON` | 每日自动更新 Cron 表达式 | `0 3 * * *` |
| `BOOKS_DIR` | 小说保存目录 | `./books` |
| `DATA_DIR` | Tomato 下载器配置与日志目录 | `./data` |
| `STATE_DIR` | 订阅列表与同步状态数据库目录 | `./state` |

### 2. 启动

```bash
docker compose up -d --build
```

启动后访问：
- 追更与同步面板：`http://<NAS_IP>:18424`
- 原版 Tomato WebUI：`http://<NAS_IP>:18423`

## 使用说明

1. **添加订阅**：在面板的「书库」页搜索书名添加，或点击「导入本地书」导入 Tomato 已下载的书籍。
2. **触发同步**：在墨菲 M4 上打开「传输 - 网页」接入同一局域网，服务会在几秒内检测到设备并自动同步有更新的书籍；同一会话同步完成后不会重复传输。
3. **关于段评与体积**：在「设置」页可直接开关 Tomato 的段评与配图下载。墨水屏一般用不到段评，关闭后下载速度会快很多；正文插图较多的长篇小说可单独切为 TXT 以减小传输体积，纯文字书用 EPUB 通常更小。
4. **固件兼容**：已实测兼容墨菲 M4 国内版原厂固件（v653.x，81 端口上传），并兼容旧版国内固件的 80 端口表单上传。

## 致谢

- [zhongbai2333/Tomato-Novel-Downloader](https://github.com/zhongbai2333/Tomato-Novel-Downloader)
