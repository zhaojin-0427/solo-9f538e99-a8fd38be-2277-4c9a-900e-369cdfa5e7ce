# GST 薄归档转制服务（FastAPI + Docker Compose）

离线联调站拿到 GNU **薄归档（thin `.a`）** 后，薄归档里只保存成员头和路径，对象字节仍在只读构建卷上。
本服务按**库名**读取构建卷中的：

- GNU 薄归档 `!<thin>\n`（`ar --thin` 产物，含 `/` 符号表、`//` 长名表与有序成员头）；
- CI 留下的**有序成员路径 + SHA-256 清单**（`ci/manifest.json`）；
- 清单路径对应的 **ELF 可重定位对象（仅处理 `ET_REL` 的 `.o`）**。

然后流式转制为一个**自包含的 GNU 普通归档**：保留每个成员的**原字节与原顺序**，
不同目录下的同名成员（如两个 `foo.o`）作为独立成员全部保留，并生成与 GNU ar 兼容的
32 位大端符号表，使 GNU ld 的竞争符号仍按归档顺序命中**原先的首选对象**。

转换失败（魔数错 / 归档截断 / 清单不符 / 对象缺失 / 正文摘要不符等）只返回原因，
**不覆盖上一次发布的成品**，联调站始终可以下载最近一次成功产物。

---

## 1. 目录约定

构建卷（在 Compose 中以只读挂载到 `/build-volume`）：

```
build-volume/
  libraries/
    sample128/                 # 对象合计 128 MiB 的成功样包（16 × 8 MiB ELF .o）
      archive/libsample128.a   # GNU 薄归档
      ci/manifest.json         # 有序 members: [{path, sha256, size}, ...]
      objects/m00.o ... m15.o
      src/m00.s ...            # 生成样例用的汇编源（可留档）
    dupnames/                  # 两个不同目录的同名 foo.o + 竞争符号 who
      archive/libdupnames.a
      ci/manifest.json
      objects/dirA/foo.o       # a_only()=1, who()=100（归档首选）
      objects/dirB/foo.o       # b_only()=2, who()=200
    badmagic/                  # 坏魔数样例（薄归档魔数被破坏）
    truncated/                 # 截断样例（薄归档只剩 24 字节）
    ordermismatch/             # 成员清单顺序与薄归档不一致
    missingobject/             # 清单/薄归档引用的对象已缺失
    swaplast/                  # 末个对象等长换版（SHA-256 不符）
```

> 薄归档放在 `archive/` 子目录时，GNU ar 会把成员路径按**归档所在目录**记成
> `../objects/...`；服务在与 CI 清单（相对库目录）比对前会做路径基准归一化。
> 也兼容薄归档放在 `thin/` 或库根目录、清单为 `manifest.json` / `manifest.txt`
> （`sha256  path` 行式）等布局。

可写产物目录（Compose 挂载 `./artifacts:/artifacts`）：

```
artifacts/
  <lib>.a                  # 最近一次成功发布的普通归档（原子 rename 发布）
  <lib>.members.json       # 成员溯源：顺序、ar 名、源路径、SHA、尺寸、符号、读取字节
  <lib>.state.json         # last_success / last_failure / 最近 20 次历史
  metrics.jsonl            # 每次转制一条：对象读取字节、read 次数、新增文件峰值等
  .tmp/<lib>.<id>.part     # 转制中的临时归档（成功后原子改名，失败即删）
```

## 2. 用 Docker Compose 启动（推荐交付方式）

```bash
# 1) 生成样包与故障库的“上一次好成品”播种（需要宿主机有 gcc/as/ar）
./scripts/setup.sh            # 等价于 python3 scripts/make_samples.py

# 2) 构建并启动服务
docker compose up --build -d

# 3) 打开交互式 API 文档，从 /docs 转制和下载
#    http://localhost:8000/docs
#    也可打开简易控制台：http://localhost:8000/
docker compose logs -f converter
```

在 `/docs` 里：

1. 展开 `POST /api/libraries/{name}/convert`，点 **Try it out**，
   `name` 填 `sample128`，执行；响应里有成员数、**对象正文字节读取量**、
   **转制新增文件峰值**、成品 SHA 与下载 URL。
2. 展开 `GET /api/libraries/{name}/artifact`，`name=sample128` 执行，
   即可下载 `sample128.a`（Swagger 响应区有下载链接）。
3. 依次对 `badmagic / truncated / ordermismatch / missingobject / swaplast`
   执行 POST，可看到 422 与稳定错误码；再调 GET artifact，仍能下载到
   预置的上一次好成品（响应体 `previous_artifact` 也给出其 SHA/URL）。

下载也可以直接用：

```bash
curl -OJ http://localhost:8000/download/sample128
curl -OJ http://localhost:8000/api/libraries/dupnames/artifact
curl -s http://localhost:8000/api/metrics | python3 -m json.tool
```

### 在“未挂构建卷”的环境用 GNU ld 验收同名成员

`ldtest` 是独立 profile，只挂载 `./artifacts`（只读）和 `./ldtest`，
**不挂载 `./build-volume`**，容器内用显式 `ld` 做三个 freestanding 链接：

```bash
# 先在 /docs 转制 dupnames（或跑过 scripts/selfcheck.sh），使 artifacts/dupnames.a 存在
docker compose --profile ldtest run --rm ldtest
```

预期：`t_a` 退出码 1（选中第一个 `foo.o`/dirA 的 `a_only`）、
`t_b` 退出码 2（选中第二个 `foo.o`/dirB 的 `b_only`）、
`t_who` 退出码 100（竞争符号 `who` 命中原先首选的 dirA）。

## 3. 不用 Docker，直接在本机跑

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt     # fastapi + uvicorn
./scripts/setup.sh                            # 生成 build-volume/ 与 artifacts/ 播种

BUILD_VOLUME=$PWD/build-volume ARTIFACTS_DIR=$PWD/artifacts \
  .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://127.0.0.1:8000/docs
```

CLI 单次转制（也用于播种/排障）：

```bash
.venv/bin/python -m app.cli convert \
  --lib-dir build-volume/libraries/dupnames \
  --artifacts artifacts --name dupnames
.venv/bin/python -m app.cli list --volume build-volume
```

## 4. 一键自测（样例 + 实测 + GNU ld）

```bash
./scripts/selfcheck.sh
```

该脚本会：重新生成全部样包 → 跑 `tests/` 单元测试 → 启动 uvicorn →
用 `scripts/selfcheck.py` 打全部接口并由独立看门狗采样 artifacts 目录的
新增文件峰值 → 用 `scripts/verify_output.py` 逐成员比对原字节/SHA/顺序 →
`ar t` 结构检查 → `scripts/ldtest/run_ld_test.sh` 在干净目录用 GNU ld
验证两个同名成员与竞争符号。结果写入 `docs/selfcheck-results.json`，
LD 证据见 `docs/ld-test-report.txt`。

只跑 GNU ld 验收（任意已下载的成品归档）：

```bash
bash ldtest/run_ld_test.sh /path/to/dupnames.a /tmp/ld-work
```

## 5. HTTP 接口与错误码

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查、卷/产物目录、144 MiB 预算 |
| GET | `/api/libraries` | 列出 7 个样例库及上次成功/失败状态 |
| GET | `/api/libraries/{name}` | 库目录与完整 state/历史 |
| POST | `/api/libraries/{name}/convert` | 执行一次转制，返回读取/峰值指标 |
| GET | `/api/libraries/{name}/artifact` | 下载最近成功的 `<name>.a`（失败也可下载旧成品） |
| GET | `/download/{name}` | 上面的短别名 |
| GET | `/api/libraries/{name}/members` | 成员溯源 JSON |
| GET | `/api/metrics?limit=100` | 每次转制的读取字节/峰值/成败记录 |
| GET | `/docs` | Swagger UI（转制与下载的主入口） |

失败响应统一为 `422`（库不存在/成品不存在为 `404`）：

```json
{"ok": false,
 "error": {"code": "DIGEST_MISMATCH", "message": "...", "details": {...}},
 "previous_artifact": {"available": true, "download_url": "...", "sha256": "...", ...}}
```

| 错误码 | 触发条件（对应任务要求） |
|---|---|
| `ARCHIVE_MAGIC_INVALID` | 薄归档前 8 字节不是 `!<thin>\n`（魔数错） |
| `ARCHIVE_TRUNCATED` | 归档过短、ar 头不完整、内部成员数据越界（截断） |
| `ARCHIVE_HEADER_INVALID` | ar 结束标记/数字字段/长名引用损坏 |
| `MANIFEST_INVALID` | 清单 JSON/字段/SHA 格式非法 |
| `MANIFEST_MISMATCH` | 成员数、有序路径（归一化后）、尺寸与薄归档/实际对象不符（清单不符） |
| `OBJECT_MISSING` | 清单路径对象不存在或不可读（对象缺失） |
| `OBJECT_NOT_ELF` | 对象缺 `\x7fELF` 魔数或不是 `ET_REL`（仅处理 ELF .o） |
| `DIGEST_MISMATCH` | 流式复制时 SHA-256 与清单不一致（含末对象等长换版） |
| `LIBRARY_NOT_FOUND` / `ARTIFACT_NOT_FOUND` | 库目录缺失 / 尚无成功成品 |

## 6. 关键实现与约束如何满足

- **纯 Python 转制链路**：`app/thin.py` 解析 GNU 薄归档（跳过/内嵌处理 `/`、`//`，
  支持 `/<offset>` 长名与内联 `name/`）；`app/elf.py` 只读 ELF 头/节区/符号表，
  校验 `ET_REL` 并取已定义全局/弱符号；`app/arwriter.py` 流式写普通归档并生成
  GNU 大端符号表（重复竞争符号按成员顺序各占一个偏移）。服务镜像不需要 binutils。
- **原字节/原顺序/同名保留**：每个对象按清单顺序“先写 60 字节 ar 头、紧跟原始字节与
  偶对齐 `\n`”，不做任何重打包/去重；成员 ar 名取基名（与 GNU ar 打普通归档一致），
  两个 `foo.o/` 头各自独立。源路径等溯源信息进 `<lib>.members.json`。
- **读取字节实测、重读也算**：所有对象文件 `read()` 都经过 `app/meter.py` 的
  `MeteredReader` 计数（ELF 索引读 + 正文流式读 + 任何重读），按成员/阶段汇总，
  随响应、state、`metrics.jsonl` 与 `/api/metrics` 输出。
- **新增文件峰值 ≤ 144 MiB**：不落地对象副本；临时 part 即最终成品（`os.replace`
  原子改名，同一 inode 只计一次）；`PeakByteTracker` 实时汇总本次新建文件字节峰值，
  自测另有独立看门狗轮询 artifacts 目录交叉验证。128 MiB 样包实测峰值约 128.025 MiB。
- **失败保旧成品**：转换全程不触碰已有 `<lib>.a`；失败删 part、写 `last_failure`
  与指标，`last_success` 原样保留；故障样例还预置了上一次好成品可直接下载。

详细实测数据与待补项见 [`docs/REPORT.md`](docs/REPORT.md)，机器可读结果见
[`docs/selfcheck-results.json`](docs/selfcheck-results.json)。

## 7. 目录结构

```
app/             FastAPI 服务与转制引擎（config/errors/meter/elf/thin/manifest/arwriter/arreader/state/converter/main/cli）
scripts/
  make_samples.py  生成 128 MiB 样包与五类故障样例并播种好成品（标准库 + gcc/as/ar）
  selfcheck.py     API 端到端检查 + 独立磁盘峰值看门狗
  selfcheck.sh     一键全流程（单测 + 服务 + API + 字节核对 + ar + GNU ld）
  verify_output.py 成品归档逐成员原字节/SHA/顺序核对
  setup.sh         仅生成样包
tests/test_core.py 计量、峰值、端到端转换与五类故障/旧成品保留单测
ldtest/           无构建卷环境的 GNU ld 验收脚本与 freestanding 测试源
Dockerfile        服务镜像（python:3.11-slim + requirements）
Dockerfile.ldtest ld 验收镜像（gcc:12-bookworm）
docker-compose.yml converter（挂载只读 build-volume、可写 artifacts）+ ldtest profile
docs/             交付报告、自测 JSON、LD 证据
```
