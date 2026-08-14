# SecondLook

[English](README_EN.md)

![Codex 将方案交给 Claude Code 独立审阅](assets/second-look-hero-v3.png)

**让 Codex 在关键节点停下来，听取 Claude Code 的第二意见。**

SecondLook 是一个面向 Codex 的通用第二意见工具。它把 Claude Code 接入 Codex 的任务，但不会把任务的控制权交给 Claude Code。

当 Codex 正在处理代码、方案、文档、研究分析或其他复杂任务时，可以把当前目标、必要材料和一个明确问题交给 Claude Code。Claude Code 从另一个角度检查问题并返回意见；Codex 再核验其中的证据，决定哪些建议应该采纳，然后继续完成原任务。

它不是让两个模型反复争论，也不是用 Claude Code 替代 Codex。它只做一件事：**在一次重要判断可能出错时，引入一条相对独立的思路。**

## 为什么需要第二意见

复杂任务很容易受到最初思路的影响。一个执行者即使能力很强，也可能：

- 忽略边界条件或隐藏的失败场景；
- 沿用尚未验证的假设；
- 只看到当前方案的优点，没有认真比较其他选择；
- 完成工作后，仍沿着原来的思路进行自我审查。

SecondLook 在这些时刻增加一次有边界的复核。不同模型的意见不一定正确，但这个额外视角仍可能发现原思路遗漏的问题。

因此，SecondLook 的目标不是通过“模型投票”得到答案，而是让关键判断拥有更多证据和视角。Claude Code 的回答始终只是建议，不是正确性证明，也不是审批结果。

## 它由什么组成

SecondLook 同时包含一个 Skill 和一个 MCP 服务：

- **Skill** 告诉 Codex 什么时候值得询问第二意见、应该提交哪些材料，以及收到意见后如何判断。
- **MCP 服务** 负责真正启动 Claude Code，并可靠地保存任务状态、恢复中断和读取长结果。

两部分配合后，用户只需要用自然语言提出要求，不需要手动调用 MCP。

## v0.3：完整范围与无损精炼

v0.3 解决两个会影响真实使用的问题。

第一，要求审阅“整个目录”时，Codex 不再手工挑选几个文件。它会提交
`directory` 材料，并用 `include`、`exclude` 和 `must_review: true` 明确范围。
SecondLook 随后冻结目录中的文件清单、内容和哈希。若必审文件没有全部覆盖，
结果会标记为 `incomplete_review`，总判断为 `cannot_judge`，而不会把局部审阅
包装成完整成功。`must_review` 只用于 `review`；只审查指定文件时，仍使用原有
的 `text` 或 `path` 材料。目录的可选 `label` 是 coverage 使用的机器标识，只
接受字母、数字、点、下划线和连字符；目录名不符合时需显式提供安全标签。

第二，Claude Code 的回答采用“无损精炼”：所有不同且相关的发现、选项、
限定条件和依据都必须保留，只删除重复表达并压缩措辞，重要内容优先呈现。
SecondLook 不为审阅输出设置 top N、目标 token 数、`maxItems`、`maxLength`，也不
增加公开的详细度参数。完整性始终优先于简短。

## Codex 和 Claude Code 如何分工

| 角色 | 职责 |
| --- | --- |
| **Codex** | 执行用户任务，整理审阅问题和材料，核验 Claude Code 提出的证据，并决定如何处理每条建议。 |
| **Claude Code** | 作为独立顾问检查项目、寻找问题、比较方案或提出反例，但不接管任务，也不作最终决定。 |
| **SecondLook** | 在两者之间传递任务和结果，并处理持久化、重复调用、中断恢复和长输出。 |

Claude Code 在真实项目目录中以 Plan mode 运行。当前版本固定使用 Opus 和最高推理强度，并保留 Claude Code 的默认工具。在本机工具、账号和网络环境允许时，它可以读取项目文件、执行只读检查，并在条件允许时进行网页检索。

Claude Code 返回意见后，Codex 会逐条作出判断：

- `adopt`：问题和建议都成立，直接采纳；
- `adapt`：问题成立，但采用不同的解决方式；
- `reject`：证据不足，或与已经核实的事实冲突；
- `defer`：暂时无法判断，需要更多证据或用户决定。

## 什么时候使用

SecondLook 适合用于存在真实不确定性，而且第二意见可能实质改变结果的任务，例如：

- 审查重要实现、测试方案或架构设计；
- 检查技术文档、研究分析或决策依据；
- 比较多个可行方案的成本、风险和适用条件；
- 在发布或交付前寻找遗漏的问题；
- 主动寻找当前方案的最强反例和失败条件。

它通常不用于：

- 简单改字、格式整理等日常编辑；
- 可以直接通过测试或确定性工具验证的问题；
- 普通事实查询和已经解决的事项；
- 只是为了让另一个模型给既定结论“背书”；
- 包含密钥、个人信息或无权分享材料的任务。

用户可以随时明确调用 `$second-look`。自动调用会更加克制：只有任务并不简单、仍有真实分歧或风险、第二意见可能改变结果，并且能够整理出聚焦且不敏感的材料时，Codex 才会使用它。

## 两类任务，两种审阅方式

`mode` 决定 Claude Code 要解决什么问题：

| 模式 | 适用场景 |
| --- | --- |
| `review` | 已经有代码、方案、文档或分析，需要检查哪里有错、遗漏了什么，或者哪些结论证据不足。 |
| `consult` | 重要选择尚未确定，需要比较方案、暴露假设，并给出下一步建议。 |

`stance` 决定它用什么方式思考：

| 立场 | 适用场景 |
| --- | --- |
| `balanced` | 默认方式。综合考虑主要优缺点、风险和现实约束。 |
| `adversarial` | 主动构造可信的反方观点，重点寻找漏洞、反例和失败条件。 |

这两个参数彼此独立。例如，`adversarial review` 适合在发布前寻找严重缺陷，`balanced consult` 适合在多个方案之间正常权衡。`adversarial` 并不代表结果一定更准确，只代表它会更主动地挑战当前方案。

## 如何使用

安装后，可以直接在 Codex 中说：

```text
使用 $second-look 审查当前实现，重点检查并发和异常恢复。
```

在作决定之前咨询：

```text
使用 $second-look 比较方案 A 和方案 B，重点考虑开发成本和长期维护。
```

要求主动寻找反例：

```text
使用 $second-look 进行 adversarial review，寻找最严重的失败场景。
```

Codex 会根据任务选择 `review` 或 `consult`，整理目标、问题、约束和材料，并在收到结果后完成证据核验和意见裁决。

## 一次 SecondLook 如何进行

```text
Codex 整理中立的审阅材料并声明范围
          ↓
SecondLook 冻结材料；完整目录同时冻结文件清单
          ↓
Claude Code 独立检查并返回意见
          ↓
SecondLook 判断必审范围是否完整
          ↓
Codex 核验证据，逐条决定是否采纳或暂缓
          ↓
Codex 继续执行原任务
```

为了让 Claude Code 尽量形成自己的判断，Codex 提交的材料只包含任务目标、一个明确问题、必要约束、原始证据和已知的不确定性，不会预先告诉它 Codex 偏好的答案。

## 如何保证调用稳定

SecondLook 针对实际使用中常见的中断、重复调用和长输出问题做了专门处理：

- 每次调用都会创建持久化收据，状态和结果保存在本地，而不是只存在于 MCP 内存中；
- 相同的 `invocation_id` 和请求会返回原收据，避免重试时再次调用 Claude Code；
- Claude Code 在独立后台进程中工作，MCP 前端单独重启后仍可继续查询任务；
- 如果一次返回发生可恢复的错误或格式无效，SecondLook 会在同一个 Claude 会话中最多续接三次；
- 显式提交的材料会经过校验，并复制为私有快照，减少审阅过程中材料变化造成的不一致；
- 完整目录审阅会冻结确定性的文件清单；必审范围没有覆盖完整时，结果会明确标记为不完整；
- 最终结果会先完整封存，再按字符安全地分块读取，降低长输出被单次工具响应截断的风险；
- 答案文件缺失或损坏时，`status` 仍可返回收据状态并标记答案不可用；`read` 仍会严格拒绝不完整或哈希不符的答案；
- 调用可以取消，取消状态同样会被持久保存。

这些机制提高了调用的可恢复性，但不代表任何故障下都不会丢失结果。系统进程被强制终止、存储被删除或 Claude Code 会话失效时，任务仍可能失败。SecondLook 会明确报告失败，不会伪造或静默替换 Claude Code 的意见。

每次 Claude Code 调用默认最多运行 1800 秒（30 分钟）。如需调整，可以设置环境变量 `SECOND_LOOK_TIMEOUT_SECONDS`。

## 能力边界

- SecondLook 提供的是另一个模型的视角，不是形式化验证、安全认证或正确性证明。
- 收据的 `state: succeeded` 只表示答案已成功封存。Codex 还会检查 `review_outcome`；只有 `complete` 才代表声明的必审范围已经完整覆盖。
- `incomplete_review` 的有效结论只能是 `cannot_judge`，相关意见只能 `defer`，不能直接据此修改项目。
- coverage 中只接受冻结清单里的精确 ID；出现缩写、注释或清单外路径时，也会按不完整处理。
- 旧 v0.2 收据没有 `review_outcome`；它仍可读取，但不能据此声称完成了整包审阅。
- “完整覆盖”表示 Claude Code 报告的 coverage 与冻结清单一致，不证明它已经正确理解每个文件；Codex 仍须核验证据。
- “无损精炼”是输出契约和提示原则，不是模型绝不会遗漏信息的形式化保证。
- 目录冻结会拒绝观测到的符号链接并检查前后哈希，但它不是针对同一台机器上恶意并发改写文件系统的安全沙箱。
- “没有发现重要问题”只表示在给定材料和审阅范围内没有发现，不代表成果一定正确。
- Plan mode 是 Claude Code 的权限策略，不是操作系统级沙箱。
- Claude Code 可以检查所提供的项目目录；联网检索取决于本机工具、账号和网络配置。
- SecondLook 会在本地保存请求、材料快照和结果，Claude Code 也可能保存会话记录，因此不要提交敏感或无权分享的数据。

## 安装

要求：Python 3.11+、已登录的 Claude Code，以及 Codex Desktop 或 Codex CLI。支持 macOS 和 Linux。

```bash
git clone https://github.com/zixuangui-rgb/second-look.git
cd second-look
mkdir -p ~/.agents/skills
ln -s "$PWD/skills/second-look" ~/.agents/skills/second-look
codex mcp add second-look --env "PYTHONPATH=$PWD/src" -- python3 -m second_look.server
```

安装后重启 Codex，并新建一个任务。

检查安装状态：

```bash
PYTHONPATH=src python3 -m second_look.doctor
```

## 开发与测试

```bash
python3 -m unittest discover -s tests -v
python3 /path/to/skill-creator/scripts/quick_validate.py skills/second-look
python3 /path/to/plugin-creator/scripts/validate_plugin.py .
```

SecondLook 是独立项目，与 OpenAI 或 Anthropic 没有隶属或背书关系。Codex、Claude 和 Claude Code 是其各自所有者的商标。
