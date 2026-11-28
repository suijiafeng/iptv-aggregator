# IPTV 直播源整合工具

零依赖 Python 3 脚本，用于拉取多份公开 IPTV 直播源（支持 `.m3u` / `.m3u8` / `.txt` 与本地文件），自动去重、过滤关键词、可选测速剔除死链，并导出统一的 `playlist.m3u`（带 EPG 头）与 `playlist.txt`（适配 TVBox/DIYP）。

## 快速使用

```bash
# 1. 仅拉取、合并与去重
python3 merge_iptv.py

# 2. 开启流地址连通性检测（剔除失效链接）
python3 merge_iptv.py --check
```

生成结果位于 `output/` 目录：
- `output/playlist.m3u`（适合 TiviMate、APTV、PotPlayer、iptvnator 等）
- `output/playlist.txt`（适合 TVBox、DIYP 等）

## 自定义配置

编辑 `sources.json`：
- `sources`：增删直播源，支持 `"enabled": true/false` 开关，也支持填本地文件路径。
- `epg_urls`：配置写入 M3U 头部的电子节目单地址。
- `exclude_keywords` / `exclude_groups`：按频道名称或分组过滤不需要的频道。
- `max_sources_per_channel`：同一频道最多保留几条备选线路。

## 部署到 GitHub（每周自动更新）

仓库已自带 `.github/workflows/update_iptv.yml`，每周三、周五北京时间 18:30 自动执行 `python3 merge_iptv.py --check` 并提交最新的 `output/playlist.m3u` 与 `output/playlist.txt`（也支持在 GitHub Actions 页面手动点 **Run workflow** 立即触发）。

1. 在 GitHub 新建一个仓库，把本目录推送上去：
   ```bash
   git init
   git branch -M main
   git add .
   git commit -m "init: iptv aggregator"
   git remote add origin https://github.com/<你的用户名>/<你的仓库名>.git
   git push -u origin main
   ```
2. 推送后进入 GitHub 仓库的 **Actions** 标签页，首次可手动点击 **Weekly IPTV Update** -> **Run workflow** 测试一次。
3. 之后播放器里直接填写固定订阅地址即可：
   - M3U：`https://raw.githubusercontent.com/<你的用户名>/<你的仓库名>/main/output/playlist.m3u`
   - TXT：`https://raw.githubusercontent.com/<你的用户名>/<你的仓库名>/main/output/playlist.txt`

