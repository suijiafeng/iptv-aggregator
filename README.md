# IPTV 直播源聚合

自动拉取、过滤、测速优选并生成统一播放列表（每周三、周五约 18:30 自动更新）。

## 订阅地址

- **M3U**：`https://suijiafeng.github.io/iptv-aggregator/output/playlist.m3u`
- **TXT**：`https://suijiafeng.github.io/iptv-aggregator/output/playlist.txt`

> 备用 Raw：
> - `https://raw.githubusercontent.com/suijiafeng/iptv-aggregator/main/output/playlist.m3u`
> - `https://raw.githubusercontent.com/suijiafeng/iptv-aggregator/main/output/playlist.txt`

## 本地运行

```bash
python3 merge_iptv.py --check
```

配置文件见 `sources.json`。
