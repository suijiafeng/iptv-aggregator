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

## 过滤与排查

`sources.json` 的 `filters` 下有四个独立开关，缺省均为 `true`。将对应值设为 `false` 可关闭该项，无需清空词表。

| 开关 | 作用 |
| --- | --- |
| `language` | 仅对设置了 `filter_language: true` 的上游检查语言或地区 |
| `keywords` | 用 `exclude_keywords` 匹配原名与规范名 |
| `groups` | 用 `exclude_groups` 匹配原始分组和归并后的分组 |
| `builtins` | 排除纯日期占位和 GOOD 系列名称 |

`channel_filter_exceptions` 仅豁免指定频道的指定词，对名称、原分组、归并分组都生效。地址限制、语言规则和测速独立执行。历史回退和覆盖基准会复核内容黑名单。历史文件不含原始来源，无法重新按来源判断语言。若清理后仍未达到发布门槛，保留旧文件并提示其中被屏蔽的线路数。

`enable_stream_check` 默认关闭，命令行 `--check` 或 `--no-check` 优先。自动更新仍显式开启测速。需要查看过滤明细时运行

```bash
python3 merge_iptv.py --check --filter-report
```

控制台按阶段汇总。加上 `--filter-report` 会覆盖输出目录中的 `filter_report.jsonl`，每行记录阶段、原因、命中词、频道名和分组，不记录线路 URL。上游、历史、基准和回退分别计数，不能相加作为删除频道总数。未启用时不更新旧报告。

## 频道排序

- 分组顺序仍由 `group_order` 控制。组内使用自然排序，例如 `CCTV1 → CCTV2 → CCTV10`、`体育2 → 体育10`。
- `CCTV5+` 紧跟 `CCTV5`；CCTV 4K / 8K 排在编号频道之后。
- 同台的多条线路相邻，保留原有线路优选顺序；M3U 和 TXT 使用一致的顺序。排序不改频道名，不增删线路；开启测速时仍先过滤检测失败线路，排序不会把它们加回订阅。

## 接入上游与发布保护

- 公开订阅默认排除回环和常见局域网地址。静态 M3U 快照里的 `127.0.0.1` 线路不能直接供其他设备播放。
- 用 iPTV 这类实时解析服务时，把可访问的实例订阅地址（例如 `http://192.168.1.20:1905/interface.m3u`）作为 `sources` 的上游，而不是导入旧快照。聚合器和播放器都要能访问该实例。仅用于家庭内网时，可以在单独的本地配置里设 `allow_private_streams: true`，不要发布这份内网输出。
- 有效线路低于 `min_channels_to_write`、独立频道总数低于 `min_channel_retention_ratio`，或任一旧分组保留的原有频道比例低于 `min_group_retention_ratio` 时，保留上一版频道。开启 `--check` 时，旧频道优先使用本轮检测通过的线路，暂时没有通过线路的频道沿用上一版地址，同时可以补充本轮检测通过的新频道。
- 两个保留比例默认都是 60%。覆盖基准随 M3U 保存，在完整发布时纳入新增频道，因而连续几次缩水也会受到保护。确认要缩减频道或调整分组时，可在 GitHub Actions 手动运行时勾选 `accept_reduction`，或将两个保留比例临时设为 `0`，以本次成功发布的清单重设基准。频道备线减少会记录到日志，仍可发布本轮测通的线路。
- 同一频道按规范化名称和 `channel_aliases` 识别，测速前归到统一分组。有地区或独立节目单 ID 可区分的同名地方频道分别保留。`channel_filter_exceptions` 给指定频道豁免指定黑名单词。节目单 ID 发生跨频道冲突时，仅保留可通过频道名确认归属的绑定。

## 去重与候选线路

- 按标准化频道名、协议、域名或 IP、端口和路径分组。路径区分大小写，HTTP 80 和 HTTPS 443 等同省略默认端口。不同频道即使共用路径也会分别处理。
- 同频道同组的查询参数不参与分组。不开测速时保留首条完整地址。开启测速时，参数不同的地址作为候选，保留原参数顺序和编码，片段不同不会重复探测。
- 每组优先尝试历史成功的地址，其次尝试未记录的地址，最后尝试可重测的历史死链。同级按采集顺序。探测失败、跳转违规、内容碰撞或启用的 FFprobe 校验失败后尝试下一条，成功后停止。后续仍按画质和延迟在不同组之间优选。
- 404 和 410 缓存只作用于对应的完整地址。使用 `--refresh-cache` 可解除死链跳过，使用 `--no-cache` 可忽略全部缓存。两种模式都在组内首条成功后停止。

## 测速与重试

- `--check` 探测 HTTP(S) 线路，通过后再按延迟、吞吐、画质等指标优选。
- HLS 优先采样最新分片，失败时回试一个相邻分片，并验证所需的初始化片和密钥。多码率列表最多尝试前三路。同源、无查询参数且可独立播放的已通过变体可以直接写入订阅。依赖主清单的线路须在探测预算内通过所有变体及其关联轨道的采样。采样验证清单和分片可读，电视实机播放还取决于播放器和网络。
- 仅入口地址返回 404 / 410 时使用长时间死链缓存。403、429、超时和分片失败下轮会再测。已知线路恢复时可使用 `--check --refresh-cache` 重新参与探测并更新缓存。

## 测试

```bash
python3 -m unittest discover -s tests -v
```
