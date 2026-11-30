# tools 目录使用准则

`tools/` 只放 catalog 生成、Notes 同步、治理检查和通用辅助脚本；原子 DCC 能力必须放在 `src/cgi_pipeline/capabilities/`，不在这里维护第二套执行入口。

## 当前规则

- `build_catalogs.py`：校验 capability/package 真相源并生成 `src/cgi_pipeline/data/*.json`。
- `proxy_rig_report.py`：将结构化产物路径交给 `proxy_rig.report.write_delivery` 生成固定报告；无DCC接入或独立业务实现。
- `check_pipeline_governance.py`：检查生成物漂移、handler、workflow 引用和 MCP 固定入口。
- `sync_notes_api_index.py`：读取派生 catalog，生成 Notes 项目层能力目录并刷新 CGI 项目卡摘要。
- `smoke_mcp.py`：对真实 MCP endpoint 调用 `list_apis`，验证数量与专业字段。
- `smoke_toolbox.py`：对显式选定的专用 Maya 测试场景验证工具/API；`--cold-ui` 检查冷启动公共 UI、按钮回调、Undo、拒绝/回滚与新版监听器；`--readonly-economy` 仅查询现有场景，验证连接复用、模块/工具架实例稳定、批次及错误后复用和客户端重连。各模式均需 `--port <commandPort> --pid <PID> --report <path>`。
