# MySQL 数据结构与迁移

要求 MySQL 8.0.16 及以上，依赖生效的 CHECK 约束。SQLAlchemy 定义 ORM 模型，Alembic 在 `alembic_version` 跟踪版本。当前迁移 `0001_initial` 创建六张业务表。API 启动时不会自动迁移。

## 表与约束

| 表 | 主要数据和约束 |
| --- | --- |
| documents | 稳定 UUID、原名、内部 storage_key、SHA256、字节数、latest_version、可空 current_searchable_version；不重复保存易失配的任务状态 |
| parse_tasks | UUID、document_id/version 唯一、status/stage、attempts/max_retries、错误、下次尝试、租约持有者/令牌/到期/心跳、产物 key、索引名/索引时间、检索模式；document_id/retry_key 唯一 |
| outbox_events | 事件 UUID、task_id/document_id/version 复合外键、事件类型/Topic/payload、投递状态、尝试次数/预算、可投递时间、租约、发送确认时间、错误；task_id/event_type 唯一 |
| conversations | UUID、标题、next_sequence、创建/更新时间；短事务锁定序号分配，模型请求在事务外执行 |
| messages | UUID、conversation_id、sequence、request_key/request_hash、role/status、Markdown、image_ids、实际 document_scope 快照、来源 JSON、模型及错误；会话+序号唯一，会话+请求键+角色唯一 |
| image_resources | UUID、内部存储 key、类型、MIME、尺寸/大小/SHA256；文档图绑定 document_id/version/page，用户图绑定 conversation_id；CHECK 保证二者互斥 |

业务表使用 InnoDB 和 utf8mb4，时间以 UTC 写入 DATETIME(6)。同一文件可多次上传，SHA256 不设唯一约束。JSON 中只保存资源标识与元数据，不写入 Base64、绝对路径或凭据。

`documents.current_searchable_version` 通过复合外键关联同一文档的解析任务。建表后再添加此外键，回滚时先移除。repository 按状态、租约令牌和最新版本条件更新，确保只有成功版本可检索。详见[任务恢复](architecture.md#上传与任务恢复)。

## 首次安装与执行

按[部署指南](deployment.md#首次部署)安装后端依赖并选定配置文件。填写 `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、`MYSQL_USER`、`MYSQL_PASSWORD`。
Alembic 连接已有库。由管理员授权创建专用库和账号，以下模板须替换占位符。可分离迁移账号和仅有 DML 权限的应用账号。

```sql
CREATE DATABASE `<MYSQL_DATABASE>` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER '<MYSQL_USER>'@'<允许连接的主机>' IDENTIFIED BY '<本地生成的强密码>';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, DROP, INDEX, REFERENCES
  ON `<MYSQL_DATABASE>`.* TO '<MYSQL_USER>'@'<允许连接的主机>';
```

在激活 py312 的终端中，从项目根目录执行。第一条 Alembic 命令仅输出供审阅的 SQL，第二条实际升级。

```bash
cd backend
python -m alembic upgrade head --sql
python -m alembic upgrade head
python -m alembic current
python -m alembic check
```

`current` 应显示 `0001_initial (head)`。也可从根目录运行 `bash scripts/init_mysql.sh` 升级。启动 API 后用 `/api/health/ready` 验证。

## 上传文件补偿

文件系统与 MySQL 无法共用事务。上传先写入并 fsync `DATA_DIR/tmp/upload-recovery/<document_id>.json`（仅含内部文档/任务 ID 和 storage_key），再按内部 UUID 保存 PDF 并 fsync；随后同一个 MySQL 事务按文档、任务、outbox 顺序 flush，提交成功后移除补偿记录。请求体临时文件随请求退出清理。

- COMMIT 之前失败：回滚事务并尝试删掉该文件及补偿记录。文件删除失败时保留记录，便于重试清理；已成功提交的其他文件不受影响。
- COMMIT 报错：可能是提交成功但确认丢失。新主库会话确认到同一文档和任务则返回 accepted；否则返回逐文件 `UPLOAD_COMMIT_UNCERTAIN`，保留原文件与补偿记录。此时不自动重传，也不凭一次查无结果删除文件。
- 提交成功但补偿记录删除失败或进程中断：原文件保留，后续核对主库即可移除多余记录。

恢复工具默认只读预览。**执行补偿前须停止所有 API/上传写入进程并等待在途事务结束**，使用与上传相同的 DATA_DIR 和主库配置；不要连接可能滞后的只读副本。不要在 API 启动时或按文件年龄自动清理，避免误删尚在提交的文件。当前没有自动补偿调度。

在 backend 目录、激活 conda 环境 `py312` 后执行：

```bash
python -m app.services.upload_recovery
python -m app.services.upload_recovery --apply --uploads-stopped
```

工具只处理 upload-recovery 目录中身份和路径校验通过的记录。主库仍有对应文档且文件存在：保留 PDF，只删除补偿记录；主库无文档：删除孤立 PDF，再删除记录；数据库不可用、记录损坏、存储 key 不匹配或文件异常：保留材料并报告 errors（退出码 1），供人工排查。预览不创建/删除业务记录。它不扫描或删除其他上传文件、解析产物或共享服务数据，也不替代主库和共享存储的备份/断电恢复。

用户图片单独按会话保存，`IMAGE_UPLOAD_COMMIT_UNCERTAIN` 需停写后核对主库。PDF 补偿工具不处理图片。文档图片和会话来源按解析版本保留，不随文档重试改写。

## 后续迁移

1. 修改 `backend/app/models/` 中的模型。
2. 在开发专用数据库已升级到旧 head 的前提下，运行 `python -m alembic revision --autogenerate -m "add document field"`。
3. 审查生成的脚本，尤其重命名、数据回填、NOT NULL、索引与循环外键。自动生成不是替代审查，不能可靠推断字段重命名。
4. 先对专属测试库执行 upgrade、必要的数据校验和 downgrade/再次 upgrade；通过后备份目标库，再按部署安排升级。同步更新健康检查期望版本、API 类型及文档。

`python -m alembic downgrade -1` 会执行上一版本的 downgrade；当前首版 downgrade 会删除全部业务表和数据，只可用于可丢弃测试库或经备份和明确安排的回退。MySQL DDL 通常隐式提交，迁移中途失败不能假定整批自动回滚；停止后审阅实际结构并修复，不随意 stamp 跳过失败。

参考：[Alembic 官方教程](https://alembic.sqlalchemy.org/en/latest/tutorial.html)、[离线 SQL 生成](https://alembic.sqlalchemy.org/en/latest/offline.html)。
