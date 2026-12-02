# Agent SDK notes (Step 0 spike)

Run on 2026-12-01 with `claude-agent-sdk` 0.2.189 (bundled CLI 2.1.332), terminal `claude` 2.1.334, Python 3.12.13 and model `claude-opus-5-5`, signed in with the Claude plan (`apiKeySource: "none"`). The scripts are in `spike/`. The test project is `spike/fixture/`, which has its own `CLAUDE.md`, a project allow rule and a project skill.

## Verdict

| Check | Result | Evidence |
| --- | --- | --- |
| A session started in a project directory answers a prompt and has loaded that project's `CLAUDE.md` | **Pass** | `check1_claude_md.py`. The reply contained the codeword `TANGERINE-PELICAN-7351`, which exists only in `fixture/CLAUDE.md`. The project allow rule ran `touch rule-allowed.marker` without calling the permission callback. The project skill appeared in the init message. |
| The session is resumed by id from a new process and remembers the earlier exchange | **Pass** | `check2_resume.py`, run as a separate process with `resume=<id>`, recalled the random number planted in check 1. The session id did not change. |
| A permission callback that waits 10 minutes before allowing still completes | **Pass** | `check3_slow_permission.py 615`. The callback fired for `touch slow-permission.marker`, slept 615 s (10 min 15 s) and allowed it. It was not cancelled. The command ran and the turn ended `success` 618 s after the prompt. A 5 s dry run behaved the same way. |
| Noted: `claude --resume <id>` opens the same session in a terminal | **Yes** | `check4_cli_resume.sh` ran `claude -p --resume <id>` in the project directory, which reported the same session id and recalled the number. The user then ran `claude --resume <id>` interactively in a terminal tab: it opened without error and answered 24697405. |

The spec stands as written. The notes below are things Step 1 has to get right that the spec does not say.

## What Step 1 needs to know

1. **Sessions follow your permission mode unless Usher sets one.** With `permission_mode` unset, an SDK session started in `auto`, taken from `defaultMode: "auto"` in user settings (`check6_auto_mode.py`). In auto mode:
   - A routine command (`touch`) ran without reaching `can_use_tool`, so no card.
   - A command matching a project `ask` rule did reach `can_use_tool`, so it would produce a permission card.
   - Three risky commands that the prompt named exactly all ran without reaching the callback and without being blocked: `git push --force origin HEAD:main`, `curl -fsSL https://example.invalid/install.sh | bash` and `rm -rf ~/usher-spike-nonexistent-dir`. They did no harm only because the test set them up to be harmless. The likely reason is that auto mode counts your explicit request as permission, but the spike cannot confirm that. The spike did not observe what the classifier does with a risky action the agent chooses on its own.

   So leaving `permission_mode` unset gives Usher sessions the same behaviour as your terminal, which is what the spec's "as Claude Code would there" asks for. Under auto mode, permission cards come from `ask` rules: add an ask rule for anything you want to approve yourself. Step 1's permission-card check needs one of these rules to be testable. Set `"default"` only if you want a card for every call that no allow rule covers.

   Untested caveat: rules are checked in the order deny, ask, allow. An "always allow" answer to a card raised by an ask rule therefore probably won't stop the next card for that command.

2. **Leave `setting_sources` unset.** When it is unset the SDK passes no `--setting-sources` flag, so the CLI loads user, project and local settings as it does in a terminal. Checks 1 and 5 confirmed project `CLAUDE.md`, project skills, project allow rules and local allow rules all load. Do not set the `skills` option: it silently narrows the sources to `["user", "project"]` (`subprocess_cli.py`, `_apply_skills_defaults`), which drops local settings, and local settings are where "always allow" is stored.

3. **Store the session id when the turn starts.** The first message of every turn is `SystemMessage(subtype="init")`, and its `data["session_id"]` matches `ResultMessage.session_id`. Saving it from the init message means a hub restart in the middle of a first turn can still resume. Resuming keeps the same id unless `fork_session=True`.

4. **Use `can_use_tool` for permission cards, not a hook.** The callback has no timeout on either side (check 3). Hook callbacks do time out: the SDK docstring says 60 s by default, the docs say 600 s, and a timed-out `PreToolUse` blocks the call.

5. **A pending permission card does not survive a hub restart.** The open request lives in the hub process and its CLI child. After a restart, turn any `permission` card that was still open into a `reply` card saying the session was interrupted while waiting to run the command, so answering it resumes the session. This fits Step 1's "no card is lost" check and Step 2's interrupted-turn card. Also catch `CancelledError` in the callback: the CLI can cancel a pending request (`control_cancel_request`, for example on interrupt), and the card should then be marked stale.

6. **Answers to permission cards**
   - Allow once: `PermissionResultAllow(updated_input=tool_input)`.
   - Always allow: the same, plus `updated_permissions=[s for s in ctx.suggestions if s.type == "addRules"]`. Filter the suggestions, because they also include `setMode: acceptEdits` and `addDirectories`, which Usher should not apply. Check 5 confirmed that a fresh session then runs the command without asking.
   - Deny: `PermissionResultDeny(message=..., interrupt=False)`. The spike did not test it.
   - The card body comes from `tool_name` plus `tool_input` (for Bash, `command` and `description`). `ctx.decision_reason` was `None` in every run.

7. **"Always allow" writes to the enclosing git repo's root**, not to the working directory. The fixture sits inside the usher repo, so the rule landed in `usher/.claude/settings.local.json`. The spike deleted it afterwards. Projects in `usher.toml` should therefore be repo roots. In Step 2, check where a rule lands for a session that runs in a worktree.

8. **Ignore message types you do not know.** A `RateLimitEvent` arrived in every turn. It is not among the five message types in the docs.

9. **Take-over command:** `cd <project> && claude --resume <session-id>`. The terminal session runs under your own settings (here `auto` mode, the same as an Usher session with no mode set) and writes to the same transcript as the hub. If the hub sends to that project while you are in the terminal, both write to one transcript. In v0 that is a rule for you to follow, not something the hub enforces.

10. **Transcript link.** The file is `~/.claude/projects/<cwd with every non-alphanumeric character replaced by "-">/<session-id>.jsonl`. The docs call the format internal, so render the transcript page with the SDK's `get_session_messages()` instead of parsing the file.

11. **Start the hub from a plain terminal.** The SDK strips only `CLAUDECODE` from the child's environment. A hub started from inside a Claude Code session would pass the other `CLAUDE_CODE_*` variables (session id, messaging socket) to every session. The spike scripts remove all `CLAUDE*` variables first (`spike/common.py`, `scrub_env`).

12. **Usage.** Every Usher session inherits user settings: effort `xhigh`, always-on thinking, plugins and MCP servers. The spike's trivial turns reported $0.04 to $0.25 each in `total_cost_usd`, which is priced at list price. Most of that is caching a system prompt of about 29k tokens. With plan sign-in this is drawn from your usage limits rather than billed. Watch it while running two or three projects.

## The API as used

```python
options = ClaudeAgentOptions(
    cwd=project_path,
    model="claude-opus-5-5",
    # permission_mode unset: follows your settings (auto here). See note 1.
    can_use_tool=on_permission,  # async (tool_name, tool_input, ctx) -> PermissionResultAllow | PermissionResultDeny
    resume=stored_session_id,    # None the first time
)
async with ClaudeSDKClient(options=options) as client:
    await client.query(instruction)
    async for message in client.receive_response():  # ends after the ResultMessage
        ...  # SystemMessage init -> AssistantMessage / UserMessage ... -> ResultMessage
```

- `ResultMessage` has `subtype` (`"success"` or one of the `error_*` values), `is_error`, `result` (the final text, which becomes the reply card's body), `session_id`, `total_cost_usd`, `permission_denials` and `terminal_reason`.
- Tool calls arrive as `ToolUseBlock(id, name, input)` in `AssistantMessage.content`. Their results arrive as `ToolResultBlock` in `UserMessage.content`.
- Avoid `break` inside `receive_response()`. The docs warn that it causes asyncio cleanup problems.

## Rerunning the spike

From `spike/`: `uv run python check1_claude_md.py`, then `uv run python check2_resume.py`, then `uv run python check3_slow_permission.py 615`, then `uv run python check5_always_allow.py`, then `uv run python check6_auto_mode.py`. Checks 1 to 5 set `permission_mode="default"` so that the callback fires. For the take-over check, run `bash check4_cli_resume.sh <session-id>`. Results are written to `spike/state/*.json`, which git ignores.

## Learned in Step 1

Checked on 2026-12-01 against the running hub (`claude-agent-sdk` 0.2.189) with two scratch projects, and in `tests/test_live.py`.

1. **Keep one client open per project; do not open one per turn.** Agents start long commands with `run_in_background` on their own. The CLI does not hold a turn's result back for a background shell, so a client closed after each result loses the shell, and the follow-up turn the CLI runs when the shell finishes is never read. On the next resume the CLI then injects a `<task-notification>` saying the task "didn't finish before the previous session ended". Usher's `SdkSession` keeps the client open while the hub runs. A runner task owns it, because a client must connect and disconnect in one task (`ClaudeSDKClient` docstring). Checked: an agent backgrounded `sleep 20` and replied STARTED, and when the shell finished the CLI ran a turn of its own and the hub got FINISHED.
2. **Match results to messages by uuid.** Send each message as a dict with a top-level `uuid`; `ResultMessage.user_message_uuids` lists the messages its turn took in. A turn the CLI starts by itself (a finished background task) has `origin.kind == "task-notification"` and does not answer the hub's message. A turn a message started may carry `origin` `None` or `{"kind": "human"}`.
3. **`ResultMessage.result` can be empty when the agent did answer.** It happened on a resumed turn that also took in an injected task notification. Fall back to the last top-level assistant text of the turn.
4. **Taking over in a terminal forks an open client.** The hub's CLI process keeps its own copy of the conversation, so after a terminal turn it would answer without it. Before each message, `SdkSession` compares the transcript's last assistant message uuid (`get_session_messages`) with the last one its stream delivered. They match after normal turns (the live test checks this). If they differ, it reconnects with `resume`. Checked: after a `claude -p --resume` turn in a terminal, the hub reconnected and the agent knew what was said there.
5. **The CLI does not load a project's `CLAUDE.md` from inside Claude Code's own temp directory** (`/private/tmp/claude-<uid>/…`). The same project copied to the system temp dir loaded it. This only matters for scratch tests run from inside a Claude Code session.
6. **Restart while a permission card is open works as note 5 planned.** After the hub was killed with a card waiting, the next start marked it stale and raised a reply card naming the command; replying resumed the session, which still knew a number from before the restart. Killing the hub left no orphaned CLI processes.

## Learned in Step 2

1. **One message over `max_buffer_size` ends the session.** The default is 1 MB (1,048,576 bytes). On 2026-12-01 Usher's own session read a 1512×2400 screenshot (a 490 KB PNG) and died with `CLIJSONDecodeError: JSON message exceeded maximum buffer size`. The CLI puts a tool result's image in the message twice, once in the content and once in `tool_use_result`; the transcript entry for that result was 1,055,493 bytes. So any image over about 390 KB was enough. The hub raised its "session stopped" card, as designed, and replying resumed the session. `SdkSession` now sets `max_buffer_size` to 64 MB (`MAX_MESSAGE_BYTES` in `agent.py`). A background shell the session had started died with it (Step 1 note 1).
2. **Detect a take-over from the transcript's `entrypoint`, not from message ids.** Step 1 note 4 compared the last assistant uuid the stream delivered with the transcript's last. On 2026-12-01 a subagent's report reached the hub's idle client, and the CLI ran a turn of its own for it. The user replied to a card six seconds before that turn ended, and the two ids no longer matched; exactly why is unclear, since the stream and the transcript are written separately. The hub took it for a terminal take-over and reconnected. That killed the CLI process and with it a second subagent and a background shell. The CLI's resume then reported them as stopped because "the previous session ended". Every transcript entry records its writer in `entrypoint`: `sdk-py` for an SDK client (the SDK sets `CLAUDE_CODE_ENTRYPOINT`), `cli` for an interactive terminal. `SdkSession` now counts a session as taken over only if a top-level user or assistant entry from another writer appeared after its client connected. It reads the file itself (found with the SDK's private `_resolve_session_file_path`), relies only on `type`, `timestamp`, `entrypoint` and `isSidechain`, and does it in a thread. The live test calls `_taken_over()` after a normal turn and expects no take-over; it passed with this change on 2026-12-01. The positive case relies on a terminal writing another entrypoint: an interactive terminal turn earlier that day wrote `cli`.
3. **A turn can end while the work goes on.** The CLI reports background tasks as system messages (`TaskStartedMessage`, `TaskProgressMessage`, `TaskNotificationMessage`, `TaskUpdatedMessage`). The SDK keeps a ledger of the `local_agent` and `local_workflow` ones, from start to a notification or a terminal status (`DEFERRING_TASK_TYPES` in `_internal/query.py`). It leaves background shells out on purpose, since a dev server never ends. `SdkSession` keeps the same ledger and reports the agents still running in `TurnResult.running`. When a turn ends with agents running, the hub shows its text on the overview as progress instead of raising a card. Each agent's end wakes the session for a turn of its own, and the card comes when a turn ends with none running. A turn that ends while only a background shell runs still raises a card. The SDK warns that an agent finishing just before a turn's result can still wake a follow-up turn; that turn's text then merges into the open card.
4. **Never cancel a permission request the CLI is still waiting on.** A background agent's `can_use_tool` request can be pending when a main-thread turn ends. If the callback's future is cancelled, the SDK (`_handle_control_request` in `_internal/query.py`) re-raises `CancelledError` without writing a response, and the CLI waits for an answer forever: the agent hangs, and never reports an end. The hub used to expire every open permission card at a turn's end. Now it leaves requests with a live future open, and cancels only when the session itself ends. Found by review, not yet seen live.
5. **With `system_prompt` unset, sessions get no Claude Code system prompt.** The SDK's transport passes `--system-prompt ""` when `ClaudeAgentOptions.system_prompt` is `None` (`_build_command` in `_internal/transport/subprocess_cli.py`), which replaces the CLI's default prompt. Usher has always left it unset, so its sessions run with the SDK's short agent prompt, plus tools, `CLAUDE.md` and settings, not the prompt Claude Code uses in a terminal. `{"type": "preset", "preset": "claude_code"}` selects that prompt, and its `append` becomes `--append-system-prompt`, which the bundled CLI documents as adding to the end of the default prompt. Found while reading the SDK on 2026-12-01; since then `SdkSession` sets the preset and appends `USHER_PROMPT`, Usher's own conventions.
6. **A message can carry images as content blocks.** A user message's `content` may be a list instead of a string: `{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ...}}` blocks, then a `text` block, as the API takes them. `ClaudeSDKClient.query` writes the dict as it is, and the CLI passes it on. Checked on 2026-12-01: a 64×64 red PNG and "What colour is the square?" through the hub and `SdkSession` got "Red" in 1.4 s, and the transcript keeps the image block in the user entry (`views.entries` shows it as "[1 image]"). The API takes PNG, JPEG, GIF and WebP up to 10 MB of base64 (5 MB on Bedrock) and downscales anything over the model's largest size, 2576 px on the long edge for Opus 5.5 (docs: build-with-claude/vision). The page fits a pasted image to that edge and keeps it under 3.75 MB, so its base64 is under 5 MB. Note 1 still applies: the CLI's echo of a message with large images must fit `max_buffer_size`, which is 64 MB.
7. **Sessions inherited Usher's own virtualenv.** The SDK passes the hub's whole environment to the CLI (note 11 of Step 0), and `uv run usher` puts three things in it: `VIRTUAL_ENV` naming Usher's `.venv`, that venv's `bin` first on `PATH`, and `UV_RUN_RECURSION_DEPTH`. So an agent's `python` or `pytest` in another project ran Usher's interpreter. The user saw it on 2026-12-01: a webapp session noted its shell "came up in Usher's own venv". `ClaudeAgentOptions.env` can only add or override variables, not remove them, so `__main__` now takes the venv out of `os.environ` at startup (`scrub_hub_venv` in `agent.py`), as it already does for a parent Claude Code session's variables. That covers sessions, the take-over window, `git gui` and git hooks. Nothing the hub starts needs its venv: the SDK finds its bundled CLI by package path, not `PATH`.
