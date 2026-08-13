# SecondLook

[English](README_EN.md)

![Codex 将方案交给 Claude Code 独立审阅](assets/second-look-hero-v3.png)

**Codex 负责执行，Claude Code 提供第二意见。**

遇到复杂实现、重要决策或不确定判断时，Codex 可以请 Claude Code 提供独立意见，再核验证据并自行决定是否采纳。Claude Code 只给建议，不接管任务。

## 它能做什么

- `review`：审阅已有成果。
- `consult`：在决策前比较方案与风险。

审阅风格可选 `balanced`（综合分析）或 `adversarial`（重点寻找漏洞和反例）。

Claude Code 会在项目目录中运行，可读取文件、使用工具并搜索网页；它固定使用 Opus、最高推理强度和 Plan mode。Codex 会核验每条建议并作出判断：

- `adopt`：采纳；
- `adapt`：认同问题，但调整解决方式；
- `reject`：不采纳；
- `defer`：等待更多证据或用户决定。

## 如何使用

安装后，直接在 Codex 中说：

```text
使用 $second-look 审查当前实现，重点检查并发和异常恢复。
```

也可以请求方案咨询：

```text
使用 $second-look 比较方案 A 和方案 B，重点考虑开发成本和长期维护。
```

或者进行更严格的对抗式审阅：

```text
使用 $second-look 进行 adversarial review，寻找最严重的反例和失败场景。
```

对于存在真实不确定性的重要任务，Codex 也可以自动使用 SecondLook；普通编辑、确定性检查和简单问题不会触发它。

## 工作流程

```text
Codex 整理问题
      ↓
Claude Code 独立审阅
      ↓
Codex 核验证据并决定是否采纳
```

任务状态和结果会持久保存。遇到可恢复的失败或无效返回时，SecondLook 会在同一会话中最多续接三次。长结果会分块读取，避免单次响应过长。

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

## 设计原则

- Claude Code 是顾问，不是审批者。
- Codex 保留执行权和最终判断权。
- 相同内容使用同一 `invocation_id` 重试时，会复用原任务。
- MCP 重启不会中断已启动的审阅；重启后仍可查询状态和结果。
- 不要提交密钥、个人信息或无权分享的材料。

Plan mode 只限制 Claude Code 的操作权限，不等同于操作系统级沙箱。

## 开发与测试

```bash
python3 -m unittest discover -s tests -v
python3 /path/to/skill-creator/scripts/quick_validate.py skills/second-look
python3 /path/to/plugin-creator/scripts/validate_plugin.py .
```

SecondLook 是独立项目，与 OpenAI 或 Anthropic 没有隶属或背书关系。Codex、Claude 和 Claude Code 是其各自所有者的商标。
