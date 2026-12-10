# CPIO 多段镜像工作台（CPIO Multi-Segment Workbench）

无盘启动镜像常把多段**未压缩**或 **gzip 压缩**的 `070701`（newc）CPIO 归档，
按 4 字节对齐并以零填充首尾/段间串联。本项目是一个零第三方依赖（仅 Python 标准库）
的网页工作台，用于：

- 在线核验外部归档 / 内置样本，精确定位拒收原因（**段号 + 偏移 + 原因**）；
- 选择内置合法多段样本或上传归档**建版**；
- 在任意已发布版本上**追加补丁版**（路径后出现覆盖）；
- 查看每版的**段清单、文件树、硬链接关系与摘要**；
- **流式下载**压实后的单段、无压缩 `070701` 镜像，且重导入结果一致；
- 多线程服务：慢速下载旧版不阻塞新合入；解析/解压/落盘均为分块流式，
  处理内存不随归档大小或头部声明大小增长。

服务可直接 `python -m app.server` 运行，也可用 **Docker Compose** 一键启动。

---

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8080
```

- 镜像基于 `python:3.12-slim`，不安装任何 pip 依赖；
- 数据保存在命名卷 `cpio-workbench-data`（容器内 `/data`），包含
  `store.json`、`versions/`、`blobs/`、`samples/`、`uploads/`、`tmp/`；
- 宿主端口可用 `WORKBENCH_PORT=9000 docker compose up --build` 调整；
- 容器内置 healthcheck（`/api/health`）。

### 本地直接运行（Python 3.11+）

```bash
python3 -m app.server            # 默认 0.0.0.0:8080，数据目录 ./data
WORKBENCH_PORT=9000 WORKBENCH_HOME=/var/lib/cpio-wb python3 -m app.server
```

首次启动会自动生成 19 个内置样本到 `$WORKBENCH_HOME/samples`，并在空数据目录时
发布一个「演示版 · 三段多段硬链接末体覆盖」，打开页面即可看到完整效果。

生成/重建样本文件（可选）：

```bash
python3 scripts/build_samples.py data/samples --force
```

### 运行测试

```bash
python3 -I tests/test_core.py
```

15 个测试覆盖：全部合法样本语义、14 类畸形样本的错误码/段号/偏移、
跨版本硬链接末体钉住、补丁叠版、压实下载与重导入一致性、raw/multipart 上传、
HTTP API 以及慢速下载不阻塞合入。

---

## 内置样本

| 样本 ID | 类型 | 说明 / 期望错误码 |
| --- | --- | --- |
| `legal-multiseg` | 合法 | 3 段（raw → gzip → raw），含零填充；第 1 段 `(seg1, dev0:0, ino100)` 组 `data/link-a`、`data/link-last` 共用末条正文 `SHARED-GROUP-BODY-v1`；第 2 段以同路径 `data/link-last` 新建文件覆盖，`data/link-a` 仍保留原正文 |
| `legal-hardlink` | 合法 | 单段三链接组 `assets/a.txt|b.txt|c.txt`（inode 500），末条携带 `LINKED-CONTENT-42`；压实下载重导入还原链接组 |
| `legal-gzip-prefix` | 合法 | 单段 gzip；`/root/secret.txt`、`./relative.txt`、`././deep/./x.txt` 前缀归一；含 `../usr/lib/os-release` 符号链接目标（目标中的 `..` 不校验） |
| `patch-update` | 补丁 | 覆盖 `etc/hosts`、`bin/sh`，新增 `etc/workbench.conf` |
| `patch-override-link` | 补丁 | 覆盖 `legal-hardlink` 组末条路径 `assets/c.txt`；补丁后 `a.txt`/`b.txt` 仍保留原正文 |
| `mal-bad-magic-head` | 畸形 | 段首坏魔数 → `bad_magic`（段 1，偏移 0） |
| `mal-bad-magic-seg2` | 畸形 | 合法第 1 段 + 填充 + 坏魔数 → `bad_magic`（**段 2**） |
| `mal-gzip-bad-magic` | 畸形 | `1f 9b` 伪 gzip 魔数 → `bad_magic` |
| `mal-nonhex-header` | 畸形 | inode 字段 `ZZZZZZZZ` → `non_hex_header`（含字段名） |
| `mal-name-no-nul` | 畸形 | 名称字段无尾零 → `name_missing_nul` |
| `mal-dotdot` | 畸形 | 路径 `../escape` → `path_escape` |
| `mal-dir-body` | 畸形 | 目录 `filesize=5` 带正文 → `dir_with_body` |
| `mal-trunc-header` | 畸形 | 110 字节头被截断 → `truncated` |
| `mal-trunc-data` | 畸形 | 声明 100 字节正文仅 10 字节 → `truncated`（正文偏移） |
| `mal-no-trailer` | 畸形 | 无 `TRAILER!!!` → `missing_trailer` |
| `mal-gzip-corrupt` | 畸形 | gzip CRC 尾被翻转 → `gzip_corrupt` |
| `mal-gzip-truncated` | 畸形 | gzip 流尾部被截 → `gzip_truncated` |
| `mal-gzip-toobig` | 畸形 | 解压产物 64 MiB + 1 零字节（压缩文件仅 ~64 KiB）→ `gzip_too_large` |
| `mal-unsupported-type` | 畸形 | `S_IFIFO` → `unsupported_type`（仅收目录/普通文件/符号链接） |

---

## 合并与硬链接语义（实现口径）

1. **分段成帧**：从上传文件起始跳过零填充；首两字节为 `1f 8b` 按 gzip 段处理
   （流式解压到 `tmp/seg-*.cpio`，输出累计超过 **64 MiB** 立即拒收）；
   否则要求六字节魔数 `070701`。一段 CPIO 解析到 `TRAILER!!!` 对齐结束后，
   继续跳过零填充寻找下一段，直到 EOF。
2. **头部校验**：110 字节头必须魔数正确；13 个 8 位字段必须为十六进制；
   名称字段长度 `namesize` 包含尾 NUL 且末字节必须为 `0`。
3. **路径归一**：去除所有前导 `/` 与重复前导 `./`，折叠 `.` 与空组件；
   任一组件为 `..` 即 `path_escape` 整包拒收。**符号链接目标字符串不做此校验。**
4. **类型白名单**：`S_IFDIR / S_IFREG / S_IFLNK`；目录必须 `filesize=0`。
5. **截断**：头部 / 名称 / 正文读取不足分别在对应偏移报 `truncated`；
   干净 EOF 前未见 `TRAILER!!!` 报 `missing_trailer`。
6. **路径覆盖**：同一归一化路径按出现顺序后覆盖前（跨段、跨补丁版本同理）。
7. **硬链接末体钉住**：在一次导入内，普通文件按
   `(段号, devmajor, devminor, inode)` 分组，成员数 ≥ 2 时，
   整组共享**最后一条出现记录**的正文（blob SHA-256 与大小），
   并在解析阶段把该正文引用钉到每个存活成员条目上。
   若末条路径随后被同包后段或之后的补丁覆盖，路径表中该槽位被新条目替换，
   但同组其余路径的条目仍指向被钉住的组正文。
8. **补丁叠版**：每个版本对应一次导入；补丁版本 = 父版本路径表的浅拷贝 +
   补丁解析结果按路径覆盖；父版本 `manifest.json` 永不修改。
9. **压实下载**：把版本最终路径表重写为**单个、未压缩** newc 段。
   所有输出 inode 重新分配（避免版本链/跨段 inode 撞号导致误并组）；
   仍存活 ≥2 成员的原链接组编码为共享 inode/nlink 的硬链接，
   正文放在路径序最后一个成员上（与「末条正文」口径一致）；
   其余条目各自带完整正文。`Content-Length` 由布局精确计算，
   正文按 1 MiB 块从 blob 文件流式写出。
10. **重导入一致**：下载镜像再导入后，路径集合、类型、模式、uid/gid/mtime、
    正文 SHA-256 与活跃链接组签名完全一致（页面「重导入一致性校验」与
    `POST /api/versions/{id}/reimport` 返回逐字段对比）。

---

## HTTP API

所有响应为 JSON（下载与正文端点除外）。拒收返回 `422`：

```json
{
  "ok": false,
  "error": {
    "code": "path_escape",
    "reason": "segment 1 offset 0x0: illegal path '../escape': ...",
    "segment": 1,
    "offset": 0,
    "offset_hex": "0x0",
    "source_offset": 0,
    "source_offset_hex": "0x0",
    "field": null
  }
}
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查、样本/版本计数 |
| GET | `/api/samples` | 内置样本目录（id、名称、分组、描述、期望错误码、大小） |
| GET | `/api/versions` | 版本摘要列表（按发布顺序） |
| POST | `/api/versions` | 建版。`Content-Type: application/json`  body `{"sample_id":"...","name":"可选"}`；或 `application/octet-stream` 原始归档字节（`X-Filename` 头，可 URL 编码）；或 `multipart/form-data`（文件字段 `file`，文本字段 `name`） |
| POST | `/api/versions/{id}/patches` | 以 `{id}` 为父版本追加补丁版，请求体同上 |
| GET | `/api/versions/{id}` | 完整 manifest：段清单（含每条目偏移/字段）、最终路径、树、链接组、统计、链 |
| GET | `/api/versions/{id}/download` | 流式下载压实单段无压缩 `070701` 镜像（`Content-Disposition` 附件） |
| GET | `/api/versions/{id}/file?path=<归一化路径>` | 流式读取某条目正文；符号链接带 `X-Symlink-Target`；`&download=1` 强制附件 |
| POST | `/api/versions/{id}/reimport` | 服务端把压实镜像落临时文件并重新建版，返回 `comparison` 一致性对比 |

curl 示例：

```bash
# 用内置合法样本建版
curl -s -X POST localhost:8080/api/versions \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":"legal-multiseg"}' | jq .

# 上传本地归档（原始字节流）
curl -s -X POST localhost:8080/api/versions \
  -H 'Content-Type: application/octet-stream' \
  -H 'X-Filename: my-image.cpio' \
  --data-binary @my-image.cpio

# multipart 上传
curl -s -X POST localhost:8080/api/versions \
  -F 'name=我的版本' -F 'file=@my-image.cpio'

# 对某版本追加补丁
curl -s -X POST localhost:8080/api/versions/<vid>/patches \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":"patch-update"}'

# 下载压实镜像并自行重导入核验
curl -OJ localhost:8080/api/versions/<vid>/download
```

---

## 数据与内存模型

```
$WORKBENCH_HOME/
  store.json                 # 版本摘要索引（原子替换 + 短锁）
  blobs/<sha256>             # 内容寻址正文（普通文件正文 / 符号链接目标）
  tmp/                       # gzip 解压段、blob 临时文件、重导入临时镜像
  uploads/<uuid>.bin         # 上传流式落盘（建版后归档进 versions/<vid>/source.bin）
  samples/<sample-id>.bin   # 代码生成的内置样本
  versions/<vid>/
    manifest.json            # 不可变完整清单（路径/树/段/链接/统计/链）
    source.bin               # 该版本导入的原始归档字节（审计用）
```

- 解析器只持有 64 KiB 读缓冲与 1 MiB 拷贝块；`filesize` 从不用于预分配内存；
- gzip 用 `zlib.decompressobj(31)` 分块解压并计数，超 64 MiB 即拒；
- 上传请求体直接流式写入 `uploads/`，不经过内存整体缓存；
- 版本发布先完成解析与 manifest 写盘，再在短锁内原子更新 `store.json`；
  解析失败不会创建版本目录/索引条目，已发布版本与服务进程不受影响；
- `ThreadingHTTPServer` 每连接一线程、`daemon_threads=True`；
  下载只读取不可变目录，不持有全局锁，慢客户端只阻塞自己的线程。

## 代码结构

```
app/
  server.py       # HTTP 路由、静态资源、下载/预览/重导入、启动与演示种子
  multipart.py    # 有界流式 multipart 解析
  errors.py       # ArchiveError / ApiError（段号、偏移、原因）
  reader.py       # 定长/分块顺序读取 + pushback + 流式拷贝
  cpio.py         # 070701 头/名称/对齐规则、路径归一、newc 流式写入
  segment.py      # 多段成帧、gzip 上限、逐条目校验与 Occurrence 提取
  blobs.py        # SHA-256 内容寻址磁盘存储
  model.py        # 硬链接末体钉住、路径覆盖、补丁叠加、树、压实规划与写出
  compare.py      # 重导入 manifest 指纹对比
  store.py        # 版本存储、索引、上传 spool、发布事务
  samplegen.py    # 19 个内置样本（5 合法 + 14 畸形）的确定性生成器
  web/            # 原生 HTML/CSS/JS 工作台（无构建、无外部 CDN）
tests/test_core.py
scripts/build_samples.py
Dockerfile / docker-compose.yml
```

## 环境要求

- Python 3.11+（开发与测试使用 3.11；容器使用 3.12-slim）；
- 无第三方运行时依赖；Docker Compose 仅在容器化部署时需要。
