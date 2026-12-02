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

## 频道排序

- 分组顺序仍由 `group_order` 控制。组内使用自然排序，例如 `CCTV1 → CCTV2 → CCTV10`、`体育2 → 体育10`。
- `CCTV5+` 紧跟 `CCTV5`；CCTV 4K / 8K 排在编号频道之后。
- 同台的多条线路相邻，保留原有线路优选顺序；M3U 和 TXT 使用一致的顺序。排序不改频道名，不增删线路；开启测速时仍先过滤检测失败线路，排序不会把它们加回订阅。

## 接入上游与发布保护

- 公开订阅默认排除回环和常见局域网地址。静态 M3U 快照里的 `127.0.0.1` 线路不能直接供其他设备播放。
- 用 iPTV 这类实时解析服务时，把可访问的实例订阅地址（例如 `http://192.168.1.20:1905/interface.m3u`）作为 `sources` 的上游，而不是导入旧快照。聚合器和播放器都要能访问该实例。仅用于家庭内网时，可以在单独的本地配置里设 `allow_private_streams: true`，不要发布这份内网输出。
- 有效线路低于 `min_channels_to_write`、独立频道总数低于 `min_channel_retention_ratio`，或任一旧分组保留的原有频道比例低于 `min_group_retention_ratio` 时，保留已有的 M3U 和 TXT。两个比例默认都是 60%。确认要主动缩减频道或调整分组时，可在该次运行将对应比例设为 `0`。
- 同一频道按规范化名称和 `channel_aliases` 识别，测速前归到统一分组。`channel_filter_exceptions` 给指定频道豁免指定黑名单词。节目单 ID 发生跨频道冲突时，仅保留可通过频道名确认归属的绑定。

## 测速与重试

- `--check` 只探测 HTTP(S) 线路，不把未探测的 RTMP / RTSP 当成通过。
- HLS 多码率列表最多尝试前三路。同源、无查询参数且可独立播放的已通过变体可以直接写入订阅。依赖主清单的线路须在探测预算内通过所有变体及其关联轨道的采样。采样验证清单和分片可读，电视实机播放还取决于播放器和网络。
- 仅入口地址返回 404 / 410 时使用长时间死链缓存；403、429、超时和分片失败不跳过下一轮。

## 测试

```bash
python3 -m unittest discover -s tests -v
```
