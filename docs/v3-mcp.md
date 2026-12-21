# V3 按群接入 MCP

默认关闭。只在 V3 宿主的启动参数中增加下面两项。配置文件只允许服务账户读取，修改后重启服务。

```sh
--native-read --mcp-config /etc/wechat-v3/mcp.json
```

## 只读公告示例

把 account 和 peer 换成适配器已绑定的账号和群 ID。端点、工具名及参数需和实际公告服务一致。示例使用保留域名，不能直接查询。

```json
{
  "servers": {
    "campus": {
      "transport": "http",
      "url": "https://notices.example.org/mcp",
      "tools": {
        "notices": {
          "read_only": true,
          "description": "按公开主题查询校内公告，返回摘要和可用附件。",
          "inputSchema": {
            "type": "object",
            "properties": {
              "query": {"type": "string", "description": "公开主题，例如图书馆开放时间。"}
            },
            "required": ["query"]
          }
        }
      }
    }
  },
  "groups": [
    {"account": "account", "peer": "a", "tools": ["campus.notices"]}
  ]
}
```

该群可以看到工具 `mcp_campus__notices`。其他群和私聊不可见。一个群只能有一条授权记录，最多 4 个工具，声明合计不超过 4096 字节。每项必填 read_only，输入只接受最多 6 个字符串、整数或布尔字段。字符串最多 160 字符，说明最多 96 字符。可选空值省略，保留 false 和 0。服务端声明只用来核对名称、字段和只读标识，远程说明和握手指令不会注入模型。

## 选择传输

- 公网 HTTP 使用固定端点，所有 DNS 结果必须是公网地址，每次请求固定实际 IP，保留原 Host 和 TLS 域名。不使用代理、Cookie 或重定向。带认证的公网端点必须用 HTTPS。按需在服务节点增加 `"token_env": "MCP_CAMPUS_TOKEN"` 注入 Bearer，或 `"headers_env": {"X-Read-Key": "MCP_CAMPUS_KEY"}`。只在服务管理器中设置专用环境变量，不在 JSON、URL 或参数里写凭据。
- 内网服务需要 `"trusted_private": true` 并使用固定的内网或回环 IP 和显式端口，例如 `http://127.0.0.1:8787/mcp`。只在本机信任边界内使用明文传输。跨机部署使用 HTTPS。
- 本地 stdio 保留 tools 和 groups，把服务节点的 transport 和 url 换成下列字段。宿主直接启动固定的绝对路径命令，独立临时 HOME 和工作目录，按需传递专用环境。若无鉴权，省略 env。只挂载经过审核的程序，子进程与宿主使用同一系统账户，需额外隔离时另配系统沙箱。

```json
{
  "transport": "stdio",
  "command": "/opt/campus/.venv/bin/python",
  "args": ["-I", "-B", "/opt/campus/notices.py"],
  "env": {"NOTICES_AUTH": "MCP_CAMPUS_TOKEN"}
}
```

## 执行边界与验收

- 专用变量名以 MCP_ 或 WECHAT_V3_MCP_ 开头。未配置时不加载端口、不建表、不发现工具。只有模型选中授权工具后才执行 JSON-RPC 握手、初始化通知、工具列表核对和调用。使用 stdio 单行 JSON 或 HTTP POST，支持 JSON 或单个 SSE 结果，不接入服务端指令、采样请求或任意资源地址。
- POSIX 宿主同一服务用户和临时目录共享一个并发槽。一次 MCP 会话总时限最多 15 秒，发现最多 3 页，单次元数据 128 KiB、调用响应 6 MiB。文本最多 1800 字符。附件最多 3 件，每件最多 4 MiB，接受 PNG、JPEG、PDF、XLSX、DOCX、CSV、TXT。文件预览和图片审核沿用本轮工作区与模型预算，需开启群 files、授予 files.read 和 files.send，图片另需视觉连接。预览通过后才可选发。
- 外发前校验权限、租约和实际参数。私人记忆查询后关闭本轮 MCP 外发。群内材料只能提取公开词，禁止发出内部字段。服务端返回内容只作不可信资料。只向群成员开放该群全部成员都可查阅的资料。
- 写入需单独列入本群白名单，设置 read_only 为 false，开启 --native-actions 并单独授予成员 mcp.write。首次直接请求只生成带参数的申请。送达确认后，本人在同群 3 分钟内按提示单独确认，模型仅能执行原参数。间接指令、引用和历史助手消息不授权。写入结果未知时先查服务端，不自动重发。
- 手动撤销时移除对应群工具或整个配置并重启。mcp_busy 表示槽位占用，mcp_protocol 表示协议或声明不符，mcp_error 表示远端报告错误。排障只查脱敏码。离线验收运行 `python -m pytest -q tests/v3/test_mcp.py tests/v3/test_mcp_http.py`，使用合成 stdio 子进程和临时回环服务。
