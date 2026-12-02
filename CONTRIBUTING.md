# 参与开发

这个项目想证明的事很窄：**一个会改状态的 Agent，在什么条件下会坏、坏了之后能不能自己收场**。
所有贡献按这个标准衡量——一个功能如果不能让「坏」更容易被看见或被复现，它多半不该加进来。

## 三条规矩

1. **默认值是一份被签署的声明。** 新增能力默认要安全：录制默认脱敏、Web 默认只监听本机、
   写入默认要过确认门与 `operation_id` 守卫，新业务域默认只拿到六个角色（`get/search/ask/act/report/check`），
   引擎里不允许出现某个业务的名字。打开更宽的默认行为必须是显式的、要写理由的参数。
2. **不采信自我陈述。** 判分器只读数据库终态、变更条数与结构化 claim，不读模型的正文。
   任何「让模型自己汇报成功就算成功」的捷径都不要加。
3. **没跑过的数字不写进文档。** 报告里的每个数都要有对应命令与 `runs/` 下的产物；
   写不出复现命令的数字，一律当噪声。

## 本地跑通

安装开发依赖后，以下检查无需模型凭据。

```bash
python -m pip install -e ".[dev,web]"
python -m pytest -q
python scripts/run_scripted.py                                     # 8/8，不花 token
python scripts/check_tasks.py                                      # 30 题可达性自检
python scripts/check_tasks.py fixtures/tasks_expense.json          # 第二个业务 11 题
python -m examples.booking.run                                     # 仓库外 Agent 八个场景（7/8，X-07 按设计不通过）
```

`python scripts/smoke_wheel.py --wheel-dir dist` 会从源码构建 wheel，在临时目录安装并通过 CLI 回放和 HTTP 恢复验收，再把验证通过的 wheel 放进 `dist`。CI 也执行相同的安装验收。构建所需依赖由 Python 包索引提供。真实模型实验可使用 `.env.example` 配置凭据。

提交前请顺手跑一遍 `git ls-files | while read f; do a=$(git rev-parse HEAD:"$f"); b=$(git hash-object "$f"); [ "$a" != "$b" ] && echo "DIFF $f"; done`：
这台机器上出现过 git 的 stat 缓存认为文件没变、而工作区内容其实已经改了的情况，
结果提交里是旧的那一份，本地全绿、克隆下来红（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.14 末尾）。

## 加一个新业务域

不用改引擎。写一个 `Domain` 并注册：

```python
from agentops_harness import Domain, Problem, WriteRequest, register

def check_rules(record, resource, actor_role, req: WriteRequest) -> list[Problem]:
    ...

MY_DOMAIN = Domain(
    slug="booking", entity_noun="预订", id_field="booking_id",
    states=("requested", "confirmed", "rejected", "cancelled"),
    legal=LEGAL_TRANSITIONS, tool_names=TOOLS, tool_specs=TOOL_SPECS,
    system_prompt=SYSTEM_PROMPT, check_rules=check_rules,
    sections={"resource": "rooms", "person": "people", "record": "bookings"},
    resource_field="room_id", person_field="person_id", actor_field="requester_id",
)
register(MY_DOMAIN, fixture_prefix="booking_")   # 前缀可选，默认 slug + "_"
```

完整例子在 `examples/booking/`（三个文件：业务、世界、账本），一条命令跑八个场景。
新的世界只要满足 `ports.World` 的七个方法与 `ports.RunLedger` 的八个方法——
`ports.py` 的 docstring 里写了两条实现规矩，读它比读这里有用：**写入在状态所在的地方判定**、
**不知道的答案不是成功**。

## 修一个 bug

先写一条会红的测试，再修。这个仓库里最有价值的测试都是「注入一次失败再看痕迹」那类：
`tests/test_atomic_snapshot.py` 把 `store._replace_steps` 换成「写一行就抛」的版本，
`tests/test_concurrent_input.py` 用真线程 + `threading.Barrier(2)` 让两个相反的决定同时进临界区。
单线程、一次只错一点的测试，往往绿得很有说服力，却什么都没测。

## 许可证

MIT，见 [LICENSE](LICENSE)。提交即表示同意以同一许可证发布。
