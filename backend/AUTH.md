# 医生账号与操作审计

默认的 `ZHENLU_AUTH_MODE=none` 适用于受信任的单人本机环境。此时所有访问者都能查看本机病历、运行统计和审计，服务只应绑定回环地址。多人使用时启用 `server`，每位医生单独建号。管理员能查看全局统计、任务状态和审计，病历访问仍限本人。机构名只用于展示，同机构的医生之间也不共享病历。

## 首次启用

1. 停止后端、后台任务和外部采集程序。备份数据库及上传目录，确认能够恢复。确认以下命令和服务使用相同的 `ZHENLU_DATABASE_URL`。升级旧 SQLite 库时还会在数据库同级的 `backups` 目录生成迁移前的数据库副本，其中不含上传文件。
2. 在 `backend/.env` 中设置下列值。此示例适用于本机 HTTP 开发。对外部署需使用 HTTPS，将 `ZHENLU_AUTH_SECURE_COOKIE` 设为 `true`，将 `ZHENLU_CORS_ORIGINS` 限制为可信前端的完整源地址。反向代理应将网页和 `/api` 放在同一源，限制可接受的 Host，避免记录查询串、请求体和 Cookie。

   ```ini
   ZHENLU_AUTH_MODE=server
   ZHENLU_AUTH_SESSION_MINUTES=480
   ZHENLU_AUTH_SECURE_COOKIE=false
   ```

3. 按根目录 README 安装依赖后，从项目根目录执行以下 PowerShell 命令。将示例账号和姓名换成实际值。终端会提示输入两遍口令，长度为 12 至 256 个字符。数据库以随机独立盐和 PBKDF2-HMAC-SHA256（60 万轮）保存口令摘要。

   ```powershell
   Set-Location backend
   .\.venv\Scripts\python.exe -m app.accounts create director --name "管理员" --admin
   .\.venv\Scripts\python.exe -m app.accounts create doctor01 --name "医生甲" --institution "示例机构"
   ```

4. 旧库的未分配档案和问诊默认对所有账号隐藏。只有在确认**全部未分配数据属于同一位医生**时，才在停机状态下从 `backend` 目录执行下面的认领命令。它保留档案和问诊 ID，同时迁移幂等请求，编号冲突会回滚。混合来源的数据应先核对和拆分，不要批量认领。

   ```powershell
   .\.venv\Scripts\python.exe -m app.accounts claim-legacy doctor01 --all-unassigned
   ```

5. 在 `frontend/.env.local` 设置 `VITE_AUTH_MODE=server`，重新启动前端开发服务器或重新构建前端。按根目录 README 启动后端。确认浏览器显示登录页，不同账号只能看到各自的患者和问诊。数据库已有医生账号时，后端会拒绝以 `none` 启动。回退前请先保留最新数据，避免恢复旧备份覆盖新增病历。

桌面连接程序的自动打开逻辑会访问需要登录的设备状态接口，账号模式下可能需要手动打开工作台并登录。外部采集工具需适配登录会话与 CSRF，单机录音脚本未提供多人登录流程。

## 维护与接入

以下命令均在 `backend` 下执行。重置口令、禁用或重新启用会清除该账号现有的登录会话。禁用后重置口令不会自动启用账号。请限制主机文件、命令行和备份的访问权限。

```powershell
.\.venv\Scripts\python.exe -m app.accounts reset doctor01
.\.venv\Scripts\python.exe -m app.accounts disable doctor01
.\.venv\Scripts\python.exe -m app.accounts enable doctor01
```

- `POST /api/auth/login` 仅接受 JSON，字段为 `account` 和 `password`。锁屏恢复可附上 `expected_doctor_id`，换人时返回 409。登录请求按客户端 IP 在单进程内限频，每分钟最多 15 次，使用最多 1024 条最近尝试记录。多实例部署应另在入口限制频率。
- 登录成功后保留服务端返回的两个 SameSite=Strict Cookie。会话凭据 `zhenlu_session` 为 HttpOnly。写请求还需将 `csrftoken` 的值放在 `X-CSRFToken` 请求头中。数据库仅保存这两个随机令牌的摘要。会话从登录起默认有效 480 分钟，可设置 1 至 1440 分钟。
- `GET /api/auth/me` 返回当前医生资料和到期时间，`POST /api/auth/logout` 撤销当前会话。未登录或会话已失效返回 401，非管理员访问管理接口返回 403，跨账号访问问诊返回 404。管理员也不能代看病历。
- `GET /api/health` 可匿名访问。外部采集、实时事件、录音下载等业务请求均需有效医生会话，写入也须提供 CSRF 头。启用前检查已有网关和设备对接。多个标签页会共用登录 Cookie。前端在常规 API 请求附上当前工作区的 `X-Expected-Doctor`，与会话医生 ID 不一致时返回 401，避免另一标签页切换账号后误写。此请求头不能代替会话凭据。

## 审计范围

`GET /api/admin/audit?limit=50&offset=0` 按最新事件优先返回 `items`，每页 1 至 200 条。记录时间、医生 ID、方法、路由模板、适用时的问诊 ID 和响应状态。CLI 操作记录动作和目标医生 ID。登录前或单机模式下医生 ID 为空，路由匹配前被拒绝的请求使用 `/api/access`。

两种模式均记录 API 写操作、认证和权限失败、问诊详情、转写、录音、草稿与历史、质控、实时事件订阅及病历导出等读取。常规列表查询和轮询不逐条记录。审计不保存原始 URL、查询串、患者姓名、病历正文、口令或令牌。操作时间和关联 ID 仍应视作敏感信息。

HTTP 审计在业务响应生成后单独写入。审计表写入失败会记录错误日志，已完成的业务写入仍然有效。此机制不提供防篡改、自动清理或完整合规保证。部署时应监控审计写入错误并制定访问、归档和保留策略。
