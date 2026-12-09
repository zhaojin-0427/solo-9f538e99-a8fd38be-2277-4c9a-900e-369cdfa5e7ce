# 交付报告：GST 薄归档转制服务

- 交付日期：2026-12-09
- 工作区：`/workspace`（git 初始提交为空树；全部为本次新增文件）
- 运行环境（实测机）：Debian 12，Linux 7.0，x86_64，Python 3.11.2，
  GNU ld / GNU ar / GNU as 2.40（Binutils 2.40），gcc 12.2.0；12 核 / 14 GiB / 磁盘可用 80 GiB
- 一键自测：`./scripts/selfcheck.sh` → **退出码 0；API 检查 40/40 PASS；单元测试 4/4 OK；
  成品字节核对 2 组全部 VERIFY OK；GNU ld 三场景全部 PASS**
- 机器可读结果：[`selfcheck-results.json`](selfcheck-results.json)（最终交付运行，40 项检查全过）；
  完整运行日志：[`selfcheck-delivery.log`](selfcheck-delivery.log)；
  LD 原始证据：[`ld-test-report.txt`](ld-test-report.txt)、[`ld-test-console.log`](ld-test-console.log)

---

## 1. 需求理解与实现总览

离线联调站拿到的 GNU 薄 `.a` 只含 ar 头与外部对象路径，对象正文仍在只读构建卷。
本服务用 FastAPI 暴露「按库名转制」接口，读取构建卷中的薄归档与 CI 有序成员路径/
SHA-256 清单，校验后把每个 ELF `.o` 的**原字节、原顺序**流式写入一个自包含的 GNU 普通
归档（含与 GNU ar 兼容的符号表），供联调站下载；任何校验失败都给出稳定原因码，且不破坏
上一次发布的成品。

实现为纯 Python 转换链路（服务镜像无需 binutils），共 13 个模块：

| 模块 | 职责 |
|---|---|
| `app/thin.py` | GNU 薄归档解析：`!<thin>\n` 魔数、60 字节 ar 头、`/` 符号表与 `//` 长名表内嵌数据、`/<offset>` 长名引用、内联 `name/`、截断/坏头检测 |
| `app/manifest.py` | `ci/manifest.json`（兼容 `manifest.txt` 的 `sha256 path`）加载、SHA 格式校验、薄归档↔清单有序交叉校验、路径基准归一化与目录逃逸防护 |
| `app/elf.py` | ELF32/64、大/小端解析；强制 `\x7fELF` 与 `e_type=ET_REL`；提取已定义 GLOBAL/WEAK/GNU_UNIQUE 符号（按 `.symtab` 顺序） |
| `app/arwriter.py` | 流式普通归档写出：`!<arch>\n`、大端 32 位 armap（count+offsets+NUL 名）、`//` 长名表、逐成员「头+原字节+偶对齐」；同名基名成员重复保留 |
| `app/arreader.py` | 普通归档读取器（自测/核对用），解码长名并给出每个成员的数据区间 |
| `app/meter.py` | `ReadMeter/MeteredReader`（对象 `read()` 字节与次数全计数，重读也算）；`PeakByteTracker/TrackedWriter`（本次新建文件字节峰值） |
| `app/converter.py` | 编排：发现→解析→清单核对→ELF 索引→流式哈希+写归档→校验摘要→fsync→原子发布→成员 sidecar/state/metrics；全阶段失败记录且保留旧成品 |
| `app/state.py` | `<lib>.state.json`、`<lib>.members.json` 原子写、`metrics.jsonl` 追加与读取、上次成品信息 |
| `app/main.py` | FastAPI 路由、中文 OpenAPI 描述、统一错误体（带 `previous_artifact`）、`/` 简易控制台、`/docs` Swagger |
| `app/config.py` / `app/errors.py` / `app/cli.py` | 环境配置（卷/产物目录/144 MiB 预算）、原因码与异常、命令行入口 |

部署件：`Dockerfile`（`python:3.11-slim-bookworm` + 锁定的 fastapi/uvicorn）、
`Dockerfile.ldtest`（`gcc:12-bookworm`，仅 LD profile）、`docker-compose.yml`
（`converter` 挂载 `./build-volume:/build-volume:ro` 与 `./artifacts:/artifacts`，
端口 8000，带 healthcheck；`ldtest` profile 只挂 artifacts 只读与 ldtest 脚本，
**不挂构建卷**）。

### 关键格式事实（均经实测确认）

- GNU `ar --thin rcs` 产物：8 字节 `!<thin>\n`；首个成员 `/` 是内嵌的大端符号表
  （`>I count` + `>I offsets` + NUL 名）；随后 `//` 长名表为 `name/\n` 记录；
  外部对象成员**只有 60 字节头、没有数据块**，size 字段仍记录外部对象大小，
  下一个头紧跟其后。
- 薄归档位于子目录（如 `archive/`）时，GNU ar 把成员路径按**归档所在目录**改写为
  `../objects/a.o`；服务在比对前以 `thin_path.parent` 为基准 `resolve` 并转回相对
  库目录的 POSIX 路径（根目录薄归档则保持 `objects/a.o`），因此不会把路径基准差异
  误报为清单不符；真正的顺序/成员差异仍能检出。
- 普通归档中 `ar rcs dirA/foo.o dirB/foo.o` 的两个成员头都叫 `foo.o/`（基名），
  符号表含 4 条记录 `a_only@0x6e, who@0x6e, b_only@0x55a, who@0x55a`，重复 `who`
  按成员顺序各带偏移。本服务对同一样例写出的归档为 **2630 字节，armap 与 GNU ar
  逐字节一致**（同样的 count/offsets/names），GNU ar `ar t` 输出两个 `foo.o`，
  `ranlib` 接受。

## 2. 样包与故障样例（`scripts/make_samples.py` 可复现生成）

| 库 | 内容 | 用途 |
|---|---|---|
| `sample128` | 16 个真实 ELF `.o`（`as` 生成 8 MiB PROGBITS `.bigdata` + 全局对象/函数符号），每个 8,389,424 B，**合计 134,230,784 B = 128.0125 MiB**；薄归档 + 带 size/sha256 的清单 | 128 MiB 主样包、读取量与峰值实测 |
| `dupnames` | `objects/dirA/foo.o`（`a_only`=1、`who`=100）与 `objects/dirB/foo.o`（`b_only`=2、`who`=200），两个同名 `foo.o` | 同名成员保留 + GNU ld 首选符号验收 |
| `badmagic` | 薄归档魔数改写为 `NOT-A-GNU-THIN-ARCHIVE` | `ARCHIVE_MAGIC_INVALID` |
| `truncated` | 合法薄归档截断到 24 字节（魔数 + 16 字节头） | `ARCHIVE_TRUNCATED`（在 0x8 处不足 60 字节头） |
| `ordermismatch` | 清单顺序 `[o0,o1,o2]`，薄归档重建为 `[o2,o0,o1]` | `MANIFEST_MISMATCH`（报告 position 0 双方路径） |
| `missingobject` | 薄归档/清单含 `objects/gone.o`，播种后删除该文件 | `OBJECT_MISSING` |
| `swaplast` | 末对象 `last.o` 用仅翻转首字节的**等长**汇编变体替换（880 B，SHA 改变，ELF 结构仍合法） | `DIGEST_MISMATCH`（期望/实测 SHA 都返回） |

五个故障库在生成故障状态前，都先用真实转换引擎对良好基线播种了
`artifacts/<lib>.a`（及 state/members/metrics），因此 Compose 起来后**无需先成功
转制故障库**，即可验证“报错同时仍能下载上一次成品”。增强后的生成器对
`sample128` 与 `dupnames` 也同样播种好成品，所以只跑 `./scripts/setup.sh` 后，
`docker compose --profile ldtest run --rm ldtest` 也能直接拿到
`artifacts/dupnames.a`。`scripts/selfcheck.sh` 每次会重建整个 `build-volume/`
与 `artifacts/`，结果可重复；所有归档字节由确定性写出（mtime/uid/gid 置 0、
模式取 0644），多次运行的成品 SHA 一致（sample128 始终为
`f525aad4…12ad17`，dupnames 始终为 `f5a4022b…1e1e1`）。

## 3. 实测结果（最后一次 `./scripts/selfcheck.sh`，退出码 0）

### 3.1 128 MiB 样包：读取字节数与新增文件峰值

| 指标 | 实测值 |
|---|---|
| 16 个对象逻辑合计（`sum st_size` / 清单 size） | **134,230,784 B = 128.0125 MiB** |
| 转制实际计量的对象正文读取 `object_bytes_read` | **134,242,560 B = 128.0237 MiB** |
| 其中正文流式读取 | 134,230,784 B（与逻辑合计逐字节相等，每对象一次完整读） |
| 其中 ELF 索引元数据读（ELF 头/节区表/symtab/strtab） | 11,776 B（736 B × 16；经同一计量器计数） |
| `read()` 调用次数 | **224**（每对象正文按 1 MiB 分块约 9 次读 + ELF 索引约 6 次小读） |
| 新成品归档大小 | 134,232,312 B = 128.0139 MiB |
| 成品 SHA-256 | `f525aad45d9c3306c72d92704d417de73b013469f53066b72ff4997c8c12ad17`（多次运行一致） |
| 引擎 `PeakByteTracker` 峰值（part/成品同一 inode + members/state 等新文件） | 最终交付运行主转制 **134,243,755 B = 128.0250 MiB**；同次运行第二次转制（state 历史更长）峰值 134,244,082 B |
| 独立看门狗（5 ms 轮询 artifacts，按“基线后新路径”求和）峰值 | 最终交付运行 **134,232,312 B = 128.0139 MiB**：该轮 setup 已预播种 `sample128.a`，基线含成品路径，看门狗只计新出现的 `.part` 全尺寸 |
| 干净产物目录下的对照运行（生成器不预播种 sample128） | 引擎与看门狗峰值**同为 134,243,428 B = 128.0250 MiB**，二者互证 |
| 预算上限 | 144 MiB = 150,994,944 B；所有实测峰值均**未超限，最小余量 16,750,862 B ≈ 15.97 MiB** |
| 引擎报告转制耗时（热页缓存） | 0.349 s（selfcheck 端到端 POST 0.357 s；此前一轮 0.383/0.394 s） |

说明：计量口径是“对象文件上所有 `read()` 返回字节数”，ELF 索引的 seek+read 与
正文流式读都计入；若未来实现先哈希再复制造成二次通读，计量会如实翻倍（任务要求
“重读也算”，本实现通过单一 `MeteredReader` 与分阶段 `phase_bytes` 让该口径可审计，
单元测试 `test_reader_counts_every_read_including_rereads` 用 100+300+全量 1000
两次读断言计量为 1400）。每次转制的上述数字同时写入 API 响应、
`artifacts/<lib>.state.json` 的 `last_success/history` 与 `artifacts/metrics.jsonl`，
并由 `GET /api/metrics` 汇总。最终交付运行的 `metrics.jsonl` 共 15 条记录
（`setup` 播种 7 个库各 1 条成功；selfcheck API 侧 sample128 两次、dupnames 一次、
五故障各一次失败），sample128 三次成功转制的对象读取量均为 134,242,560 B。

磁盘峰值设计要点：转换不产生对象副本；临时文件
`artifacts/.tmp/<lib>.<id>.part` 顺序增长到归档全尺寸后 `os.replace` 原子改名为
`artifacts/<lib>.a`——临时文件与新成品是同一 inode，峰值只计一次；随后写的
`<lib>.members.json`（约 5.7 KB）与 `<lib>.state.json`（约 5–11 KB，随历史增长）
也被 tracker 计入，故峰值比纯载荷多约 11 KB。自测看门狗不依赖引擎自报，独立扫描
目录求和：干净产物目录的对照运行中与引擎峰值完全相同（134,243,428 B）；最终交付
运行因 setup 已预播种 `sample128.a`（进入看门狗基线），看门狗只计新 `.part`
（134,232,312 B），引擎口径则为 134,243,755–134,244,082 B，两种口径都远低于
144 MiB 上限。

### 3.2 接口与故障矩阵（`scripts/selfcheck.py`，40/40 PASS）

- `/api/health`、`/api/libraries`（7 个库齐全）通过；
- `sample128` 两次转制均 200，下载字节数与 SHA-256 和响应一致，原子替换后再次下载
  稳定；
- `dupnames` 转制 200，成员 `ar_name` 顺序为 `['foo.o','foo.o']`，源路径为
  `objects/dirA/foo.o`、`objects/dirB/foo.o`，两者符号表均含 `who` 且 A 在前；
- 五个故障样例 POST 均返回 **HTTP 422** 与预期码：

  | 库 | 实际错误码 | 关键原因（实测报文摘要） | 旧成品下载 |
  |---|---|---|---|
  | badmagic | `ARCHIVE_MAGIC_INVALID` | 期望 `213c7468696e3e0a`，实际 `4e4f542d412d474e`（`NOT-A-GN`） | 200，SHA `62c562ea…17cc3` 与播种一致 |
  | truncated | `ARCHIVE_TRUNCATED` | 在偏移 0x8 处剩余 16 字节，不足 60 字节 ar 头 | 200，SHA `e95d0a76…4d5` 一致 |
  | ordermismatch | `MANIFEST_MISMATCH` | 第 1 位：薄归档 `../objects/o2.o`（归一化 `objects/o2.o`）≠ 清单 `objects/o0.o` | 200，SHA `3fc962e7…448` 一致 |
  | missingobject | `OBJECT_MISSING` | 第 2 项 `objects/gone.o` 解析路径不存在 | 200，SHA `82d32ce5…619` 一致 |
  | swaplast | `DIGEST_MISMATCH` | `objects/last.o` 期望 `c1dc391d…67173`，实测 `bee01b82…`（等长换版） | 200，SHA `d8211147…58de8` 一致 |

  每个失败响应都带 `previous_artifact`（URL/size/sha256/published_at/member_count）；
  随后 `GET /api/libraries/<name>` 显示 `state.last_failure.code` 为对应码且
  `last_success` 完整保留；`metrics.jsonl` 中五个失败库各有一条失败记录。
- 未知库转制 → 404 `LIBRARY_NOT_FOUND`；未知成品下载 → 404 `ARTIFACT_NOT_FOUND`。
- `GET /api/metrics` 窗口内可见全部 sample128 成功记录（读取字节均 >0）与五个失败库。

### 3.3 成品字节/顺序核对（`scripts/verify_output.py`）

- `sample128.a`：16 个成员按序 `ar_name=m00.o…m15.o`，每个内嵌字节与
  `build-volume/.../objects/mXX.o` **逐字节相同**，SHA 与清单一致 → `VERIFY OK`。
- `dupnames.a`：两个成员均名为 `foo.o`（重复名作为独立条目保留），分别与
  `objects/dirA/foo.o`、`objects/dirB/foo.o` 逐字节相同 → `VERIFY OK`。
- GNU ar 视角：`ar t sample128.a` 输出 16 个 `mXX.o`；`ar t dupnames.a` 输出两行
  `foo.o`；五个故障库的播种旧成品均被 `ar t` 识别为合法归档（2/3/3/2/3 成员）。
- 单元测试 `tests/test_core.py` 4/4 通过：计量器重读计数、峰值 tracker 改名只计一次、
  端到端同名成员字节/顺序/armap、五类故障码与“失败后 `resilient.a` SHA 不变”。

### 3.4 无构建卷环境的 GNU ld 实测（核心验收）

脚本 `ldtest/run_ld_test.sh` 把**下载得到的 `dupnames.a` 单独复制进全新临时目录**
（命名 `conv.a`），只编译 freestanding 测试对象（无 libc/crt，`_start` +
`exit.s` 的 `exit(2)` 系统调用桩），然后用**显式 `ld`** 链接并运行：

| 场景 | 链接的未定义符号 | ld 地图选择 | 程序退出码 | 期望 | 结果 |
|---|---|---|---|---|---|
| `t_a` | `a_only` | `conv.a(foo.o)  t_a.o (a_only)` → 第一个同名成员 dirA | **1** | 1 | PASS |
| `t_b` | `b_only` | `conv.a(foo.o)  t_b.o (b_only)` → 第二个同名成员 dirB | **2** | 2 | PASS |
| `t_who` | `who`（两成员竞争定义） | `conv.a(foo.o)  t_who.o (who)` → 符号表顺序首个 `who`（dirA） | **100**（dirA 返回值） | 100 | PASS |

三条 `ld` 均无错误（`.ld.err` 为 0 字节），`ld -Map` 与 `nm` 证据存于
[`ld-test-report.txt`](ld-test-report.txt)。脚本还用 `strings conv.a | grep
build-volume` 断言归档内不含任何构建卷路径串（成员名是基名 `foo.o`，对象未带调试
路径），证明普通归档自包含；整个链接过程不接触 `/workspace/build-volume`。
这正对应任务要求：**未挂构建卷时，两个同名成员各自可链接，竞争符号仍命中原先的
首选对象**（归档/符号表顺序即 CI 清单顺序）。

> 补充观察（已在原型阶段记录）：若写一个同时引用 `a_only()` 与 `b_only()` 的程序，
> ld 会先后抽取两个同名成员，二者都强定义全局 `who`，最终报
> `multiple definition of 'who'`——这是强符号的正常语义；因此验收采用三个独立
> 链接场景分别证明“成员 A 可链接 / 成员 B 可链接 / 竞争符号首选 A”，与任务表述一致。

### 3.5 Docker Compose 与 /docs

- `docker-compose.yml` 已用 YAML 解析校验：服务 `converter`（`8000:8000`、
  `./build-volume:/build-volume:ro`、`./artifacts:/artifacts`、healthcheck）与
  profile `ldtest`（仅 `./artifacts:/artifacts:ro` + `./ldtest:/ldtest:ro`，
  入口脚本参数 `/artifacts/dupnames.a`）。
- 服务的容器启动命令 `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`
  与本机自测所用命令完全一致；自测中的 HTTP 流量即该 ASGI 应用经 uvicorn 提供。
- `/docs`（Swagger UI）由 FastAPI 自动提供，所有端点带中文 summary/描述与错误码
  说明；`/` 另有一个零依赖简易控制台（列库、转制、下载、展示读取/峰值指标）。

## 4. 交付前检查记录

- `bash -n` 与 `python -m compileall` 对脚本/包做语法检查（自测流水线已实际
  执行全部 Python 与 shell 脚本，等价于通过）。
- `./scripts/selfcheck.sh` 全流程退出码 0（重建样包 → 单测 → 起服务 → 40 项 API
  检查 → `verify_output` 两组 → `ar t` → GNU ld 三场景），完整日志随附
  [`docs/selfcheck-delivery.log`](selfcheck-delivery.log)；汇总
  `docs/selfcheck-results.json` 中 `failures: []`、`checks: 40`。
- `git status`：初始提交为空树（0 tracked files）；本次新增
  `app/`、`scripts/`、`tests/`、`ldtest/`、`docs/`、`README.md`、
  `requirements.txt`、`Dockerfile`、`Dockerfile.ldtest`、`docker-compose.yml`、
  `.gitignore`。`build-volume/`（约 129 MB 样包）与 `artifacts/`（约 129 MB，含
  128 MiB 成品）按 `.gitignore` 不入库但**已在工作区生成就位**，Compose 绑定挂载
  可直接使用；`.venv/`、`__pycache__/`、`.selfcheck-downloads/` 已忽略/清理。
- 未执行 git commit（按约定仅在用户明确要求时提交）。

## 5. 待补项 / 已知限制

1. **本交付沙箱没有 Docker 运行时**（无 `docker`/`podman`/`nerdctl`，无
   `/var/run/docker.sock`），因此 `docker compose up --build` 与
   `docker compose --profile ldtest run ldtest` 未能在本机实跑；Compose YAML、
   Dockerfile、构建依赖（`requirements.txt` 锁定版本已在同版本 Python 3.11 venv
   安装并跑通）与 LD 容器脚本/挂载语义均已逐项核对，LD 验收在宿主机用与
   `gcc:12-bookworm` 同版本的 GNU ld 2.40/gcc 12.2 完成。**建议在有 Docker 的
   交付环境按 README 第 2 节再跑一次 compose 全链路**作为签收。
2. 样包生成（`scripts/make_samples.py` / `setup.sh`）依赖宿主机 `gcc/as/ar`；
   服务镜像本身是纯 Python、不含 binutils（转制不需要）。当前流程要求先
   `./scripts/setup.sh` 再 `docker compose up`；工作区已生成好 `build-volume/` 与
   `artifacts/`，故本机/本工作区直接 `compose up` 即可。若希望全新检出后一条命令
   完成，可增加一个带 binutils 的一次性 init 容器或在镜像 entrypoint 中生成样包。
3. 符号表仅实现 GNU 32 位 big-endian armap（`/`），要求所有成员头偏移
   `< 2^32`（输出归档约 128 MiB，远未触及）；超过 4 GiB 的库需补 64 位
   `__SYM64/` armap。
4. ELF 处理聚焦验收所需：magic/类别/字节序/`ET_REL` 与已定义全局符号提取；
   未做机器架构与重定位兼容性校验（样例为 x86-64；解析器本身支持 32/64 位与
   大小端）。
5. 服务为同步转换 + 进程内全局串行锁（离线单站、低并发）；128 MiB 样包热缓存
   约 0.4 s。面向多用户/超大库可改为后台任务 + 状态轮询、每库锁与多 worker
   （注意并发转换会叠加新增文件峰值，需要全局/配额控制）。
6. 清单只做格式与 SHA-256/顺序/尺寸校验，未做清单签名或来源认证；构建卷以
   `:ro` 挂载且有路径逃逸防护，但 CI 清单信任链（签名/产物 provenance）待补。
7. 接口未加鉴权/TLS（定位为离线内网站点）；若跨网络部署需在网关层加认证与
   HTTPS。失败目前 fail-fast 返回首个错误，后续可聚合返回全部成员问题。
8. 本机 Python 缺 `ensurepip`/`pip`（Debian 裁剪），验证用 `.venv` 经
   get-pip 引导后安装依赖；标准 Debian/python.org 环境的 `python3 -m venv`
   自带 pip，README 命令不受影响。

## 6. 复现实验的最短路径

```bash
./scripts/selfcheck.sh                 # 全量自测（退出码 0 即全部通过）
# 或分步：
./scripts/setup.sh
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 浏览器打开 http://127.0.0.1:8000/docs → POST /api/libraries/sample128/convert
# → GET  /api/libraries/dupnames/artifact 下载
bash ldtest/run_ld_test.sh artifacts/dupnames.a /tmp/ld-verify
```
