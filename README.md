# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 夜班批次交班（逐站交班与可恢复回执）

接收端原本只能逐站登记，`/api/handover` 补上夜班长一次交接多个在途站点的能力，数据落在 `HANDOVER_DB`（默认 `backend/runtime/handover.sqlite3`），所有写操作在单库即时事务内完成，服务重启后凭批次号/续约号即可恢复。

- `POST /api/handover/batches`：建立交班批次，逐站登记（站点编号、是否勾选、是否有在途工作、旧班令牌、租约到期时刻）。同 `batch_no` 重放幂等。
- `POST /api/handover/renewals`：旧班续约，先落库并返回续约号。续约先落库时立即生效并返回剩余时长；交班已签收时只登记为「已被交班取代」，不延长、不覆盖新班。同 `renew_no` 重放只回原记录，不会再延一次。
- `POST /api/handover/renewals/confirm`：旧班凭原续约号**只读核对**，确认哪次续约生效、剩余多久，不产生任何写入。
- `POST /api/handover/batches/{batch_no}/stations/{station_code}/handover`：逐站交班。无在途工作的站点标记跳过、不发签收号；未勾选站点拒绝办理并保留领取资格；在途勾选站原子切换持有人（同一时刻只有一个持有人）并发放逐站签收号。
- `POST /api/handover/batches/{batch_no}/resend`：整批重送，只补未办的在途勾选站，已发放签收号保持，未勾选站点领取资格不变。
- `GET /api/handover/batches/{batch_no}`：恢复批次回执，返回全部站点办理状态与租约剩余秒数。
- `GET /api/handover/events?batch_no=`：审计事件流。交班已签收后迟到的旧回执不改状态，但旧签名与原时刻在此可查且不可改。

设计要点：续约先落库与交班先落库两种次序都成立；旧班身份以批次登记的旧班标识与原始租约令牌核验，伪造令牌或核对他人续约返回 HTTP 409；批次号、续约号、签收号均具备幂等性，崩溃恢复与整批重送不会重复发号或重复延长。

