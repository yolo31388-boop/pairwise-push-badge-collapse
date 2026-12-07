# pairwise-push-badge-collapse

## 领域

应用开发

## 主题

推送角标与通知折叠

## 工单现象与修复纲领

五条故障现象对应六条修复方针，全部落在 `mobile/pushbadge.py` 的 6 个域入口
（与 `tests/test_pushbadge.py` 的 CASES 同序）：

| # | 工单现象 | 修复方针 | 入口 | 核心不变量（canonical 核算） |
|---|---------|---------|------|------------------------------|
| 1 | 收到五条推送，角标显示一，不是五 | 角标按未读汇总 | `pbc_unread_sum` | 5 条未读 -> `badge=5`（旧布尔口径只给 1） |
| 2 | 点开一条通知，角标清零但其余通知还在 | 已读按条目扣减 | `pbc_read_decrease` | 点 `push-3`：5 -> 4，仅该条 `read=True`，其余 4 条保留 |
| 3 | 同一会话十条消息推送了十条，没有折叠 | 折叠按会话聚合 | `pbc_session_group` | 同 `conversation_id` 10 条 -> 1 条通知，`count=10`、`collapsed=True`，通知 id 由会话稳定派生 |
| 4 | 后台收到推送，点开跳到首页而不是会话 | 跳转按载荷路由 | `pbc_payload_route` | 后台载荷 -> `/chat/conv-42/message/msg-9`、`chat://conversation/conv-42/message/msg-9`，绝不落 `/` |
| 5 | 关闭通知权限后应用内仍显示有一未读 | 未读按本地校准 | `pbc_local_calibrate` | 本地库全已读 + 陈旧 `reported_badge=1` -> 校准为 0、`drift=1、corrected=True`；本地真有 1 条未读则保持 1 |
| 6 | 角标需要与系统同步 | 角标按系统同步 | `pbc_permission_state` | 授权 + 5 未读 -> `setAppBadge(5)`；拒绝 -> `system_badge=0` 并 `clearAppBadge` 对账；应用内未读与系统角标分离 |

## 设计要点

- **单一事实源**：角标始终由本地条目 `read` 状态/未读权重汇总；分组只是
  投影，不另存计数，避免多处口径分叉。
- **按条目扣减**：已读操作只翻转命中条目（条目 id 或会话键），扣减量等于
  实际新增已读的条目权重之和；重复点击幂等，未知目标为空操作，永不整体清零。
- **会话聚合**：分组唯一键是 `conversation_id`（兼容 `session_id/chat_id/cid/
  thread_id` 等别名），标题不参与分组；组内完整保留全部消息（不做 last-N
  截断），系统通知 id 用会话 id 做稳定哈希，乱序输入结果一致。
- **载荷路由**：兼容 `route/deeplink/uri/url/path/target` 与嵌套
  `payload/data/notification.payload`，支持模板占位符、从深链字符串兜底
  解析会话/消息 id；后台/冷启动与前台点击走同一解析；无路由信息才安全回退首页。
- **本地校准 + 系统同步分离**：`pbc_local_calibrate` 以本地消息库为准并与
  缓存/服务端上报值对账；`pbc_permission_state` 按权限门控系统角标 API
  （纯模型 + 可注入 sink 便于测试），权限关闭只门控系统角标，不篡改本地未读真相。
- **契约健壮**：15 个公开入口全部 `safe_entry` 兜底，`fn(1)` 返回
  `ok=True` 字典；`None/标量/字符串/object/列表/脏 dict` 均不抛异常，
  输出全部 JSON 可序列化；纯标准库、无网络、确定性（无随机/时钟）。
- **流水线**：`load_pushbadge -> build_pushbadge -> render_pushbadge ->
  validate_pushbadge -> metrics_pushbadge -> audit_pushbadge`，
  另有 `fallback_pushbadge / determinism_pushbadge / replay_pushbadge`；
  `replay` 用 canonical 事件脚本给出每步角标/系统角标轨迹。

## 目录

- `mobile/__init__.py`
- `mobile/pushbadge.py`：完整修复引擎 + 104 项内置场景自检 + CLI
- `tests/test_pushbadge.py`：仓库自带 15 个参数化契约用例
- `tests/test_pushbadge_behavior.py`：六场景行为测试 + 流水线/脏输入/CLI（49 项）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q                      # 64 passed（15 契约 + 49 行为）
python3 mobile/pushbadge.py check        # 104/104 内置场景检查，退出码 0
python3 mobile/pushbadge.py audit        # 审计 JSON（all_fixes_verified=true）
python3 mobile/pushbadge.py replay       # canonical 事件重放轨迹
python3 mobile/pushbadge.py load        # 加载 canonical 世界
```

独立行为自检（仓库外，纯标准库，可隔离运行）：

```bash
python3 /home/zhangfeng/feedback/pushbadge_selfcheck/behavior_check.py
python3 -I /home/zhangfeng/feedback/pushbadge_selfcheck/behavior_check.py
# 98 PASS, 0 FAIL（含子进程 pytest 与 CLI 校验）
```

初始状态：15 个契约用例全部失败（函数均抛 `NotImplementedError`）；
修复后契约、行为测试与内置/独立自检全部通过。
