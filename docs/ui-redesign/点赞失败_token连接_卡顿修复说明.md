# 点赞失败 / token 连接 / 界面卡顿 修复说明

> 日期：2026-11-27　范围：`ui.py` / `widgets.py` / `engine.py` / `newsapi.py` / `dingtalk.py`
> 技术栈不变（Tkinter + 零第三方依赖），业务语义不变。

---

## 1. 界面卡顿：真正的元凶是日志逐行追加

### 定位（实测，不是估计）

模拟一次运行产生 302 行日志，分别计时：

| 场景 | 优化前 |
|---|---|
| 全量（写两个日志控件 + 更新统计） | **9595 ms** |
| 只写日志（不更新统计） | **8062 ms** |
| 只更新统计（不写日志） | 1634 ms |

瓶颈在 `EventList.append`：每行都要
`state=normal` → 4 次 `insert` → `index` → `state=disabled` → `yview()` → `see("end")`，
单行约 27ms。而 `_drain` 每 80ms 最多搬 300 行，于是主线程被连续占用数秒——这就是"点什么都没反应"。

另外 `_ingest` 对每一行都调用 `_recalc()`，四张统计卡各重画一次 Canvas（每张 20+ 个 item）。

### 修复

- `widgets.py`：新增 `EventList.append_many(lines)`，把 state 切换、行数统计、`see("end")` 各收敛成一次；`append` 改为单行批量的薄包装。
- `ui.py`：`_drain` 先把日志攒成一批再 `append_many`；统计改为脏标记 + **150ms 节流**（`_stats_dirty` / `_last_recalc`），不再每行重画四张卡。
- `_ingest` 只置脏标记，不直接 `_recalc`。

### 效果

| 指标 | 优化前 | 优化后 |
|---|---|---|
| 302 行日志处理 | **9595 ms** | **148–235 ms** |
| 单行成本 | ~27 ms | ~0.5 ms |
| 统计重算频率 | 每行 1 次 | 最多 ~6.7 次/秒 |

回归用例 `tests/test_ui_quality.py` 第 7 节：302 行 < 1000ms、统计卡正确到 300 篇。

---

## 2. 连接不上 token：候选只取一个 + 不校验

### 定位

`dingtalk.token_from_home()` 原来：

```python
found = {}
for pid in home_pids()[:6]:
    _scan_process(pid, found, budget=400)
    if found: break              # 第一个进程有命中就收工
return max(found.items(), key=...)[0]   # 只取“出现次数最多”的一个，且不校验
```

客户端是 CEF 多进程，旧 token 的残留往往出现次数更多；network 进程里的新值反而在后面。
结果就是**永远拿到过期 token**，表现为"连接不上"。

对本机实测（2026-11-27 16:xx）：

```
TBeHome.exe PIDs: 9 个
内存明文候选 token: 1 个（df3165…ab8d）
校验结果: expired
detail -> {"code": -1, "msg": "登录超时，请重新登录"}
addDigg -> {"code": -1, "msg": "登录超时，请重新登录"}
```

即：**客户端当前登录态确实已过期**，不是网络问题，也不是代码把有效 token 判错。

### 修复

- 新增 `tokens_from_home()`：扫描**全部** TBeHome 进程，返回所有候选（按出现次数排序），不再 `break`。
- 新增 `find_valid_token_from_home()`：对候选**并发校验**（6 线程），返回第一个真正 `code=1` 的。
- `watch_token()` 改用上述逻辑；候选全部过期时明确提示
  「token 已过期：请在客户端重新登录后点重试」，不再笼统说"等待新闻资讯加载"。
- `newsapi.scan_token_in_memory()` 同样改为扫全部进程 + 并发校验（原来最多 4 个进程、串行校验）。
- 手动 token 校验从 UI 线程移到后台线程（原来最长阻塞 ~10 秒），并新增「从剪贴板粘贴」。
- 校验失败时明确提示"已过期或无效，请在客户端重新登录后重新复制"，不再只有一句"校验失败"。

> 说明：客户端 Cookies 数据库被 Chromium 以**独占方式**打开（`CreateFile` 返回
> ERROR_SHARING_VIOLATION 32），`sqlite3 immutable=1` 也打不开，所以无法从磁盘解密读取；
> 内存里也没有新的明文值。**唯一的恢复方式是在客户端重新登录，或手动粘贴新的 token。**

---

## 3. 点赞失败：失效篇数没进统计 + 回退逐篇硬跑

### 定位

- `_api_batch_http` 收到 `auth-expired` 后，只累加局部变量 `auth_failed`，**没有写进 `result.stats`**，
  也不打逐条日志。结果界面显示"没有可处理的文章"，用户以为"什么都没发生"或"全部点赞失败"。
- `process_articles_via_api` 返回剩余文章后，`run_section` 会**回退到打开文章的页面模式**逐篇跑。
  token 已失效时这一步必然全失败，还会把界面刷出几百条失败日志、拖慢恢复。
- `add_digg` 只返回 True/False，服务端拒绝时丢掉了 `code/msg`，日志里只有"点赞失败"，无法定位。

### 修复

- `auth-expired` 也写入 `done_ids` 并打标准 `[i/total] 登录失效 …` 日志，最后统一入 `stats`；
  界面新增 `auth` 统计桶，"执行失败"不再混入登录失效，卡片备注显示"登录失效 N 篇"。
- 引擎新增 `_auth_expired` 标记：一旦命中，**终止本板块并跳过后续板块/会话**，不再回退页面模式硬跑。
- 新增 `NewsApi.add_digg_detail()` 返回 `(ok, reason)`；`like-failed` 行带回 `code/msg`，
  日志里打印"失败原因：code=… msg=…"，不再是黑盒。

### 效果（离线 mock 回归 `tests/test_api_pipeline.py`）

| 用例 | 结果 |
|---|---|
| 正常 token，5 篇未赞 | `{'liked': 5}`，无剩余 |
| token 过期，5 篇 | `{'auth-expired': 5}`，`_auth_expired=True` |
| 服务端拒绝，2 篇 | 2 条 `like-failed`，均带 `why` |

---

## 4. 修改文件清单

| 文件 | 改动 |
|---|---|
| `tbeplus/widgets.py` | `EventList.append_many` 批量写入；`append` 委托 |
| `tbeplus/ui.py` | `_drain` 批量 + 统计节流；`_stats_dirty`；`_ingest` 改脏标记；auth 统计桶与卡片文案；手动 token 异步校验 + 剪贴板粘贴；失效提示 |
| `tbeplus/engine.py` | `_auth_expired`；auth-expired 计数与日志；终止后续板块；`add_digg_detail` 原因透传；失败原因日志 |
| `tbeplus/newsapi.py` | 全进程扫描 + 并发校验；`add_digg_detail` |
| `tbeplus/dingtalk.py` | `tokens_from_home` / `find_valid_token_from_home`；`watch_token` 明确失效提示 |
| `tests/diag_token.py` | token 来源/有效性诊断 |
| `tests/test_api_pipeline.py` | 点赞流水线离线回归（成功/失效/拒绝） |
| `tests/test_ui_quality.py` | 新增第 7 节：302 行日志 < 1 秒 |

---

## 5. 复现与验收

```bash
python app.py                      # 启动
python tests/diag_token.py         # 看 token 到底有没有、是否过期
python tests/test_api_pipeline.py  # 点赞流水线（不联网）
python tests/test_ui_quality.py    # UI + 恢复 + 日志洪水
python tests/test_websocket.py     # 协议
```

本机当前结果：

```
[PASS] 接口点赞流水线全部通过
[PASS] UI 质量与恢复性能回归全部通过
[PASS] WebSocket 实现全部通过
tests/diag_token.py -> 客户端里有 token，但全部为「登录超时」
```

## 6. 还需要你做的一步（token）

代码已保证：**只要客户端里存在有效 token，程序会自己找到并使用**。
当前这台机器上客户端本身的登录态已过期，任何程序都拿不到有效 token。请二选一：

1. 在钉钉版 e+ 里退出登录 → 重新登录 → 打开「新闻资讯」→ 回到本程序点「一键准备」；
2. 从浏览器开发者工具/抓包复制新的 `tbea_art_token`（32 位十六进制），
   到「账号与连接 → 手动填写 token」粘贴 → 点「保存并校验」。

校验通过后，卡片会显示"纯 HTTP · 客户端可关闭"，即可直接开始任务。
