# Upstream Attribution

`UE_MCP_Bridge` 由目标 Unreal 工程加载。第三方插件与本仓的 CGI 客户端分别维护。

- Source: https://github.com/db-lyon/ue-mcp
- 初始接入记录：上游 1.1.36（`90c2207`），C++ 插件 `UE_MCP_Bridge` 0.3.0。

UE 使用该 C++ 插件提供的编辑器方法。当前可调用的方法随目标工程所加载的插件版本而定。

## 调用链

```
MCP 客户端 → CGI Pipeline MCP → UE_MCP_Bridge → Unreal Editor
```

`src/cgi_pipeline/hosts/ue/foreground_client.py` 读 `<uproject>/Saved/UE_MCP_Bridge/port.json`
锁文件拿端口，直连插件的原生 method。

从 `list_sessions(host="ue")` 绑定目标会话。用 `api_help("ue.editor.action.invoke")`
读取当前契约，再通过 `invoke_editor` 传入会话、原生方法名和参数。

## License

许可证原文随上游项目提供。
