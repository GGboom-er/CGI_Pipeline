# tools 目录使用准则

`tools/` 只放 catalog 生成、Notes 同步、治理检查和通用辅助脚本；原子 DCC 能力必须放在 `src/cgi_pipeline/capabilities/`，不在这里维护第二套执行入口。

## 当前规则

- `build_catalogs.py`：校验 capability/package 真相源并生成 `src/cgi_pipeline/data/*.json`。
- `proxy_rig_report.py`：将结构化产物路径交给 `proxy_rig.report.write_delivery` 生成固定报告；无DCC接入或独立业务实现。
- `check_pipeline_governance.py`：检查生成物漂移、handler、workflow 引用和 MCP 固定入口。
- `sync_notes_api_index.py`：读取派生 catalog，生成 Notes 项目层能力目录并刷新 CGI 项目卡摘要。
