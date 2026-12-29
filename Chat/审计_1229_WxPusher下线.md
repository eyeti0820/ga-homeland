# 审计 1229: WxPusher 门铃下线

- 背景: 主人已退订 WxPusher, 主动消息手机通知改由 DreamLanding App 承担, 旧门铃链路整案下线。
- 变更: chatapp.py 纯删除 33 行(`_wxpush_doorbell` 函数+常量块+唯一调用点); plist 清 GA_WXPUSH_SPT/URL 两 env(plist 不进 git, 本地 grep+ps eww 已实证零残留)。
- 运行态: chatapp bootout/bootstrap 重启, 新 PID 晚于源码 mtime, 已加载新码; :8789 200; log "proactive on: chars=['shenxinghui']"。
- 审计方: opencode 独立审计(build glm-5.3, 非交互 run), 原始输出 /tmp/oc1.log(尾段双编码乱码已人工还原)。

## 四维检查(全 PASS)

1. **残留引用 PASS**: repo 内无 WxPusher/wxpush/WXPUSH 残留; `.bak` 历史备份与陈旧 `__pycache__` 含旧码但 gitignored 不跟踪(备份命名自明: `bak_1030_wxpush`=加入前快照, `bak_1229_wxpush_off`=删除前快照); 密钥走 env 从不进 git, 无泄漏面。
2. **import 孤儿 PASS**: `threading` 4 处存量(228/242/1254/1857), `json` 34 处(含 proactive loop 自身), `urllib.request` 行级 import 仍被旁路情报 App 行(1309/1418)使用——非孤儿。
3. **proactive 链路 PASS**: `_proactive_loop(1783)→duty→_proactive_once(1802)→agent.put_task(1739)→_insert_msg(1773)→svc.ctx.ingest(1776, fail-open)→return` 全链完整; 删除点位于 `_insert_msg` 与 ingest 之间, try/except 配对原样, 控制流无瑕疵衔接。
4. **行为回归 PASS**: 被删的是 fire-and-forget 守护线程+失败仅记日志, 结构性不可能波及聊天链路; 测试双向对照(HEAD vs 删除后): schedule 26/0=26/0、seamless 15/0=15/0、slice9_be 29/0=29/0、slice8_mode 63/3=63/3; `py_compile` 通过。

## 分级

| 级别 | 发现 |
|------|------|
| **总体** | **PASS**(纯删除、验证齐全、无回归) |
| P1 | 无 |
| P2 | ① slice8_mode 3 个 FAIL 为 T7/T8 旁路情报 App 行断言, **预存**(HEAD 同样 FAIL, 非本案引入, 建议另案跟踪) ② plist 清理只能本地 grep 证实, 不进 git 无法对账, 属固有盲区 ③ `.bak`/pyc 旧码为归档惯例, 如需彻底根除可另行清理, 非必须 |

- 回滚: `chatapp.py.bak_1229_wxpush_off` + `~/Library/LaunchAgents/com.ga.chatapp.plist.bak_1229_wxpush_off`(plist 改动须 bootout/bootstrap 方生效)。
