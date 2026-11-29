# 构建筛选 · Build Filter

单仓流水线（monorepo）的镜像构建筛选服务。选择发布分支、候选分支和浅拉取深度上限后，服务：

1. **记录两端提交**（创建会话时用 `git ls-remote` 固定 SHA）；
2. 只用**限深浅拉取**取得的历史计算合并基准；
3. 合并基准**唯一且可信**时，按「基准 → 候选提交」的目录变化给出镜像构建清单；
4. 基准缺失、不唯一或受浅历史限制无法确认时，**建议全量构建**。

发布分支是产出镜像的一侧，候选分支只用于比较。公共目录（默认 `shared`、`deploy`）有任何变化，全部镜像重建。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

首次启动会在数据卷里生成样仓（`/data/sample-repo`）。数据（会话 JSON 与每个会话的裸缓存仓库）保存在命名卷 `build-filter-data`。Compose 默认开启演示用故障开关（`DEMO_FAULTS=1`），会话页会出现「故障演示」卡片。

```bash
docker compose down          # 停止
docker compose down -v       # 停止并删除数据卷（重新生成样仓）
```

## 本地运行（不使用 Docker）

需要 Python 3.10+ 与 git：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python wsgi.py               # http://127.0.0.1:5000
```

生产式启动（与容器一致）：

```bash
DATA_DIR=./data gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 wsgi:app
```

运行测试：

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
```

## 页面操作

1. 在首页选择**发布分支**、**候选分支**和**浅拉取深度上限**，创建会话。
2. 会话页点「开始限深拉取」，每步按 `FETCH_STEP` 加深（不超过上限）。
3. 「暂停拉取」后，可在同一页向样仓的发布/候选分支**提交并推进分支**。
4. 「继续拉取」后仍按**创建时记录的提交**计算；页面同时显示当前分支 tip 与「已推进」标记。
5. 基准确认后可看到：两端提交、基准提交、基准→候选的目录变化、构建清单与选择依据。
6. 已到深度上限仍未确认时，点「分析当前状态」得到全量构建建议及原因码。

### 拉取失败与中断

- **单端失败**：一步里只要有一端拉取失败，整步作废（暂存缓存被丢弃），会话深度不变。页面顶部标出**失败端**与错误，「两端提交」表对应端显示「最近一步失败」；「分析当前状态」只复查上一次**两端都成功且已记入进度**的历史（及其实测深度）。故障解除后点「重试本步」，仍按创建时记录的提交从原深度继续。
- **保存进度前退出**：两端都拉完后若进程在保存进度前退出，重启后的第一次读取会比对缓存代际与进度记录。发现缓存已换但进度未存时，自动恢复上一代缓存，复查与重试用原深度。页面显示「复查与重试只用深度 N 的历史」。
- 「分析当前状态」在没有任何已记入进度的历史时不会凭空给出全量结论，只提示先重试。

### 演示两种故障（Compose）

`docker compose up --build` 默认开启 `DEMO_FAULTS=1`，会话页会出现「故障演示」卡片：

1. 创建 `main ← feature/deep`、深度上限 `8` 的会话，先拉一步（深度 2，两端都成功）。
2. 把**候选端**故障深度设为 `4`，再点「再拉取一步」→ 顶部标出「候选端」失败，深度仍为 2；点「分析当前状态」→ 结论仍是深度 2 的「限深 2 内尚未找到合并基准」。
3. 故障仍开着时点「重试本步」→ 再次失败；把故障改回 `0` 后重试 → 从深度 2 加深到 4，随后可继续到上限得到 `shallow-limited` 全量建议。
4. **进程退出**演示：另建 `main ← feature/api-tweak`、上限 `6` 的会话，拉一步后把「保存进度前退出」设为 `4` 并点击拉取。把 `DEMO_CRASH_EXIT` 设为 `1` 时 worker 会真正退出（gunicorn 自动重启 worker）；刷新页面即见深度仍为 2 的恢复提示，重试从深度 2 继续。

`DEMO_*` 与 `FAULT_*` 都是演示开关，生产部署请设为 `0`。

## 样仓分支速查

样仓由 `app/sampledata.py` 生成，可用于演示各种结论：

| 发布分支 | 候选分支 | 预期 |
| --- | --- | --- |
| `main` | `feature/api-tweak` | 唯一基准，只构建 `api` |
| `main` | `feature/web-move` | 唯一基准，`api` 与 `web` 都构建（文件跨目录移动） |
| `main` | `feature/deploy` | 公共目录 `deploy/` 变化，全部构建 |
| `main` | `feature/deep` | 低深度时受浅历史限制 → 全量；加大深度后可确认 |
| `criss-a` | `criss-b` | 两个合并基准 → 全量 |
| `main` | `feature/orphan` | 无共同祖先（基准缺失）→ 全量 |

## 设计要点

### 固定提交与暂停语义

- 创建会话时立即解析并保存两端 SHA（`pinned.release` / `pinned.candidate`）。
- 之后每一步 `git fetch --depth=N <url> <sha>` 都使用**这两个固定 SHA**，而不是分支名。
- 因此暂停期间推进分支只改变 `live_tips`，不会改变本会话的比较对象；页面会并排显示记录提交与当前 tip。
- 推进操作直接写入样仓的裸仓库（`read-tree` + `update-index` + `commit-tree` + `update-ref` 带旧值校验），无需工作区。

### 浅历史下的基准可信规则

设浅边界集合为 `B`（`.git/shallow` 中的提交，其父提交被截断）。计算得到的唯一合并基准 `M` 只有在**所有浅边界都能从 `M` 到达**（即都是 `M` 的祖先）时才被确认。

理由：被隐藏的提交都位于某个边界之下；若每个边界都是 `M` 的祖先，则所有隐藏提交也都是 `M` 的祖先，不可能与 `M` 并列成为另一个极大共同祖先。此时截断图上的唯一基准就是完整历史上的唯一基准。

反之，若存在不在 `M` 祖先范围内的浅边界，截断处可能藏有第二个基准：未到上限则继续加深（阶段 `partial`），已到上限则给出全量建议（原因码 `shallow-limited`）。找不到基准时同理；完全没有浅边界却找不到基准，说明历史确实无共同祖先（`no-base`）。

### 目录变化与镜像映射

`git diff --name-status -z --find-renames <base> <candidate>`：

- **重命名**记录计入**新旧两边**，文件跨镜像目录移动时两个镜像都会被选中。
- 复制的源路径不计入，目标路径计入。
- 删除计原路径，新增计新路径。
- 公共目录命中 → 全部镜像；否则每个至少命中一个路径的镜像入选；未命中任何配置目录的路径会在页面列出但不触发构建。
- 路径按目录前缀匹配（`services/api` 不会误匹配 `services/api-v2`）。

### 拉取与进度的原子性

- 每步先把已提交缓存复制到 `caches/<id>.next`（对象文件硬链接，不复制对象库），在**暂存代际**上拉取两端。
- 任一端失败：删除暂存代际，只记录失败端与错误；已提交缓存、深度与分析保持不变。
- 两端都成功：在暂存代际上计算，然后依次执行
  1. 写入本步的代际号（`build-filter-generation`）；
  2. 把暂存代际换到 `caches/<id>.git`，旧代际保留为 `.git.prev`；
  3. 保存会话记录（深度、两端状态、分析、`committed` 快照、代际号）；
  4. 写入 `caches/<id>.progress.json` 进度标记；
  5. 删除 `.git.prev`。
- 重启读取时：若缓存内代际号 ≠ 会话记录代际号，且进度标记也未确认该代际，说明进程死在第 3 步之前——把 `.git.prev` 换回、会话按 `committed` 快照显示，复查与重试均用原深度。若缓存代际与记录一致，清理残留的 `.git.prev`。
- 「分析当前状态」只读取已提交代际；有失败步时沿用上次已记入进度的分析，不会用半拉取历史生成新结论。

## 配置

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `./data` | 会话与缓存仓库根目录 |
| `SAMPLE_REPO_PATH` | `$DATA_DIR/sample-repo` | 样仓路径（缺失时自动生成） |
| `COMMON_PATHS` | `shared,deploy` | 公共目录，逗号分隔 |
| `IMAGES_JSON` | 内置 `api`/`web` | 镜像配置，如 `[{"name":"api","dirs":["services/api"]}]` |
| `FETCH_STEP` | `2` | 每次加深的深度步长 |
| `DEFAULT_MAX_DEPTH` | `20` | 首页深度上限默认值（硬上限 100） |
| `FETCH_TIMEOUT` | `180` | 单次拉取超时（秒） |
| `FLASK_SECRET_KEY` | 开发用占位 | 会话 flash 消息签名 |
| `DEMO_FAULTS` | `1` | 显示会话页的故障演示卡片（生产设 `0`） |
| `DEMO_CRASH_EXIT` | `0` | 设为 `1` 时「保存进度前退出」演示会真正退出 worker |
| `SEED_SAMPLE_REPO` | `1` | 设为 `0` 关闭自动生成样仓 |

服务按 `IMAGES_JSON` 决定镜像；样仓内路径需与之对应。

## 主要文件

```
app/
  __init__.py     Flask 应用工厂与路由
  config.py       环境配置、镜像/公共目录校验
  gitops.py       git CLI 封装、diff 解析、构建选择、样仓推进
  store.py        会话持久化、拉取/暂停/Fetch 状态机、基准可信判断
  sampledata.py   样仓生成
  templates/      首页、会话页、状态片段
  static/         样式
tests/            单元 + 真实 git 集成 + HTTP 流程测试
wsgi.py           入口
Dockerfile / docker-compose.yml
```

## 已知限制与余项

- **单进程写入**：会话 JSON 与进程内锁假定单 worker（Compose 中固定 `--workers 1 --threads 8`）。多进程部署需改为共享存储/数据库与跨进程锁。
- **缓存代际切换的崩溃窗口**：代际号在缓存与会话记录之间比对，`.git.prev` 用于回滚。目录替换依赖同一文件系统（数据卷内成立）；若数据卷跨文件系统则 `os.replace` 会失败，需改为同盘临时目录。
- **记录提交必须仍可取得**：若样仓强制推送后执行 GC 清掉被记录的提交，`git fetch <sha>` 会失败。当前样仓关闭自动 GC；接入真实仓库时应关闭服务端 `gc.auto`/保留策略，或固定到不可变的 tag/引用。
- 服务端需允许按 SHA 拉取（样仓已配置 `uploadpack.allowAnySHA1InWant` 与 `uploadpack.allowReachableSHA1InWant`）；真实远端若禁止按 SHA 获取，需要改为拉取分支 ref 并在本地校验 SHA。
- 浅拉取以整仓 `.git/shallow` 记录，多次 `--depth` 递增拉取按 git 语义工作；不支持在已有非浅历史仓库上混用。
- 页面无鉴权，仅面向受信内网/演示；生产需加认证与 CSRF 防护（当前表单无 CSRF token）。故障演示接口 `/faults` 也仅在 `DEMO_FAULTS=1` 时存在。
- **本次环境没有 Docker 守护进程**（无 docker CLI/socket，`unshare` 被拒），因此 `docker compose up --build` 未实跑；Compose 文件用 PyYAML 做了结构断言，容器内同参数 gunicorn 命令已在本地以相同环境变量与数据目录实测。详见 `NOTES.md`。

## 实测记录

见 `NOTES.md`（实现说明、实测输出与核对结论）。
