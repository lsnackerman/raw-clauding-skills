#!/usr/bin/env python3
"""
Extract verbatim conversation from Claude Code or Cursor session files.

This file is kept in step with the copy in the full system it comes from,
https://github.com/lsnackerman/raw-clauding (Core/skills/sync/), where its tests
live. CHANGING IT? Run that repo's `Core/skills/sync/test-extract-session.py`
with this file's path as its argument, before and after. A one-line fix here once
caused two worse bugs. It differs from that copy in four small places, all because
this skill has no fixed folder in your project: three lines that named the script's
own path, and `relative_to_root`, which measures from where you run the script.

Usage:
    python extract-session.py                       # Auto-detect → stdout
    python extract-session.py SESSION_ID           # Specific session → stdout
    python extract-session.py /path/to/file.jsonl  # Specific .jsonl → stdout
    python extract-session.py output.md            # Auto-session, idempotent write to output.md
    python extract-session.py SESSION_ID output.md # Specific session → idempotent write to output.md

Idempotent output mode (when writing to a .md file):
    - File doesn't exist: creates it (and its folder) with YAML recording the
      session_id, then a '## LOG' section with the extract.
    - File exists with a '## LOG' header: replaces everything AFTER it with
      a fresh extract from the current JSONL. Run any time to refresh — perfect
      for sessions that continue past /wrap. The JSONL is append-only and
      survives everything; the LOG section is just a snapshot of it. The header
      is the first line that is exactly '## LOG' outside a code block.
    - File exists without one: adds a '## LOG' section at the end.

Which session, in order: an ID you pass explicitly · the `session_id` in the
output file's YAML · $CLAUDE_CODE_SESSION_ID (the session you're in) · the most
recently active session (a guess, announced as one). Whatever it picks gets
written into the file's YAML if it had none, so later refreshes stay pinned.
This matters when sessions run in parallel: a guess can silently grab the wrong
one, and a refresh would then replace your LOG with another conversation.
(Learned 2026-04-18 — refresh silently wiped our session's LOG by picking a
newer parallel session; recovered with explicit session ID, then added YAML parse.)

Forked transcripts: when the desktop app forks a conversation it starts a NEW transcript
(new session id) seeded with copies of the old one's rows, same row `uuid`s. One app window
then spans two or more transcripts. This script follows that chain from the newest one: it
finds the older transcript that holds the newest one's last copied row, adds the old rows
the new one lacks (before the copy, and the old transcript's own ending after it), drops
duplicates by uuid, and marks the seam. The parent is the youngest older transcript holding
that row, provided it had ended when the new one began (a still-live branch is not followed,
and it says so). The file's YAML records the chain (`continues: [oldest, ..., nearest]`,
with `session_id` the newest). Design and the cases behind it: the full system's
Core/skills/sync/edge-cases.md § Forked transcripts (the repo linked above).

    python extract-session.py --ancestors ID_OR_JSONL   # older transcripts, nearest first
    python extract-session.py --forks                   # every fork in this project, and its parent
    python extract-session.py --stub OLD.md --into NEW.md  # make OLD.md a pointer to NEW.md
    ... --allow-shorter-chain   # replace a LOG even though a recorded ancestor can't be found now

Prefer the positional .md arg. The output is the WHOLE session every time, so
never append it (`>>`) to a file that already has a LOG; that duplicates the
conversation. DO NOT pipe through
anything that can close early (`| head`, `| tee`, `| less` with 'q'). SIGPIPE
will kill this script mid-write and silently truncate your LOG — the file
looks populated but cuts off mid-message.
(Learned 2026-04-18 — `| head -10` filter truncated a 1014-line session capture.
Same session birthed the idempotent .md output pattern to make this cheap.)

Supports two JSONL formats:
    - Claude Code: ~/.claude/projects/{project-path-with-dashes}/{session-id}.jsonl
      Uses 'type' field for role, has tool_use content blocks
    - Cursor: ~/.cursor/projects/.../agent-transcripts/{id}/{id}.jsonl
      Uses 'role' field for role, all content preserved as-is (no thinking/speaking split)

Printed output (stdout) is content only, with no ## LOG header; the .md mode adds one.

Format:
    > user message

    assistant response

    ### ⌁ Agent report: what the agent was launched to do
    (then the report, as it arrived, in a fenced block)

Sub-agents' reports: a report is thinking done on your behalf and nothing else keeps it, so
it goes in as delivered, under `### ⌁ Agent report: {what it was launched to do}`, in a
fenced block with every line indented, so its own headings and tags stay text and none of its
lines sits at column zero. A count of reports written goes to stderr. Messages from OTHER
sessions are still left out.
"""

import json
import mmap
import os
import re
import sys
from pathlib import Path
from datetime import datetime

def find_project_sessions_dir():
    """Find the sessions directory for the current project.

    Strategy: match cwd (or any parent) against existing project slugs
    in ~/.claude/projects/. Prefers the longest match (most specific
    project root). Case-insensitive for macOS compatibility.
    """
    import re
    claude_dir = Path.home() / '.claude' / 'projects'
    if not claude_dir.exists():
        return None

    # Build lookup of existing project slugs (lowercase for matching)
    project_dirs = {}
    for p in claude_dir.iterdir():
        if p.is_dir() and not p.name.startswith('.'):
            project_dirs[p.name.lower()] = p

    # Walk up from cwd, collecting all matching project dirs
    matches = []
    current = Path.cwd()
    while current != current.parent:
        # EVERY non-alphanumeric character becomes "-", not just "/". Converting only
        # "/" is wrong for any folder with a space, underscore, dot, or plus — and it
        # fails silently, because the computed slug just doesn't exist.
        # No added leading "-": "/Users/x" already becomes "-Users-x", and a Windows
        # path "C:\Users\x" must become "C--Users-x", the folder name Claude Code uses.
        slug = re.sub(r'[^a-zA-Z0-9]', '-', str(current))
        if slug.lower() in project_dirs:
            matches.append(project_dirs[slug.lower()])
        current = current.parent

    if matches:
        # Prefer the match that has session files (most recent JSONL)
        for m in matches:
            if list(m.glob('*.jsonl')):
                return m
        # No match has sessions — return the deepest (first found)
        return matches[0]

    # Nothing matched — show available projects
    print(f"Could not find sessions directory for: {Path.cwd()}")
    print(f"\nAvailable projects:")
    for name in sorted(project_dirs.keys()):
        print(f"  {project_dirs[name].name}")
    return None


def find_latest_session(sessions_dir):
    """Find the most recently modified session file."""
    session_files = list(sessions_dir.glob('*.jsonl'))
    if not session_files:
        return None

    # Sort by modification time, newest first
    session_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return session_files[0].stem  # Return session ID without .jsonl


def relative_to_root(path):
    """A tool's file path, relative to the folder you ran the script from (your project
    folder) when it's inside it. This skill has no fixed place in a project, so the
    root can't be worked out from where the script sits.

    On Windows the transcript's paths and the folder's own path use
    backslashes (or forward slashes, `C:/...`) and the drive letter's case
    varies, so compare in one form there; elsewhere a plain prefix match.
    """
    root = str(Path.cwd())
    if os.name == 'nt':
        p, r = path.replace('\\', '/'), root.replace('\\', '/').rstrip('/') + '/'
        return p[len(r):] if p.lower().startswith(r.lower()) else path
    return path.replace(root + '/', '')


def format_tool_annotation(tool_name, tool_input):
    """Format a tool call with its most useful parameter for LOG context.

    Turns [tools: Read] into [tools: Read Projects/some-project/README.md]
    so the LOG shows the exploration path without needing full conversation.
    """
    # File-oriented tools: show the path
    # Claude Code uses file_path; Cursor uses path
    if tool_name in ('Read', 'Write', 'Edit', 'NotebookEdit'):
        path = tool_input.get('file_path', '') or tool_input.get('path', '')
        if path:
            return f"{tool_name} {relative_to_root(path)}"

    # StrReplace (Cursor): show path + sizes
    if tool_name == 'StrReplace':
        path = tool_input.get('path', '')
        if path:
            return f"{tool_name} {relative_to_root(path)}"

    # Search tools: show what was searched for
    # Claude Code uses pattern; Cursor uses glob_pattern/pattern
    if tool_name == 'Glob':
        pattern = tool_input.get('pattern', '') or tool_input.get('glob_pattern', '')
        if pattern:
            return f"{tool_name} {pattern}"

    if tool_name == 'Grep':
        pattern = tool_input.get('pattern', '')
        if pattern:
            return f"{tool_name} '{pattern}'"

    # Shell/Bash: show the command (truncated if long)
    if tool_name in ('Bash', 'Shell'):
        cmd = tool_input.get('command', '')
        if cmd:
            if len(cmd) > 80:
                cmd = cmd[:77] + '...'
            return f"{tool_name} `{cmd}`"

    # Web tools: show URL
    if tool_name == 'WebFetch':
        url = tool_input.get('url', '')
        if url:
            return f"{tool_name} {url}"

    if tool_name == 'WebSearch':
        query = tool_input.get('query', '')
        if query:
            return f"{tool_name} '{query}'"

    # Task/Skill: show what was invoked
    if tool_name == 'Skill':
        skill = tool_input.get('skill', '')
        if skill:
            return f"{tool_name} /{skill}"

    if tool_name == 'Task':
        desc = tool_input.get('description', '')
        if desc:
            return f"{tool_name} ({desc})"

    return tool_name


def detect_format(data):
    """Detect whether a JSONL line is Claude Code or Cursor format."""
    if 'type' in data:
        return 'claude-code'
    if 'role' in data:
        return 'cursor'
    return 'unknown'


def strip_system_tags(text):
    """Strip system wrapper tags from user messages, preserving the actual content.

    Order matters: strip injected system blocks first (skills, file lists, etc.)
    BEFORE extracting <user_query>, because skill docs can contain literal
    '<user_query>' text that confuses the regex.
    """
    import re
    # Strip system tags first — these can contain literal XML tag references
    # that would confuse the user_query extraction
    system_tags = [
        'manually_attached_skills', 'agent_skills', 'available_skills',
        'agent_requestable_workspace_rules', 'always_applied_workspace_rules',
        'rules', 'system_reminder', 'open_and_recently_viewed_files',
        'user_info', 'agent_transcripts', 'image_files',
    ]
    for tag in system_tags:
        text = re.sub(rf'<{tag}[\s>].*?</{tag}>', '', text, flags=re.DOTALL)
    # Now extract content from <user_query> tags (safe — no skill docs to confuse it)
    match = re.search(r'<user_query>\s*(.*?)\s*</user_query>', text, re.DOTALL)
    if match:
        text = match.group(1)
    return text.strip()


def read_rows(session_file):
    """Every parseable JSON object in a transcript, in file order."""
    rows = []
    # Explicit UTF-8 everywhere: Windows Python's default is cp1252, which fails on the
    # first em dash or emoji in a transcript.
    with open(session_file, 'r', encoding='utf-8') as f:
        for line in f:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                rows.append(data)
    return rows


def extract_messages(rows):
    """Extract user and assistant messages from transcript rows.

    Handles both Claude Code and Cursor JSONL formats.
    """
    messages = []
    detected_format = None
    SEEN_REPORTS.clear()   # per extraction
    REPORTS['written'] = 0
    REPORTS['launched'].clear()

    for data in rows:
        # Detect format from first parseable line
        if detected_format is None:
            detected_format = detect_format(data)
            if detected_format == 'unknown':
                continue

        if detected_format == 'claude-code':
            _extract_claude_code(data, messages)
        elif detected_format == 'cursor':
            _extract_cursor(data, messages)

    if detected_format:
        print(f"Detected format: {detected_format}", file=sys.stderr)

    return messages


# Your messages, counted two ways: `sent` by the app's own marker (origin.kind
# 'human'), `kept` by what actually reached the LOG. The marker is read apart from
# the text filter, so a filter that drops your words shows as a mismatch instead of
# a clean "Refreshed LOG".
HUMAN = {'sent': 0, 'kept': 0}


def _is_human(origin):
    return isinstance(origin, dict) and origin.get('kind') == 'human'


def _own_words(text):
    """What is left of an entry once everything the app writes around a typed command is
    taken out: its notes, the command and local-command tag blocks, an image marker. A real
    command row leaves nothing. A message that quotes those tags leaves the person's words."""
    for tag in ('system-reminder', 'side-sessions-event', 'ci-monitor-event'):
        text = re.sub(rf'<{tag}>.*?</{tag}>', '', text, flags=re.DOTALL)
    text = re.sub(r'<((?:local-)?command-[a-z-]+)>.*?</\1>', '', text, flags=re.DOTALL)
    return text.replace('[image]', '').strip()


# Sub-agents. Since app version 2.1.272 (September 2026, CLI and desktop app alike) a report an
# agent hands back arrives with origin.kind 'peer' and origin.handback, on one of two rows: a
# `user` row marked isMeta, or a `queued_command` attachment. Which row is not foreground vs
# background: background reports ride the queue too. The isMeta filter drops the first and the
# human-origin filter the second, so without the code below no report reaches the LOG. They
# are thinking done on your behalf and nothing else keeps them, so they go in, in a labelled
# block.
# The row had three shapes between September and November 2026 (text in `body` only, then
# `handbackReportText` too, then `handbackToolUseId`), so main() prints how many were written:
# the next change should show as a count that doesn't add up, not as silence.
AGENT_CALLS = {}    # tool_use id -> what the agent was launched to do
AGENT_NAMES = {}    # agent id -> that description, once the launch result names the id
SEEN_REPORTS = set()
REPORTS = {'written': 0, 'launched': set()}


def _agent_report(origin):
    """(agent id, agent type, report text, hand-back key) when this origin is a sub-agent
    handing its report back."""
    if not (isinstance(origin, dict) and origin.get('handback')):
        return None
    text = origin.get('handbackReportText')
    if not isinstance(text, str) or not text.strip():
        # Older shape: the report sits in `body`, after a fixed preamble, indented two spaces.
        # split('\n'), not splitlines(): the app indented by "\n", so only "\n" undoes it.
        text = (origin.get('body') or '').split('The report follows:', 1)[-1]
        text = '\n'.join(ln[2:] if ln.startswith('  ') else ln for ln in text.split('\n'))
    if not text.strip():
        return None
    # str(): these are names from the app's own row, and a shape nobody has seen yet should
    # print oddly, not stop the sync.
    agent_id = str(origin.get('from') or origin.get('senderTaskId') or '')
    agent_type = ' '.join(str(origin.get('name') or 'agent').split())
    # One hand-back is one tool call inside the agent. Its id tells one report that arrived on
    # two rows (write once) from an agent that sent the same words twice (write both).
    return (agent_id, agent_type, text.strip('\n'), str(origin.get('handbackToolUseId') or text))


def _add_report(messages, report):
    agent_id, agent_type, text, key = report
    if (agent_id, key) in SEEN_REPORTS:   # the same hand-back on two rows
        return
    SEEN_REPORTS.add((agent_id, key))
    REPORTS['written'] += 1
    # The label is settled here, while the launch is known, so formatting needs no module state.
    label = ' '.join((AGENT_NAMES.get(agent_id) or agent_type).split())
    messages.append(('agent_report', (agent_id, agent_type, text, label)))


def _report_block(body):
    """A report's text as a fenced block with every line indented four spaces.
    The fence makes it render as code in any Markdown viewer. The indent means no line of a
    report can sit at column zero, so nothing that reads a LOG by line (a grep for '^> ' or
    '^## ', a search for a 'session_id:' line) can take a report's line for the LOG's own. The
    app's own wrapper indents every report line for the same reason."""
    fence = '`' * max(4, max((len(m) for m in re.findall(r'`+', body)), default=0) + 1)
    inner = '\n'.join(('    ' + ln) if ln.strip() else '' for ln in body.split('\n'))
    return f"{fence}text\n{inner}\n{fence}"


def _extract_claude_code(data, messages):
    """Extract from Claude Code JSONL format (uses 'type' field)."""
    # Remember what each agent was launched to do, so its report can be labelled when it comes back.
    # Any tool call with a description is kept, whatever the tool is called (it has been `Task`
    # and `Agent`): a call counts as a launch only when its result names an agent id, below.
    if data.get('type') == 'assistant':
        for item in (data.get('message', {}).get('content') or []):
            if isinstance(item, dict) and item.get('type') == 'tool_use':
                tool_input, tool_id = item.get('input'), item.get('id')
                described = tool_input.get('description') if isinstance(tool_input, dict) else None
                if isinstance(described, str) and described and isinstance(tool_id, str):
                    AGENT_CALLS[tool_id] = described
    launched = data.get('toolUseResult')
    agent_id = launched.get('agentId') if isinstance(launched, dict) else None
    if data.get('type') == 'user' and isinstance(agent_id, str) and agent_id:
        content = data.get('message', {}).get('content')
        for item in (content if isinstance(content, list) else []):
            tool_id = item.get('tool_use_id') if isinstance(item, dict) else None
            if isinstance(tool_id, str) and tool_id in AGENT_CALLS:
                AGENT_NAMES[agent_id] = AGENT_CALLS[tool_id]
                REPORTS['launched'].add(agent_id)
    # Not a transcript row: the seam merge_rows() leaves where one transcript hands over to the next.
    if data.get('type') == '_fork':
        messages.append(('fork', (data.get('parent'), data.get('child'))))
        return
    # The app writes a context summary at each compaction (`isCompactSummary`, no origin).
    # It arrives as a user row but nobody said it, so it gets its own role and a label in
    # format_as_log. It returns before the tag-stripping below, which would mangle a
    # summary that quotes a <system-reminder> or a slash command.
    if data.get('type') == 'user' and data.get('isCompactSummary'):
        content = data.get('message', {}).get('content', '')
        if isinstance(content, list):
            content = ' '.join(c.get('text', '') for c in content if isinstance(c, dict))
        if isinstance(content, str) and content.strip():
            messages.append(('compaction', content.strip()))
        return
    # A reply the app's safety classifier stopped leaves a note (isMeta, plus
    # `refusedMessageId`). The isMeta filter below would drop it, and it is the one record
    # of why a conversation changed direction, so keep it, labeled. Other isMeta rows
    # stay dropped.
    if data.get('type') == 'user' and data.get('isMeta') and data.get('refusedMessageId'):
        content = data.get('message', {}).get('content', '')
        if isinstance(content, str) and content.strip():
            messages.append(('note', content.strip()))
        return
    # A sub-agent's report on a `user` row. It is told by its origin, not by isMeta: without
    # that flag the app's wrapper text would print as the person's turn and the report would
    # be lost.
    if data.get('type') == 'user':
        report = _agent_report(data.get('origin'))
        if report:
            _add_report(messages, report)
            return
    # User messages
    if data.get('type') == 'user' and not data.get('isMeta'):
        content = data.get('message', {}).get('content', '')

        if isinstance(content, list):
            text_parts = []
            for c in content:
                if isinstance(c, dict):
                    text_parts.append('[image]' if c.get('type') == 'image' else c.get('text', ''))
                else:
                    text_parts.append(str(c))
            text_content = ' '.join(text_parts)
        else:
            text_content = content

        # A slash command the person typed (/pickup, /wrap ...) is their turn: keep it as
        # "/name args". The skill's own instructions arrive as a separate isMeta entry,
        # skipped above.
        command = re.search(r'<command-name>\s*(.*?)\s*</command-name>', text_content, re.DOTALL)
        # An entry is a command only when it is nothing but the app's tags. A message that
        # quotes those tags among its own words is an ordinary message, and it is kept whole.
        # A command name inside a command's local output is part of that output, not a command.
        own_words = _own_words(text_content)
        outside_output = re.sub(r'<(local-command-[a-z-]+)>.*?</\1>', '', text_content, flags=re.DOTALL)
        if command and (own_words or '<command-name>' not in outside_output):
            command = None
        if command:
            args = re.search(r'<command-args>\s*(.*?)\s*</command-args>', text_content, re.DOTALL)
            typed = command.group(1) + (' ' + args.group(1) if args and args.group(1) else '')
            messages.append(('user', typed.strip()))
            if _is_human(data.get('origin')):
                HUMAN['sent'] += 1
                HUMAN['kept'] += 1
            return

        # Local-command output and its caveat: harness chatter, skip the whole entry.
        if '<local-command' in text_content:
            if not own_words:   # ...unless someone's own words sit beside the tags
                return
        human = _is_human(data.get('origin'))
        if human:
            HUMAN['sent'] += 1
        # Harness notes: strip them and keep whatever the person wrote beside them.
        # The app can prepend a <system-reminder> block to a person's turn, so skipping
        # any entry that CONTAINS one dropped their words too.
        # Same for the app's own event messages.
        # (Not <task-notification>: that's an agent's notice. Keep it. Older versions of the
        # app put the agent's result in it; newer ones make it a one-line pointer and hand
        # the report back on its own row, read above and below.)
        for tag in ('system-reminder', 'side-sessions-event', 'ci-monitor-event'):
            text_content = re.sub(rf'<{tag}>.*?</{tag}>', '', text_content, flags=re.DOTALL)
            if f'<{tag}>' in text_content:  # unclosed: nothing after it is theirs
                text_content = text_content.split(f'<{tag}>', 1)[0]

        if text_content.strip():
            messages.append(('user', text_content.strip()))
            if human:
                HUMAN['kept'] += 1

    # Messages sent while Claude is mid-turn. They aren't user entries: the app stores
    # them as a `queued_command` attachment where they arrived. Only origin 'human' is
    # the person; agent completions and other sessions' messages ride the same queue.
    elif data.get('type') == 'attachment':
        att = data.get('attachment') or {}
        # A sub-agent's report, whatever attachment type carries it (today: `queued_command`).
        report = _agent_report(att.get('origin'))
        if report:
            _add_report(messages, report)
            return
        if att.get('type') != 'queued_command' or not _is_human(att.get('origin')):
            return
        HUMAN['sent'] += 1
        prompt = att.get('prompt', '')
        if isinstance(prompt, list):
            prompt = ' '.join('[image]' if b.get('type') == 'image' else b.get('text', '')
                              for b in prompt if isinstance(b, dict))
        if isinstance(prompt, str) and prompt.strip():
            messages.append(('user', '*(sent mid-turn)* ' + prompt.strip()))
            HUMAN['kept'] += 1

    # Assistant messages
    elif data.get('type') == 'assistant':
        content = data.get('message', {}).get('content', [])
        if isinstance(content, list):
            # Interleave text and tools in the order they appear — preserves
            # both the thinking (text) and the doing (tools) as full texture
            parts = []
            for item in content:
                if isinstance(item, dict):
                    if item.get('type') == 'text':
                        text = item.get('text', '')
                        if text.strip() and text.strip() != '(no content)':
                            parts.append(text.strip())
                    elif item.get('type') == 'tool_use':
                        tool_name = item.get('name', 'unknown')
                        tool_input = item.get('input', {})
                        annotation = format_tool_annotation(tool_name, tool_input)
                        parts.append(f"[tools: {annotation}]")

            if parts:
                messages.append(('assistant', '\n\n'.join(parts)))


def _extract_cursor(data, messages):
    """Extract from Cursor JSONL format (uses 'role' field).

    Cursor flattens thinking and speaking into a single text block — interleaved,
    not sequential. Speaking and thinking paragraphs alternate within each block
    with no structural markers to distinguish them. Rather than heuristic splitting
    (fragile, prescriptive), we preserve everything as-is with tool annotations
    inline. The reader distinguishes. When Cursor adds structural thinking markers,
    we'll use them.
    """
    role = data.get('role')
    content = data.get('message', {}).get('content', [])

    if not isinstance(content, list):
        return

    if role == 'user':
        text_parts = []
        for item in content:
            if isinstance(item, dict) and item.get('type') == 'text':
                text = item.get('text', '')
                if text.strip():
                    text_parts.append(text)
        if text_parts:
            cleaned = strip_system_tags('\n'.join(text_parts).strip())
            if cleaned:
                messages.append(('user', cleaned))

    elif role == 'assistant':
        parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get('type') == 'text':
                    text = item.get('text', '')
                    if text.strip():
                        parts.append(text.strip())
                elif item.get('type') == 'tool_use':
                    tool_name = item.get('name', 'unknown')
                    tool_input = item.get('input', {})
                    annotation = format_tool_annotation(tool_name, tool_input)
                    parts.append(f"[tools: {annotation}]")
        if parts:
            messages.append(('assistant', '\n\n'.join(parts)))




def format_as_log(messages, session_id=None):
    """Format messages as session file LOG section."""
    output = []

    # No ## LOG header — session shell provides structure, script provides content
    # Leading blank line so the content sits cleanly under its ## LOG header
    output.append("")
    total_summaries = sum(1 for role, _ in messages if role == 'compaction')
    summary_n = 0
    for role, text in messages:
        if role == 'agent_report':
            # A heading, so the report can be found in the outline; a block, so its own headings,
            # tags and code stay text and it reads as neither of your voices.
            agent_id, agent_type, body, label = text
            who = f"{agent_type}, `{agent_id[:8]}`" if agent_id else agent_type
            output.append(f"### ⌁ Agent report: {label}")
            output.append("")
            if body.lstrip().startswith('<persisted-output>'):
                # Above roughly 50 KB the app delivers a short preview and a path, not the report.
                output.append(f"*A sub-agent ({who}) sent back a report too large for the app to deliver whole. "
                              f"What arrived is the preview below; the path in it held the full text. Neither of us said it.*")
            else:
                output.append(f"*What a sub-agent ({who}) sent back, as it arrived. Neither of us said it.*")
            output.append("")
            # A 1-tuple, not a string: the block is kept out of the blank-line collapse below.
            output.append((_report_block(body),))
        elif role == 'user':
            lines = text.split('\n')
            quoted = '\n> '.join(lines)
            output.append(f"> {quoted}")
        elif role == 'compaction':
            # A heading, so a reader scanning the file (or Obsidian's outline) can see
            # where the context was reset; quoted, so it reads as someone else's words.
            summary_n += 1
            quoted = '\n> '.join(text.split('\n'))
            output.append(f"### ⟲ Context compacted here: summary {summary_n} of {total_summaries}")
            output.append("")
            output.append("*The quoted text below is the summary the app wrote, not something either of us said.*")
            output.append("")
            output.append(f"> {quoted}")
        elif role == 'fork':
            old, new = text
            output.append(f"### ⑂ Transcript forked here: `{old}` continues as `{new}`")
            output.append("")
            output.append("*The app started a new transcript at this point and copied the earlier turns into it, "
                          "so they appear once, above. Anything just above this heading, after the last copied turn, "
                          "is the old transcript's own ending.*")
        elif role == 'note':
            output.append(f"*(app note)* {text}")
        else:
            output.append(text)
        output.append("")

    # Collapse runs of 3+ blank lines to 2 (one blank line between messages), everywhere but
    # inside a report block, which is someone's text. So `output` is cut at each block: the
    # stretches of text between blocks are joined and collapsed one by one, and the blocks go
    # back between them untouched. The result is '\n'.join(output) with only the text collapsed.
    import re
    runs, blocks = [[]], []
    for item in output:
        if isinstance(item, tuple):
            blocks.append(item[0])
            runs.append([])
        else:
            runs[-1].append(item)
    last = len(runs) - 1
    pieces = []
    for k, run in enumerate(runs):
        # The empty strings stand for the line breaks that join a stretch to the blocks beside it.
        text = '\n'.join(([''] if k else []) + run + ([''] if k < last else []))
        pieces.append(re.sub(r'\n{3,}', '\n\n', text))
        if k < last:
            pieces.append(blocks[k])
    return ''.join(pieces)


def find_log_header(text):
    """Return the position just past the real '## LOG' header line, or None.

    The real header is the FIRST line that is exactly '## LOG' and not inside a
    fenced code block. So a '## LOG' quoted in a RECAP's code block is skipped,
    and any '## LOG' inside the conversation itself comes after the real header
    and never matters. (The old check matched the first '\\n## LOG\\n' anywhere,
    which a quoted template in the conversation or the RECAP could hijack.)
    """
    in_fence = False
    pos = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith('```') or stripped.startswith('~~~'):
            in_fence = not in_fence
        elif not in_fence and line.rstrip('\r\n') == '## LOG':
            return pos + len(line)
        pos += len(line)
    return None


def yaml_session_id(text):
    """The session_id from a file's YAML frontmatter, or None."""
    yaml_match = re.match(r'^---\s*\n(.*?)\n---\s*\n', text, re.DOTALL)
    if not yaml_match:
        return None
    id_match = re.search(r'^session_id:\s*(.+?)\s*$', yaml_match.group(1), re.MULTILINE)
    if not id_match:
        return None
    return id_match.group(1).strip().strip('"\'') or None


def with_session_id(text, session_id):
    """Record session_id in the file's YAML (adding YAML if there is none)."""
    if re.match(r'^---\s*\n(.*?)\n---\s*\n', text, re.DOTALL):
        first_newline = text.index('\n') + 1
        return text[:first_newline] + f"session_id: {session_id}\n" + text[first_newline:]
    return f"---\nsession_id: {session_id}\n---\n\n" + text


def yaml_value(text, key):
    """A single-line YAML value from the frontmatter, or None."""
    m = re.match(r'^---\s*\n(.*?)\n---\s*\n', text, re.DOTALL)
    if not m:
        return None
    k = re.search(rf'^{re.escape(key)}:[ \t]*(.*?)[ \t]*$', m.group(1), re.MULTILINE)
    return k.group(1) if k else None


def yaml_list(text, key):
    """An inline list value ([a, b]) as a Python list."""
    raw = yaml_value(text, key) or ''
    return [x.strip().strip('"\'') for x in raw.strip().strip('[]').split(',') if x.strip().strip('"\'')]


def set_yaml_line(text, key, value):
    """Set `key: value` in the frontmatter (replace the line, else add it under session_id)."""
    m = re.match(r'^(---\s*\n)(.*?)(\n---\s*\n)', text, re.DOTALL)
    if not m:
        return f"---\n{key}: {value}\n---\n\n" + text
    head, body, tail = m.groups()
    line = f"{key}: {value}"
    pat = re.compile(rf'^{re.escape(key)}:.*$', re.MULTILINE)
    if pat.search(body):
        body = pat.sub(lambda _m: line, body, count=1)
    else:
        sm = re.search(r'^session_id:.*$', body, re.MULTILINE)
        body = body[:sm.end()] + '\n' + line + body[sm.end():] if sm else line + '\n' + body
    return head + body + tail + text[m.end():]


def drop_yaml_line(text, key):
    m = re.match(r'^(---\s*\n)(.*?)(\n---\s*\n)', text, re.DOTALL)
    if not m:
        return text
    head, body, tail = m.groups()
    body = re.sub(rf'^{re.escape(key)}:.*\n?', '', body, flags=re.MULTILINE).rstrip('\n')
    return head + body + tail + text[m.end():]


# ---- Forked transcripts -------------------------------------------------------------------
# The app forks a conversation by writing a new transcript seeded with copies of the old one's
# rows (same `uuid`, `sessionId` rewritten). Older versions of the app name the parent nowhere
# (newer ones add a `derived-from` header row, which this does not read), so the link is found
# by content. Three signals carry it, none of them a guess:
#   1. a forked transcript's first row with a uuid is OLDER than the transcript itself (a copy).
#      Not "opens with header rows": most ordinary transcripts open with one too (`mode`...);
#   2. older transcripts in the same folder hold that row and the child's LAST copied row;
#   3. the parent is the youngest of them, and it had ENDED (its last timestamp) before the child
#      began. One still being written to is a live branch; we follow none rather than stitch its
#      ongoing life in front of the child.
# "Older" is the age of each file's first timestamped row (its own birth), which is what keeps a
# root from ever following its own child. A run of rewinds to one fork point (the app's retries
# after a refused reply) is a chain, each attempt the parent of the next.

def row_uuids(rows):
    return {r['uuid'] for r in rows if r.get('uuid')}


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        return None


def birth_of(rows):
    """When the transcript itself began: its first timestamped row (a copied row's timestamp is
    the original's, but a fork's first timestamped row is its own first queue-operation)."""
    for r in rows:
        t = parse_ts(r.get('timestamp'))
        if t:
            return t
    return None


def looks_seeded(rows):
    """Cheap gate, so ordinary sessions never pay for the scan: does this transcript open on
    rows that existed before it did?"""
    first = next((r for r in rows if r.get('uuid')), None)
    if first is None:
        return False
    born, copied = birth_of(rows), parse_ts(first.get('timestamp'))
    return bool(born and copied and (born - copied).total_seconds() > 2)


def _file_has(path, needle):
    try:
        with open(path, 'rb') as f:
            if os.fstat(f.fileno()).st_size == 0:
                return False
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                return mm.find(needle) >= 0
    except (OSError, ValueError):
        return False


def find_parent(path, rows):
    """-> ((parent_path, parent_rows), last_copied_uuid, note). Parent is None when the
    transcript isn't a fork, or when which transcript it forked from isn't knowable (the note
    then says why, for stderr)."""
    if not looks_seeded(rows):
        return None, None, None
    key = next(r['uuid'] for r in rows if r.get('uuid'))
    needle = key.encode()
    mine, born = Path(path).resolve(), birth_of(rows)
    found = []   # every other transcript, any age, that holds the row
    for other in sorted(Path(path).parent.glob('*.jsonl')):
        if other.resolve() == mine or not _file_has(other, needle):
            continue
        orows = read_rows(other)
        uu = row_uuids(orows)
        if key in uu:
            found.append((other, orows, uu, birth_of(orows)))
    cands = [f for f in found if f[3] and born and f[3] < born]
    if not cands:
        return None, None, ("This transcript opens on rows copied from an older one, but no older transcript "
                            "holding them is in the folder (cleaned up?). Extracting it alone.")
    held = set().union(*[c[2] for c in cands])
    last = [r['uuid'] for r in rows if r.get('uuid') in held][-1]
    # The parent is the YOUNGEST older transcript holding the last copied row. When the app rewinds
    # the same fork point again and again (each retry after a refused reply), every attempt holds
    # the same copied rows, and the app's own record chains them one after another, each child's
    # parent the previous attempt, not the root. Youngest-older reproduced every edge in the
    # desktop app's own record of ten real forks. (The extractor does not read that record:
    # it is desktop-only and undocumented.)
    holders = [c for c in cands if last in c[2]]
    parent = max(holders, key=lambda c: c[3])
    # ...but only if it had ended when this one began. A parent still being written to is a live
    # branch, and stitching its ongoing life in front of the child would invent an order.
    stamps = [r['timestamp'] for r in parent[1] if isinstance(r.get('timestamp'), str)]
    ended = parse_ts(max(stamps)) if stamps else None
    if ended is None or born is None or ended >= born:
        return None, None, (f"Concurrent fork: {parent[0].stem[:8]} was still active when this transcript began, "
                            f"so it is a live branch rather than a hand-over. Following none; extracting it alone.")
    return (parent[0], parent[1]), last, None


def merge_rows(parent_rows, rows, parent_id, child_id, last):
    """The child's rows with the parent's missing history added, in the order it was lived:
    parent rows before the copy, the copy (in the child's order, which the app re-links around a
    compaction), the parent's own ending, a seam marker, then the child's own rows."""
    mine = row_uuids(rows)
    shared = [i for i, r in enumerate(parent_rows) if r.get('uuid') in mine]
    first_s, last_s = shared[0], shared[-1]
    after, anchor = {}, None
    for r in parent_rows[first_s:last_s + 1]:
        u = r.get('uuid')
        if u in mine:
            anchor = u
        elif u or r.get('type') == '_fork':
            after.setdefault(anchor, []).append(r)   # parent-only row inside the copied stretch
    out = list(parent_rows[:first_s])
    for r in rows:
        out.append(r)
        u = r.get('uuid')
        if u in after:
            out.extend(after[u])
        if u == last:
            out.extend(parent_rows[last_s + 1:])
            out.append({'type': '_fork', 'parent': parent_id, 'child': child_id})
    return out


def load_chain(path, rows=None, seen=frozenset(), depth=0):
    """-> (rows, ancestor_ids oldest first, notes). Follows the chain up as far as it is
    unambiguous."""
    rows = rows if rows is not None else read_rows(path)
    parent, last, note = find_parent(path, rows)
    notes = [note] if note else []
    if parent is None:
        return rows, [], notes
    ppath, prows = parent
    if str(ppath.resolve()) in seen or depth > 12:
        return rows, [], notes + ["Fork chain loops or runs too deep; extracting without it."]
    prows, anc, pnotes = load_chain(ppath, prows, seen | {str(Path(path).resolve())}, depth + 1)
    merged = merge_rows(prows, rows, ppath.stem, Path(path).stem, last)
    return merged, anc + [ppath.stem], pnotes + notes


def make_stub(old_md, new_md, force=False):
    """Turn an ancestor's session file into a pointer at the file that now holds the whole LOG."""
    old, new = Path(old_md), Path(new_md)
    otext, ntext = old.read_text(encoding='utf-8'), new.read_text(encoding='utf-8')
    oid, nid = yaml_session_id(otext), yaml_session_id(ntext)
    if not oid or not nid or oid not in yaml_list(ntext, 'continues'):
        print(f"Not stubbing {old_md}: its session_id ({oid}) isn't in {new_md}'s `continues` "
              f"({yaml_list(ntext, 'continues')}). Sync the newer file first.")
        sys.exit(1)
    idx = find_log_header(otext)
    # The old LOG is about to be replaced, so check the new file holds it: every line of the old
    # LOG must be in the new one. (Compaction headings renumber across a chain, so they're exempt.)
    # A mismatch is how an LOG from an older extractor version, or a hand edit, would be lost.
    # Two checks, because they catch different losses: the old FILE's LOG (hand-written lines, or
    # an older extractor's output) and the old TRANSCRIPT (a parent resumed after the new file
    # was synced has rows no file holds yet; the old LOG predates them so it can't see them).
    have = set(ntext.splitlines())
    # Exempt too: the one-line marker an earlier version of this script wrote at a compaction.
    skip = lambda ln: (not ln.strip() or ln in have or ln.startswith('### ⟲ Context compacted here')
                       or ln.strip() == '*(context compacted here)*')
    gone = {}
    if idx is not None:
        gone[f"{old_md}'s LOG"] = [ln for ln in otext[idx:].splitlines() if not skip(ln)]
    sdir = find_project_sessions_dir()
    tj = sdir / f"{oid}.jsonl" if sdir else None
    if tj and tj.exists():
        trows, _, _ = load_chain(tj)
        gone[f"its transcript ({oid[:8]})"] = [ln for ln in format_as_log(extract_messages(trows)).splitlines()
                                                if not skip(ln)]
    for what, lines in gone.items():
        if lines and not force:
            print(f"Not stubbing {old_md}: {len(lines)} line(s) of {what} are not in {new_md}, e.g.:")
            for ln in lines[:3]:
                print(f"    {ln[:120]}")
            print("Stubbing would lose them. Re-sync the newer file (if the transcript was resumed, its new rows "
                  "are in no session file yet), or pass --force to stub anyway.")
            sys.exit(1)
    head = otext[:idx] if idx is not None else otext.rstrip('\n') + '\n\n## LOG\n'
    head = set_yaml_line(head, 'continued_in', nid)
    link = os.path.relpath(new, old.parent).replace(os.sep, '/')   # a markdown link needs forward slashes
    old.write_text(head + (f"\n*The app forked this session into a new transcript, and the whole conversation now "
                           f"lives in one LOG: [{new.name}]({link}). This file keeps what was written before the "
                           f"fork (the YAML and RECAP above). /sync leaves it alone.*\n"), encoding='utf-8')
    print(f"Stubbed {old_md} -> {new_md}")


def ancestor_files_with_log(out_path, ancestors):
    """Session files in the output's folder that belong to an ancestor and still carry a LOG."""
    if not ancestors:   # an ordinary session: nothing beside it can be an ancestor's file
        return []
    found = []
    for f in sorted(Path(out_path).parent.glob('*.md')):
        if f.resolve() == Path(out_path).resolve():
            continue
        try:
            t = f.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):   # a stray file in another encoding isn't ours to judge
            continue
        if yaml_session_id(t) in ancestors and not yaml_value(t, 'continued_in') and find_log_header(t) is not None:
            found.append(f)
    return found


def main():
    # A Windows console defaults to cp1252, and printing the LOG (or a ⚠️ warning)
    # would raise UnicodeEncodeError. Write UTF-8 regardless of the console.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')

    argv = [a for a in sys.argv[1:] if a not in ('--allow-shorter-chain', '--force')]
    allow_shorter = '--allow-shorter-chain' in sys.argv[1:]
    force = '--force' in sys.argv[1:]

    if argv[:1] == ['--stub']:
        if len(argv) != 4 or argv[2] != '--into':
            print("Usage: extract-session.py --stub OLD_SESSION.md --into NEW_SESSION.md [--force]")
            sys.exit(1)
        make_stub(argv[1], argv[3], force)
        return
    if argv[:1] == ['--forks']:
        # The census: which transcripts in this project are forks, and what each resolves to.
        # Rerun after an app update; the list should be the forks you expect.
        sdir = find_project_sessions_dir()
        if not sdir:
            sys.exit(1)
        total = forks = 0
        for f in sorted(sdir.glob('*.jsonl')):
            total += 1
            rows = read_rows(f)
            if not looks_seeded(rows):
                continue
            forks += 1
            parent, _, note = find_parent(f, rows)
            print(f"{f.stem}  <-  {parent[0].stem if parent else '(not followed)'}" + (f"\n    {note}" if note else ""))
        print(f"{total} transcripts examined, {forks} look like forks")
        return
    if argv[:1] == ['--ancestors']:
        if len(argv) != 2:
            print("Usage: extract-session.py --ancestors SESSION_ID_OR_JSONL")
            sys.exit(1)
        if argv[1].endswith('.jsonl') and ('/' in argv[1] or os.path.sep in argv[1]):
            target = Path(argv[1])
        else:
            sdir = find_project_sessions_dir()
            target = sdir / f"{argv[1]}.jsonl" if sdir else None
        if not target or not target.exists():
            print(f"Session file not found: {target}", file=sys.stderr)
            sys.exit(1)
        _, anc, notes = load_chain(target)
        for n in notes:
            print(n, file=sys.stderr)
        print('\n'.join(reversed(anc)))
        return

    # Parse arguments
    session_id = None
    output_file = None
    session_file = None

    if len(argv) > 0:
        arg = argv[0]
        # Direct path to a .jsonl file (for context-limit continuations)
        # Either separator: on Windows, Git Bash hands over C:/... with forward slashes.
        if arg.endswith('.jsonl') and ('/' in arg or os.path.sep in arg):
            session_file = Path(arg)
            if not session_file.exists():
                print(f"Session file not found: {session_file}")
                sys.exit(1)
            print(f"Using specified file: {session_file}", file=sys.stderr)
        # Single .md arg: treat as output file, auto-detect session
        elif arg.endswith('.md'):
            output_file = arg
        else:
            session_id = arg
    if len(argv) > 1:
        output_file = argv[1]

    output_path = Path(output_file) if output_file else None
    existing = output_path.read_text(encoding='utf-8') if output_path and output_path.exists() else None
    recorded_id = yaml_session_id(existing) if existing is not None else None

    # A file the app's fork left behind as a pointer is not a LOG to refresh. Exit nonzero: the
    # one normal way to land here is a stubbed parent that was RESUMED, and its new rows then
    # exist in no session file, so a quiet success would hide exactly that.
    if existing is not None and yaml_value(existing, 'continued_in'):
        print(f"{output_file} is a pointer: this session continues in {yaml_value(existing, 'continued_in')}. "
              f"Sync that file instead. Nothing written. (If you were syncing the earlier transcript itself, it "
              f"may have been resumed since the stub was made: its newer rows are in no session file.)",
              file=sys.stderr)
        sys.exit(1)

    # Which session. The file's own record beats any guess: "most recently
    # active" picks a DIFFERENT session whenever another one is newer, and a
    # refresh then silently replaces this file's LOG with the wrong conversation.
    from_yaml = False
    preloaded = None
    if session_file:
        session_id = session_file.stem
    elif not session_id and recorded_id:
        session_id = recorded_id
        from_yaml = True
        print(f"Using session_id from output file YAML: {session_id}", file=sys.stderr)

    # If no direct path, find via project sessions directory
    if not session_file:
        sessions_dir = find_project_sessions_dir()
        if not sessions_dir:
            sys.exit(1)

        # The YAML id beats the running session (above), so a file pinned to an earlier transcript
        # of a window the app has since forked would keep re-extracting the old one. If the session
        # we're running in continues the pinned one, move forward to it.
        if from_yaml:
            current = os.environ.get('CLAUDE_CODE_SESSION_ID', '').strip()
            if current and current != session_id and (sessions_dir / f"{current}.jsonl").exists():
                cur_chain = load_chain(sessions_dir / f"{current}.jsonl")
                if session_id in cur_chain[1]:
                    session_id, preloaded = current, cur_chain

        if not session_id:
            current = os.environ.get('CLAUDE_CODE_SESSION_ID', '').strip()
            if current and (sessions_dir / f"{current}.jsonl").exists():
                session_id = current
                print(f"Using the current session: {session_id}", file=sys.stderr)
            else:
                session_id = find_latest_session(sessions_dir)
                if not session_id:
                    print("No session files found")
                    sys.exit(1)
                print(f"Using the most recently active session: {session_id} "
                      f"(a guess; if you have more than one session open, pass the "
                      f"session ID explicitly)", file=sys.stderr)

        session_file = sessions_dir / f"{session_id}.jsonl"
        if not session_file.exists():
            print(f"Session file not found: {session_file}")
            sys.exit(1)

    # Extract and format. The chain is followed from the newest transcript, so one window's
    # LOG starts at its real beginning even when the app forked it.
    rows, ancestors, notes = preloaded or load_chain(session_file)
    for n in notes:
        print(f"Note: {n}", file=sys.stderr)
    if ancestors:
        print(f"Followed the fork chain: {' -> '.join(a[:8] for a in ancestors)} -> {session_id[:8]}",
              file=sys.stderr)
    advance = bool(recorded_id and session_id != recorded_id and recorded_id in ancestors)
    if session_id and recorded_id and session_id != recorded_id and not advance:
        print(f"Note: the file's YAML says session {recorded_id}, but you passed "
              f"{session_id}. Using the one you passed.", file=sys.stderr)
    # A file pinned to some OTHER session than the one we were told to extract keeps its YAML
    # (the old explicit-id behavior); the chain only moves YAML that belongs to this window.
    foreign = bool(recorded_id and session_id != recorded_id and not advance)
    if existing is not None and not allow_shorter:
        recorded_chain = yaml_list(existing, 'continues')
        lost = [a for a in recorded_chain if a not in ancestors]
        if foreign and recorded_chain:
            print(f"Not refreshing {output_file}: it records a merged window ({recorded_id}, continues: "
                  f"{', '.join(recorded_chain)}), and {session_id} is a different transcript than the one it "
                  f"follows, so this run would replace the merged LOG with that transcript alone. Pass "
                  f"--allow-shorter-chain to do it anyway.")
            sys.exit(1)
        if lost and not foreign:
            print(f"Not refreshing {output_file}: its YAML records an earlier transcript ({', '.join(lost)}) that this "
                  f"run did not reach (the transcript is gone, or it no longer reads as this one's parent: see the "
                  f"Note above), so it would replace a merged LOG with a partial one. Restore the transcript, or "
                  f"pass --allow-shorter-chain to accept the shorter LOG.")
            sys.exit(1)

    messages = extract_messages(rows)
    print(f"Extracted {len(messages)} messages", file=sys.stderr)

    formatted = format_as_log(messages, session_id)
    chain_line = f"[{', '.join(ancestors)}]"

    # Output
    if output_path:
        if existing is not None:
            if recorded_id is None:
                # Pin the file to this session so every later refresh targets it
                existing = with_session_id(existing, session_id)
                print(f"Recorded session_id {session_id} in the file's YAML", file=sys.stderr)
            elif advance:
                existing = set_yaml_line(existing, 'session_id', session_id)
                print(f"The app forked {recorded_id[:8]} into {session_id[:8]}; the file's session_id now "
                      f"follows the newest transcript", file=sys.stderr)
            replaced = bool(allow_shorter and yaml_list(existing, 'continues') and
                            (foreign or set(yaml_list(existing, 'continues')) - set(ancestors)))
            if foreign and not replaced:
                pass
            elif ancestors and not foreign:
                existing = set_yaml_line(existing, 'continues', chain_line)
            elif yaml_value(existing, 'continues') is not None:
                existing = drop_yaml_line(existing, 'continues')
            if replaced:
                # The override replaces a merged LOG. The early history may exist ONLY here (the
                # app's default keeps transcripts 30 days), so keep what is being replaced.
                kept = Path(str(output_file) + '.replaced')
                kept.write_text(output_path.read_text(encoding='utf-8'), encoding='utf-8')
                print(f"Kept the LOG being replaced at: {kept}", file=sys.stderr)
            idx = find_log_header(existing)
            if idx is not None:
                # Idempotent refresh: keep everything through the header,
                # replace what follows with the fresh extract. JSONL is the
                # source of truth; the LOG section is a regeneratable snapshot.
                output_path.write_text(existing[:idx] + formatted, encoding='utf-8')
                print(f"Refreshed LOG in: {output_file}", file=sys.stderr)
            else:
                output_path.write_text(existing.rstrip('\n') + '\n\n## LOG\n' + formatted, encoding='utf-8')
                print(f"Added LOG section to: {output_file}", file=sys.stderr)
        else:
            # New file: record the session and include the header, so every
            # later run refreshes the same session in place
            output_path.parent.mkdir(parents=True, exist_ok=True)
            cont = f"continues: {chain_line}\n" if ancestors else ""
            output_path.write_text(f"---\nsession_id: {session_id}\n{cont}---\n\n## LOG\n" + formatted,
                                   encoding='utf-8')
            print(f"Wrote to: {output_file}", file=sys.stderr)
        for f in ancestor_files_with_log(output_path, ancestors):
            print(f"⚠️  {f.name} still carries its own LOG for an earlier transcript of this window, which now "
                  f"duplicates part of this one. Make it a pointer:\n"
                  # Printed to be pasted: quoted and forward-slashed so it survives a space in the
                  # path and Git Bash on Windows, named for the Python that is running now, and
                  # pointing at this script wherever it was put (it has no fixed folder here).
                  f"    {Path(sys.executable).stem or 'python3'} \"{Path(sys.argv[0]).as_posix()}\" "
                  f"--stub \"{f.as_posix()}\" --into \"{Path(output_file).as_posix()}\"",
                  file=sys.stderr)
    else:
        print(formatted)
    report_agents()
    report_human()


def report_agents():
    """One line when the session launched sub-agents or received a report, so a change in how the
    app delivers reports shows as a count that doesn't add up. Printed before the person's count,
    which stays the last line."""
    written, launched = REPORTS['written'], len(REPORTS['launched'])
    if not (written or launched):
        return
    print(f"Agent reports: {written} in the LOG as report blocks "
          f"({launched} agent{'' if launched == 1 else 's'} launched)", file=sys.stderr)
    if launched and not written:
        print("   None arrived as a hand-back. They may still be running, or have failed. A transcript "
              "from before app version 2.1.272 (September 2026) has no hand-backs: a result that came as "
              "a task notification in its own turn is in the LOG as a quoted turn, and one that came "
              "mid-turn, or straight back to an AI that waited for its agent, was never in a LOG.",
              file=sys.stderr)


def report_human():
    """Last line of output, so it's the line you see. Silent when the transcript
    carries no origin markers (older Claude Code, Cursor): no count beats a wrong one."""
    sent, kept = HUMAN['sent'], HUMAN['kept']
    if not sent:
        return
    print(f"Your messages: {kept} of {sent} in the LOG", file=sys.stderr)
    if kept < sent:
        print(f"⚠️  {sent - kept} of your messages are NOT in the LOG. The extractor dropped "
              f"something it shouldn't have; check before trusting this capture.", file=sys.stderr)


if __name__ == '__main__':
    main()
