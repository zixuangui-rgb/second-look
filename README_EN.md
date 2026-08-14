# SecondLook

[简体中文](README.md)

![Codex hands a blueprint to Claude Code for an independent second look](assets/second-look-hero-v3.png)

SecondLook lets Codex ask Claude Code for an independent review or consultation,
then decide what to do with the advice.

Claude runs in the real project directory with its normal tools, Plan mode,
Opus, and maximum effort. It can inspect the workspace and research the web, but
it does not edit the project. Codex remains the executor and adjudicates each
recommendation as `adopt`, `adapt`, `reject`, or `defer`.

SecondLook is advice, not an approval gate. It is an independent project and is
not affiliated with or endorsed by OpenAI or Anthropic. Codex, Claude, and
Claude Code are trademarks of their respective owners.

## What changed in v0.3

- Whole-directory reviews use a frozen manifest instead of a hand-picked file
  list. `include` and `exclude` define the scope; `must_review: true` makes
  complete coverage part of the result contract.
- A sealed answer now reports `review_outcome`. Missing required coverage yields
  `incomplete_review` and `effective_conclusion: cannot_judge`, even though the
  transport receipt itself safely reaches `state: succeeded`.
- Reviewer output follows lossless concision: preserve every distinct relevant
  point, remove repetition, and compress wording. There is no top N, target
  token count, response `maxItems`, response `maxLength`, or public verbosity
  parameter.

v0.3 retains v0.2's durable SQLite receipts, idempotent submissions, detached
worker, chunked reads, and same-session recovery capped at three continuations.
If a sealed answer file is missing or corrupt, `status` remains available and
marks the answer unavailable, while `read` continues to fail strictly.

## Flow

```text
Codex → invoke → durable receipt → detached Claude Code worker
              ↘ status                    ↓
               read ← sealed answer ← same-session recovery (at most 3)
```

The initial turn uses a generated `--session-id`; continuation uses that exact
ID with `--resume`. SecondLook never uses the ambiguous `--continue` flag. A
completed answer is sealed once and can be read again without another model
call. Repeating the same invocation ID and request returns the original receipt.

## Requirements

- Python 3.11 or newer
- Claude Code with a working login
- Codex Desktop or Codex CLI
- macOS or Linux

## Install for development

```bash
git clone https://github.com/zixuangui-rgb/second-look.git
cd second-look
mkdir -p ~/.agents/skills
ln -s "$PWD/skills/second-look" ~/.agents/skills/second-look
codex mcp add second-look --env "PYTHONPATH=$PWD/src" -- python3 -m second_look.server
```

Restart Codex and use a new task after installation. For the bundled plugin,
install this repository from a local marketplace; the manifest packages the
Skill and STDIO MCP together.

Run a zero-cost local diagnostic:

```bash
PYTHONPATH=src python3 -m second_look.doctor
```

## MCP tools

- `invoke`: start or retrieve an idempotent review/consultation receipt.
- `status`: read small durable state and result metadata.
- `read`: retrieve the sealed JSON answer in character-safe chunks.
- `cancel`: request idempotent cancellation.

`invoke` accepts:

- `invocation_id`: a stable key generated once by Codex;
- `mode`: `review` or `consult`;
- `stance`: `balanced` or `adversarial`;
- `objective`, `question`, and optional `constraints`;
- `cwd`: the absolute project directory Claude may inspect;
- `materials`: inline text, individual file paths, or directory scopes.

Text and path materials are hashed and copied into a private receipt snapshot.
For an entire directory, package, or module, use one directory material with
explicit patterns and required coverage:

```json
{
  "kind": "directory",
  "path": "experiments/example",
  "include": ["**/*.py", "**/*.md", "**/*.json"],
  "exclude": ["data/**", "artifacts/**", ".venv/**"],
  "must_review": true
}
```

SecondLook freezes a sorted manifest and every matched file. Partial reviews of
named files continue to use `text` or `path`. `must_review` is available only in
`review` mode. Claude may also inspect relevant files under the supplied project
directory.
The optional directory `label` is a machine coverage identifier and accepts only
letters, digits, dots, underscores, and hyphens. Supply a safe label when the
directory basename does not meet that rule.
Do not submit secrets, personal data, or material you are not allowed to share.

After `read`, inspect the answer's top-level `review_outcome`, not just receipt
`state`. `complete` means a declared required scope was covered;
`incomplete_review` must be treated as `cannot_judge` and every reviewer item
must be deferred; `not_declared` means no complete directory scope was claimed.
An absent outcome identifies a legacy v0.2 answer and must be handled like
`not_declared`. Any coverage value that is not an exact frozen-manifest ID also
makes a required review incomplete.
Complete coverage means Claude's reported coverage matches the frozen manifest;
it does not prove that Claude understood each file. Codex must still verify the
evidence. Snapshotting rejects observed symlinks and checks content before and
after copying, but it is not an OS sandbox against malicious concurrent
filesystem mutation by the same local user.
Lossless concision is an output contract and reviewer instruction, not a formal
guarantee that a model can never omit information.

## Persistence and limits

Receipts live under `~/.local/state/second-look` by default, or
`SECOND_LOOK_DATA_DIR` when set. Directories use mode `0700` and files use
`0600`. Each receipt stores its request, material snapshots, attempt output,
errors, and final answer. Claude Code also persists its session transcript so
the same conversation can resume. Codex, Claude Code, and the configured model
provider may have their own retention policies.

Configuration:

- `SECOND_LOOK_DATA_DIR`
- `SECOND_LOOK_TIMEOUT_SECONDS` (default `1800`)
- `SECOND_LOOK_MAX_INPUT_BYTES` (default `2000000`)
- `SECOND_LOOK_CLAUDE_BIN` (default `claude`)

Plan mode is a Claude Code permission policy, not an operating-system sandbox.
The current implementation intentionally favors a capable reviewer over a
packet-only sandbox.

## Test

```bash
python3 -m unittest discover -s tests -v
python3 /path/to/skill-creator/scripts/quick_validate.py skills/second-look
python3 /path/to/plugin-creator/scripts/validate_plugin.py .
```
