# SecondLook

![Codex hands a blueprint to Claude Code for an independent second look](assets/second-look-hero-v3.png)

SecondLook lets Codex ask Claude Code for one independent opinion without giving
the reviewer control of the task.

The first release is deliberately small:

- explicit `$second-look` Skill activation only;
- one fresh Claude Opus review at maximum effort;
- no Claude tools, repository access, edits, or saved session;
- an unchanged reviewer response followed by Codex's own
  `adopt` / `adapt` / `reject` / `defer` decisions.

SecondLook is advice, not an approval gate. A completed review does not make the
work accepted or correct.

SecondLook is an independent project and is not affiliated with or endorsed by
OpenAI or Anthropic. Codex, Claude, and Claude Code are trademarks of their
respective owners.

## How it works

1. Codex gathers a neutral, self-contained packet of exact artifact content.
2. The MCP server starts Claude Code in safe mode inside an empty temporary
   directory and sends the packet over standard input.
3. Codex polls the in-memory job, verifies the returned evidence, and decides
   how to handle each finding.

The server writes none of the prompts, results, jobs, or Claude sessions to
disk. It keeps only the eight most recent terminal jobs in memory, and all jobs
are lost if the MCP server restarts. Material still passes through Claude Code
and its configured model provider; do not submit secrets or data you are not
allowed to share.

## Requirements

- Python 3.11 or newer
- Claude Code with a working login and support for `--effort max`
- Codex Desktop or Codex CLI
- macOS or Linux (Windows is not supported in v0.1)

## Install for development

```bash
git clone https://github.com/zixuangui-rgb/second-look.git
cd second-look
mkdir -p ~/.agents/skills
ln -s "$PWD/skills/second-look" ~/.agents/skills/second-look
codex mcp add second-look --env "PYTHONPATH=$PWD/src" -- python3 -m second_look.server
```

If either destination already exists, inspect it instead of overwriting it.
This is a source-checkout development install: do not move the clone while the
MCP entry points at it. Restart Codex after installing, then invoke the skill
explicitly.

The Skill cannot prevent another authorized client from calling the MCP
directly. Keep approval enabled for the actual data-transfer boundary:

```toml
[mcp_servers.second-look.tools.review_start]
approval_mode = "prompt"
```

That prompt should show before `review_start` sends selected material to Claude.

```text
Use $second-look to review this migration plan for irreversible failure modes.
```

## MCP tools

- `review_start`: validates a structured review packet and starts one job.
- `review_status`: polls the in-memory job, optionally waiting up to 30 seconds.
- `review_cancel`: cancels the job and terminates its Claude process group.

Model, effort, tools, system prompt, and working directory cannot be overridden
by callers. The transport fixes them to the review-only policy.

Operational limits can be changed with:

- `SECOND_LOOK_TIMEOUT_SECONDS` (default `900`)
- `SECOND_LOOK_MAX_INPUT_BYTES` (default `1000000`)
- `SECOND_LOOK_CLAUDE_BIN` (default `claude`)

Oversized packets are rejected, never truncated.

## Test

```bash
python3 -m unittest discover -s tests -v
python3 /path/to/skill-creator/scripts/quick_validate.py skills/second-look
```
