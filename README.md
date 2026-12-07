# 矿产资源开采审批调度服务

接收矿区登记、开采方案与安全核查请求，分配可过期的审批租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 联审证据包

开采方案可根据所选方案申请签发联审证据包，随包附带该轮必需的设备验收与安全材料。

```sh
# 审核员导出所选方案：直接下载 zip（含方案、证据 CSV、manifest 与签发说明）
curl -OJ 'http://127.0.0.1:8000/api/plan/1/export/joint-review?auditor=审核员甲&recipient=外勤乙'
# 或只要签发说明 JSON
curl 'http://127.0.0.1:8000/api/plan/1/export/joint-review?auditor=审核员甲&recipient=外勤乙&format=statement'
```

- **按轮签发**：方案与已确认（`已确认` 状态）的该矿区设备验收、安全材料在同一事务内固化为快照，包内所有材料同轮同依据。证据齐备才签发；缺项返回 422，列出缺失项并保留 `未签发` 申请，可用 `GET /api/joint-review/applications/{受理号}` 查回，补齐后 `POST .../{受理号}/issue` 重试签发。
- **下载中断重试**：按原受理或下载编号重取（`GET /api/joint-review/downloads/{下载编号}` / `.../file`）返回原签发说明与原文件，含原签发给谁、所含材料与本轮依据摘要；文件由快照确定性生成，摘要一致。
- **补充轮次**：材料撤回更正后再次申请会签发下一轮，旧包快照不变并标记 `superseded_by`；证据未变化而另发其他外勤时，沿用同一轮快照、另给下载编号与凭据。
- **外勤签收**：`POST /api/joint-review/downloads/{下载编号}/receipts` 校验回执轮次与材料摘要，与包不符返回 409。
- **提交凭据**：每份签发带唯一 `credential`。`POST /api/joint-review/submissions` 用凭据辨识材料版本（轮次、下载编号、依据摘要）与可继续办理范围；旧轮凭据列明后续补充包为排除范围，旧包与补充包证据互不覆盖。凭据无效返回 403。

