# V3 本地搜索和分享解析

在 Ubuntu 的仓库根目录执行。SearXNG 和 amagi 都只在宿主机回环地址提供服务。下列命令生成独立的 SearXNG 实例密钥，不需要平台账号或 Cookie。

```sh
SEARXNG_SECRET="$(openssl rand -hex 32)" docker compose -f deploy/amagi-sidecar/compose.yml up -d --build
curl -fsS http://127.0.0.1:18789/health
curl -fsSG http://127.0.0.1:18790/search --data-urlencode q=山雀 -d categories=images -d format=json | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["results"]))'
```

将下面两行加入 V3 服务进程环境并重启该服务。使用 systemd 时写入该服务使用的 EnvironmentFile。只设所需的地址即可。保留现有启动参数和群授权。搜图需要 `--web --search --native-read --vision --share-media`。多群 `--group-directory` 通过群设置启用自动解析，不能追加单群初始化参数 `--auto-share`。

```ini
WECHAT_V3_SEARXNG_URL=http://127.0.0.1:18790
WECHAT_V3_AMAGI_URL=http://127.0.0.1:18789
```

- SearXNG 使用 [JSON 搜索接口](https://docs.searxng.org/dev/search_api.html)。设地址即启用，可显式加 `--public-source searxng`。保留已配置的 Tavily 时，图片不足才会再请求一次 Tavily，沿用其配额和计量。两个本地服务分别复用 `--source-daily` 和 `--source-per-scope`。二者都未设置时每源每日 1000 次，每群 250 次。
- 两个地址均须为回环或 RFC1918 IP 字面量。只绑定回环，避免把服务暴露给局域网。Compose 使用 Linux 主机网络运行 amagi，其接口固定监听 127.0.0.1:18789。
- 抖音只兑换单条分享口令。快手支持作品链接、短链落地页和能匹配作品 ID 的口令。其他快手口令没有通用兑换接口。小红书优先走原抓取，签名只可用于来自同一分享的同一笔记，补充查询限定本机回环。BV 号仍走原有 B 站读取。保留原来的站点开关。
- 本地健康检查只代表服务已启动。实测时分别验证图片数量、口令还原后的作品 ID、媒体投递回执。遇到登录或验证页停止读取。
