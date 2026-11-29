# 实现说明与实测记录

## 1. 本次修复概要

问题：限深拉取时若只有一端拉取失败，旧实现已经把另一端的对象写进**唯一的缓存仓库**，但深度不推进。随后的「分析当前状态」会在这份「一端新、一端旧」的缓存上重算，可能把仍停在原深度的浅历史当成新结论（页面显示的深度与分析深度不一致），用户再点拉取则因为深度未推进而被拒或重复失败。另外，若两端都拉完后进程在保存进度前退出，重启后会按已换上的新缓存复查，而不是原深度。

修复分三部分：

| 关注点 | 做法 |
| --- | --- |
| 暂存代际 | 每步把已提交缓存复制到 `caches/<id>.next`（对象用硬链接，不复制对象库），两端都在暂存代际上拉取 |
| 单端失败 | 任一端失败即删除暂存代际；会话深度、已提交缓存、上次分析都不动；记录 `last_step.failed_sides` 与每端错误 |
| 复查 | `analyze` 只读已提交代际；存在失败步时沿用上次已记入进度的分析，只追记一条事件，不重算 |
| 首次即失败 | 没有任何「两端都成功且已记入进度」的历史时，复查不生成结论（不误报全量），提示先重试 |
| 整步提交 | 两端都成功才依次：写缓存代际号 → 换入新代际（旧代际留 `.git.prev`）→ 保存会话记录（深度/两端状态/分析/`committed` 快照/代际号）→ 写进度标记 → 删除 `.git.prev` |
| 崩溃恢复 | 读取会话时比对「缓存内代际号」与「记录代际号 / 进度标记」；缓存更新但未记入进度时恢复 `.git.prev`、按 `committed` 快照回退，复查与重试都用原深度 |
| 重试 | 「重试本步」按创建时记录的 SHA、从会话记录的深度重新拉取（不依赖失败尝试留下的任何状态） |
| 页面 | 顶部与状态表标出失败端；显示「最近一步失败」、原深度、上次可信分析的来源；崩溃恢复后显示「复查与重试只用深度 N 的历史」；提供「重试本步」 |
| 演示 | `DEMO_FAULTS=1` 时页面出现「故障演示」卡片，可运行时设置发布端/候选端故障深度与「保存进度前退出」深度；`DEMO_CRASH_EXIT=1` 时后者真正让 worker 退出 |

关键文件：`app/store.py`（代际/提交/恢复/状态机）、`app/gitops.py`（缓存复制、代际号、换入与回滚）、`app/config.py`（演示故障开关）、`app/__init__.py`（`/analyze`、`/retry`、`/faults` 路由）、`app/templates/session.html`、`app/templates/_status.html`。

## 2. 自动化测试

```bash
python3 -m pyflakes app tests wsgi.py   # 无输出
python3 -m pytest tests -q
```

结果：

```
..........................................                               [100%]
42 passed in 22.71s
```

本次新增 `tests/test_failures.py`（7 项）：

- `test_one_side_failure_flags_side_and_keeps_last_good_history`：深度 2 两端成功 → 候选端在深度 4 失败；失败端、深度、两端记录深度、无暂存残留；复查结果与深度 2 的分析逐字段相同；故障未解除时重试仍失败且深度不变；解除后从 2 重试到 4，最终得到只含 `web` 的清单。
- `test_failure_on_first_step_leaves_nothing_to_review`：第一步发布端就失败时深度 0、分析为空，复查不生成全量结论。
- `test_crash_before_saving_progress_reviews_old_depth_after_restart`：注入「换入缓存后、保存前进度前退出」，新 `Store` 读取时回退到深度 2、恢复上一代缓存（代际号 1）、analysis 不变；复查与重试都用原深度。
- `test_injected_crash_between_promote_and_save`：同一场景走 HTTP；页面出现「复查与重试只用深度 2 的历史」，重试从 2 到 4。
- `test_page_names_failed_side`：页面出现「失败端 / 候选端 / 最近一步失败 / 重试本步」，复查提示「复查沿用深度 2 的历史」。
- `test_demo_fault_toggle_on_page`：只靠页面表单设置并解除故障，完成「失败 → 复查 → 重试成功」。
- `test_git_fetch_by_sha_still_works_after_generation_copy`：硬链接复制的代际加深后 `git fsck` 通过、对象数增加。

原有 35 项全部保留通过（含浅历史可信规则、多基准、无共同祖先、暂停推进、会话隔离、重启持久化）。

## 3. 端到端实测（真实 gunicorn / 真实 git）

环境没有 Docker 守护进程（无 docker CLI/socket，`unshare` 返回 `Operation not permitted`，无法启动 rootless 容器），因此用与 `Dockerfile` 完全相同的命令模拟：

```bash
DATA_DIR=/tmp/bf-e2e2/data SAMPLE_REPO_PATH=/tmp/bf-e2e2/data/sample-repo \
COMMON_PATHS=shared,deploy FETCH_STEP=2 DEFAULT_MAX_DEPTH=20 \
FLASK_SECRET_KEY=local-demo-secret SEED_SAMPLE_REPO=1 \
DEMO_FAULTS=1 DEMO_CRASH_EXIT=1 \
python3 -m gunicorn --bind 127.0.0.1:5081 --workers 1 --threads 8 --timeout 300 wsgi:app
```

HTTP 脚本 `/tmp/e2e_faults.py` 驱动页面等价流程（表单 POST + 跟随重定向 + 读取页面文本）。输出（`OK` 全部命中）：

```
session d2264a84f15641b0a753a80593991734
== step 1: both sides succeed at depth 2 ==        depth: 2 / 8
  OK 尚未找到合并基准        OK 已取得
== step 2: only the candidate side fails at depth 4 ==  depth: 2 / 8
  OK 最近一步拉取失败  OK 失败端  OK 候选端  OK 会话深度仍为 2  OK 最近一步失败
== review after the failure ==                      depth: 2 / 8
  OK 复查沿用深度 2 的历史   OK 限深 2 内尚未找到合并基准
== retry while the fault is still present ==        depth: 2 / 8
  OK 最近一步拉取失败        OK 候选端
== retry after the fault is cleared (from recorded depth 2) ==  depth: 4 / 8
  OK 已按记录的提交从原深度重试本步   OK 深度 4 / 8
== limit reached; conclusion ==                     depth: 8 / 8
  OK 建议全量构建            OK 构建清单           OK shallow-limited
phase1 exit=0
```

```
session 465cb1de56a24769a40c6643dcb8ff9c
== step 1: both sides succeed at depth 2 ==        depth: 2 / 6
  OK 已取得
== crash request ==
  response: -1 connection lost: Remote end closed connection without response
phase2 exit=0
[gunicorn] Worker (pid:58575) exited with code 70
[gunicorn] Booting worker with pid: 59050
== restart recovery ==                             depth: 2 / 6
  OK 复查与重试只用深度 2 的历史      OK 已拉取深度 2
== retry from the original recorded depth ==       depth: 4 / 6
  OK 已按记录的提交从原深度重试本步   OK 深度 4 / 6
phase3 exit=0
```

说明：

- 故障 1 的真实性：代码路径是「候选端 fetch 抛错、发布端已成功」，与真实远端单端不可达导致的失败一致；故障开关只决定在哪一步让哪一端失败，失败后的处理与真实异常同一条路径。
- 故障 2 是**真实进程退出**：worker 在换入缓存后、保存进度前 `os._exit(70)`，连接被断开，gunicorn 重启 worker；新 worker 第一次读会话即触发恢复。

### 3.1 真实远端故障复测（非注入开关）

脚本 `/tmp/bf_real_fault.py` 直接在裸样仓里删掉被记录的候选提交并 `reflog expire` + `gc --prune=now`，让远端真实地拒绝该 SHA，发布端不受影响：

```
pinned {'release': '0a1cc1b9…', 'candidate': '598fa1a1…'}
depth 2 analysis status: pending
pinned candidate object exists after gc: False
fetch failed as expected: 限深 4 拉取失败：候选端 cand(598fa1a1): git fetch … 
depth after failure: 2
failed sides: ['candidate']
release ok: True candidate ok: False
review depth: 2
review analysis unchanged: True
phase: partial
retry depth: 4 ok: True
final phase: ready depth: 6 code: confirmed
images: ['web']
OK: real-remote one-sided outage reproduced, reviewed at old depth, retried
```

从备份镜像恢复对象后，重试按记录 SHA 从深度 2 继续，最终得到唯一基准与仅 `web` 的清单；失败期间复查结果与深度 2 的分析逐字段相同。
- 页面深度（进度条/头部）与复查结论中的深度一致，都是记录的 2。

## 4. 交付前核对

- [x] 单端失败：整步不做数，会话深度不推进。
- [x] 页面标出失败端（顶部「失败端」+ 表格「最近一步失败」）。
- [x] 失败后的复查只用上一次两端都成功且已记入进度的历史（逐字段与上次分析一致）。
- [x] 没有任何可信历史时复查不生成结论，不误报全量。
- [x] 两端都完成、保存进度前退出：重启后复查只用原深度，缓存回滚到上一代。
- [x] 故障解除后按会话记录的提交、从原深度重试。
- [x] 整步成功才一并更新深度、合并基准和构建建议（`commit_progress` 原子写入）。
- [x] Docker Compose 提供可启动配置（`DEMO_FAULTS=1`），会话页含故障演示卡片；Compose 文件做结构断言。
- [x] 自动化测试 42 项通过，pyflakes 无输出；两种故障均以真实 gunicorn + 真实 git 实测。
- [x] 未提交到 git（用户未要求）。

## 5. 待办 / 未实测

1. **真实 Docker 构建未实测**：本环境无 Docker 守护进程（见第 3 节）。请在具备 Docker 的机器上执行 `docker compose up --build`，确认：
   - 首页可选分支、会话页故障卡片出现；
   - 按 README「演示两种故障」走一遍；
   - `docker compose down` 后重启，会话与恢复提示保留（命名卷 `build-filter-data`）。
2. **崩溃窗口的极端情况**：代际比对依赖 `caches/<id>.git` 与 `.git.prev` 在同一文件系统。若数据卷跨文件系统，`os.replace` 会报错并让该步保持旧代际（不会写入错误进度），但需要改为同盘临时目录。
3. **多进程部署**：仍是单 worker 设计（进程内锁 + JSON 写入），多副本需共享存储与跨进程锁。
4. **真实远端禁止按 SHA 拉取**：需要改为拉分支 ref 后本地校验 SHA；本次样仓已开启 `allowAnySHA1InWant`/`allowReachableSHA1InWant`。
5. **无鉴权 / 无 CSRF**：演示定位；`/faults` 仅在 `DEMO_FAULTS=1` 存在，但生产仍需认证、CSRF 与把 `DEMO_*` 关闭。
6. **后台验证进程**：沙箱内 `kill` 对早期启动的 gunicorn 返回 `Permission denied`（进程属主与当前用户不一致），残留进程只监听本机测试端口，不影响交付文件；后续演示请使用新的空闲端口。