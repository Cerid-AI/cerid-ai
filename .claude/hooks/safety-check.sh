#!/bin/bash
# safety-check.sh: PreToolUse (Bash) guard against destructive shell commands.
#
# Canonical engine. bin/sync-agent-config copies it from
# ~/dotfiles/templates/cerid-subproject/.claude/hooks/ into each repo; edit it
# there, then run `sync-agent-config hooks`.
#
# Exit 2 denies the call (stderr is the reason the model sees); exit 0 allows.
# Reads Claude Code's payload (tool_input.command) and Grok Build's
# (toolInput.command; run_terminal_command matches the Bash matcher).
#
# The command is parsed, not grepped: a pattern counts only when it is the
# command being run, so `grep -rn "drop table" src/`, `make test > /dev/null`
# and a heredoc that quotes `rm -rf /` all pass. Denied:
#   - recursive rm/find -delete/chmod -R/chown -R on a protected path: / and
#     every top-level dir, $HOME and its direct children, /Users and /Volumes
#     to depth 3, system dirs to depth 2, the project, its ancestors and its
#     sibling repos, `.` `..` `*`, and "$VAR/" or "$VAR"/* (empty-var wipes)
#   - git reset --hard, git clean -f (without -n), git checkout/restore of the
#     whole tree, git stash clear, force or delete pushes to main/master
#     (-f, --force, --force-with-lease, +main, :main, --delete, --mirror)
#   - docker system prune, docker volume rm/prune
#   - DROP/TRUNCATE/FLUSHALL fed to a SQL client, dropdb
#   - dd of=/dev/..., writes to a raw disk device, mkfs/newfs, diskutil erase
#
# Per-repo additions live next to this hooks/ dir in .claude/safety-extra.patterns
# (never overwritten by the sync). One rule per line, Python regex, matched
# case-insensitively against the command with comments and heredoc bodies
# removed:
#   deny  <regex>    also deny a matching command
#   allow <regex>    a matching command skips the deny lines in this file
#                    (never the built-in rules above)
# Blank lines and lines starting with # are ignored.

HOOK_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export SAFETY_EXTRA="$HOOK_DIR/../safety-extra.patterns"
command -v python3 >/dev/null 2>&1 || exit 0
exec python3 -I /dev/fd/3 3<<'PY'
import json
import os
import re
import shlex
import subprocess
import sys

HOME = os.path.normpath(os.path.expanduser("~"))
SYS_ROOTS = ("/System", "/Library", "/usr", "/bin", "/sbin", "/etc", "/private",
             "/opt", "/var", "/Applications", "/cores", "/dev")
SQL_CLIENTS = {"psql", "mysql", "mariadb", "sqlite3", "duckdb", "clickhouse-client",
               "cockroach", "mongosh", "mongo", "redis-cli"}
SQL_DESTRUCTIVE = re.compile(
    r"\b(?:drop\s+(?:table|database|schema)\b|truncate\s+(?:table\s+)?[\w\"`]|"
    r"flushall\b|flushdb\b|dropdatabase\s*\()", re.I)
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "{", "!", "time",
            "command", "builtin", "nohup", "exec", "caffeinate"}
SEP_CHARS = set(";&|()\n")
REDIR_CHARS = set("<>&")
GLOB = re.compile(r"[*?\[]")
FIND_FILTERS = {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename",
                "-regex", "-iregex", "-newer", "-mtime", "-mmin", "-atime", "-amin",
                "-ctime", "-cmin", "-size", "-user", "-group", "-perm", "-empty",
                "-links", "-inum", "-samefile"}


def scrub(s):
    """Drop comments and heredoc bodies (outside quotes); return (text, bodies)."""
    out, bodies, pending = [], [], []
    i, n, quote = 0, len(s), None
    while i < n:
        c = s[i]
        if quote == "'":
            out.append(c)
            i += 1
            if c == "'":
                quote = None
            continue
        if c == "\\" and i + 1 < n:
            out.append(s[i:i + 2])
            i += 2
            continue
        if quote == '"':
            out.append(c)
            i += 1
            if c == '"':
                quote = None
            continue
        if c in "'\"":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "#" and (i == 0 or s[i - 1] in " \t\n;&|()"):
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if s.startswith("<<", i) and not s.startswith("<<<", i):
            m = re.match(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([A-Za-z0-9_.-]+))", s[i:])
            if m:
                delim = next(g for g in m.groups()[1:] if g is not None)
                pending.append((delim, m.group(1) == "-"))
                out.append(s[i:i + m.end()])
                i += m.end()
                continue
        if c == "\n" and pending:
            out.append(c)
            i += 1
            for delim, tabs in pending:
                body = []
                while i < n:
                    j = s.find("\n", i)
                    line = s[i:] if j < 0 else s[i:j]
                    i = n if j < 0 else j + 1
                    if (line.lstrip("\t") if tabs else line) == delim:
                        break
                    body.append(line)
                bodies.append("\n".join(body))
            pending = []
            continue
        out.append(c)
        i += 1
    return "".join(out), "\n".join(bodies)


def tokens(text):
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return re.findall(r"[;&|()\n]+|[<>]+&?|[^\s;&|()<>]+", text)


SUBST = re.compile(r"\$\(((?:[^()]|\([^()]*\))*)\)|`([^`]*)`")


def simple_commands(text, depth=0):
    toks, cmds, cur, i = tokens(text), [], [], 0
    while i < len(toks):
        t = toks[i]
        if t and set(t) <= SEP_CHARS:
            if cur:
                cmds.append(cur)
                cur = []
            i += 1
            continue
        if t and set(t) <= REDIR_CHARS:
            i += 2
            continue
        if t.isdigit() and i + 1 < len(toks) and toks[i + 1] and set(toks[i + 1]) <= REDIR_CHARS \
                and toks[i + 1] != "&":
            i += 1
            continue
        if depth < 4 and ("$(" in t or "`" in t):
            for m in SUBST.finditer(t):
                cmds.extend(simple_commands(m.group(1) or m.group(2) or "", depth + 1))
        cur.append(t)
        i += 1
    if cur:
        cmds.append(cur)
    return cmds


def unwrap(argv):
    i = 0
    while i < len(argv):
        w = argv[i]
        b = os.path.basename(w)
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
        elif b in ("sudo", "doas"):
            i += 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 2 if argv[i] in ("-u", "-g", "-C", "-h", "-p", "-U", "-D", "-r", "-t", "-T") else 1
        elif b == "env":
            i += 1
            while i < len(argv) and (argv[i].startswith("-") or "=" in argv[i]):
                i += 2 if argv[i] in ("-u", "-C", "-S", "-P") else 1
        elif b == "nice":
            i += 1
            if i < len(argv) and argv[i] == "-n":
                i += 2
        elif b == "timeout":
            i += 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 2 if argv[i] in ("-s", "-k") else 1
            i += 1
        elif b in KEYWORDS:
            i += 1
            while i < len(argv) and argv[i].startswith("-") and b in ("exec", "command", "caffeinate", "time"):
                i += 2 if (b == "exec" and argv[i] == "-a") else 1
        else:
            break
    return argv[i:]


class Ctx:
    def __init__(self, cwd, project):
        self.cwd = cwd
        self.project = os.path.normpath(project) if project else None
        self.project_real = os.path.realpath(project) if project else None


def norm(p):
    # POSIX normpath keeps a leading "//"; collapse it so "//Users/x" classifies like "/Users/x".
    p = os.path.normpath(p)
    return "/" + p.lstrip("/") if p.startswith("/") else p


def depth(p):
    return 0 if p == "/" else p.count("/")


def under(p, root):
    return p == root or p.startswith(root + "/")


def classify(p, ctx):
    """'system' or 'project' when p must not be wiped recursively, else None."""
    if depth(p) <= 1:
        return "system"
    if p == HOME or under(HOME, p) or os.path.dirname(p) == HOME:
        return "system"
    if under(p, "/Users") and depth(p) <= 3:
        return "system"
    if under(p, "/Volumes") and depth(p) <= 3:
        return "system"
    if any(under(p, r) for r in SYS_ROOTS) and depth(p) <= 2:
        return "system"
    for proj in {ctx.project, ctx.project_real} - {None}:
        if p == proj or under(proj, p) or os.path.dirname(p) == os.path.dirname(proj):
            return "project"
    return None


DOT_FORM = re.compile(r"(?:\.{1,2}/)*(?:\.{1,2}|\*|\.\*)/?")
VAR_HEAD = re.compile(r"^\$(?:\{(\w+)\}|(\w+))(.*)$")


def target_class(t, ctx):
    """Classify one rm/find/chmod target. Returns (class, shown) or (None, None)."""
    if not t:
        return None, None
    if DOT_FORM.fullmatch(t):
        return "project", t
    if t.startswith("~"):
        t = os.path.expanduser(t)
        if t.startswith("~"):
            return "system", f"{t} (unresolved home directory)"
    if "`" in t or "$(" in t:
        return "system", f"{t} (command substitution; spell the path out)"
    m = VAR_HEAD.match(t)
    if m:
        name, rest = m.group(1) or m.group(2), m.group(3)
        if name == "HOME":
            t = HOME + rest
        else:
            # Unknown until run. Judge the worst case, the variable empty: a remainder that
            # normalises to / or to a glob directly under / wipes the root (or, for a bare
            # $VAR, whatever it names).
            r = norm("/" + rest) if rest else ""
            if r in ("", "/") or (r.count("/") == 1 and GLOB.search(r)):
                return "system", f"${name}{rest} (unknown until run; spell the path out)"
            if name != "PWD" or ctx.cwd is None:
                return None, None
            # $PWD is also judged at the cwd this hook tracks; either reading can block.
            t = ctx.cwd + rest
    if "$" in t:
        return None, None
    if not t.startswith("/"):
        if ctx.cwd is None:
            return None, None
        t = os.path.join(ctx.cwd, t)
    parts = t.split("/")
    for k, comp in enumerate(parts):
        if GLOB.search(comp):
            prefix = norm("/".join(parts[:k]) or "/")
            last = k == len(parts) - 1 or all(not x for x in parts[k + 1:])
            if last and comp not in ("*", ".*"):
                return None, None
            c = classify(prefix, ctx)
            return (c, t) if c else (None, None)
    p = norm(t)
    c = classify(p, ctx)
    return (c, p) if c else (None, None)


def split_flags(args):
    flags, targets, end = [], [], False
    for a in args:
        if not end and a == "--":
            end = True
        elif not end and a.startswith("-") and a != "-":
            flags.append(a)
        else:
            targets.append(a)
    return flags, targets


def is_recursive(flags):
    return any(f == "--recursive" or (not f.startswith("--") and ("r" in f or "R" in f)) for f in flags)


def check_rm(args, ctx, verb="rm"):
    flags, targets = split_flags(args)
    if not is_recursive(flags):
        return None
    for t in targets:
        c, shown = target_class(t, ctx)
        if c:
            return f"recursive {verb} of a protected path: {shown}"
    return None


def check_find(args, ctx):
    i = 0
    while i < len(args) and args[i] in ("-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x"):
        i += 1
    starts = []
    while i < len(args) and not args[i].startswith("-") and args[i] not in ("(", "!", ")"):
        starts.append(args[i])
        i += 1
    rest = args[i:]
    destructive = "-delete" in rest or any(
        a in ("-exec", "-execdir", "-ok", "-okdir") and j + 1 < len(rest) and os.path.basename(rest[j + 1]) == "rm"
        for j, a in enumerate(rest))
    if not destructive:
        return None
    filtered = any(a in FIND_FILTERS for a in rest)
    for s in starts or ["."]:
        c, shown = target_class(s, ctx)
        if c == "system" or (c == "project" and not filtered):
            return f"find -delete over a protected path: {shown}"
    return None


GIT_OPT_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}


def git_split(argv):
    i, cdir = 1, None
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] == "-C" and i + 1 < len(argv):
            cdir = argv[i + 1]
        i += 2 if argv[i] in GIT_OPT_ARG else 1
    if i >= len(argv):
        return None, [], cdir
    return argv[i], argv[i + 1:], cdir


def current_branch(ctx, cdir):
    where = ctx.cwd or ctx.project or "."
    if cdir:
        where = os.path.join(where, os.path.expanduser(cdir))
    try:
        r = subprocess.run(["git", "-C", where, "symbolic-ref", "--short", "-q", "HEAD"],
                           capture_output=True, text=True, timeout=3)
        return r.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


MAIN = re.compile(r"(?:refs/heads/)?(?:main|master)")


def check_push(args, ctx, cdir):
    force = delete = False
    pos, i = [], 0
    while i < len(args):
        a = args[i]
        if a == "--":
            pos.extend(args[i + 1:])
            break
        if a.startswith("--"):
            if a == "--force" or a.startswith("--force-with-lease"):
                force = True
            elif a == "--delete":
                delete = True
            elif a == "--mirror":
                return "git push --mirror rewrites every remote ref"
            elif a in ("--repo", "--receive-pack", "--exec", "--push-option"):
                i += 1
        elif a.startswith("-") and len(a) > 1:
            if a == "-o":
                i += 1
            else:
                force = force or "f" in a
                delete = delete or "d" in a
        else:
            pos.append(a)
        i += 1
    refspecs = pos[1:]
    branch = None
    for r in refspecs:
        plus = r.startswith("+")
        r = r.lstrip("+")
        src, _, dst = r.partition(":") if ":" in r else (r, "", r)
        if dst == "HEAD":
            branch = branch or current_branch(ctx, cdir)
            dst = branch or "HEAD"
        if not MAIN.fullmatch(dst):
            continue
        if ":" in r and src == "":
            return f"git push deletes {dst}"
        if delete:
            return f"git push --delete {dst}"
        if force or plus:
            return f"force push to {dst}"
    if not refspecs and force:
        branch = current_branch(ctx, cdir)
        if branch is None or MAIN.fullmatch(branch):
            return f"force push with no refspec while on {branch or 'an unknown branch'}"
    return None


def check_git(argv, ctx):
    sub, args, cdir = git_split(argv)
    flags, paths = split_flags(args)
    short = "".join(f[1:] for f in flags if not f.startswith("--"))
    if sub == "reset" and "--hard" in flags:
        return "git reset --hard discards uncommitted work"
    if sub == "clean" and ("f" in short or "--force" in flags) and "n" not in short and "--dry-run" not in flags:
        return "git clean -f deletes untracked files"
    whole = any(p in (".", "./", ":/", "*", ":/*") for p in paths)
    if sub == "checkout" and (whole or "f" in short or "--force" in flags):
        return "git checkout of the whole tree discards uncommitted work"
    if sub == "restore" and whole and ("--staged" not in flags and "S" not in short
                                       or "--worktree" in flags or "W" in short):
        return "git restore of the whole tree discards uncommitted work"
    if sub == "stash" and args[:1] == ["clear"]:
        return "git stash clear drops every stash"
    if sub == "push":
        return check_push(args, ctx, cdir)
    return None


def check_argv(argv, ctx, depth_=0):
    argv = unwrap(argv)
    if not argv:
        return None
    cmd = os.path.basename(argv[0])
    args = argv[1:]
    if cmd == "cd":
        dest = args[0] if args else "~"
        if dest == "~" or dest.startswith("~/"):
            dest = HOME + dest[1:]
        if dest.startswith("$HOME"):
            dest = HOME + dest[5:]
        if dest == "-" or "$" in dest or "`" in dest:
            ctx.cwd = None
        elif ctx.cwd is not None or dest.startswith("/"):
            ctx.cwd = os.path.normpath(os.path.join(ctx.cwd or "/", dest))
        return None
    if cmd in SHELLS and depth_ < 4:
        for j, a in enumerate(args):
            if a.startswith("-") and not a.startswith("--") and "c" in a and j + 1 < len(args):
                return analyze(args[j + 1], ctx, depth_ + 1)
        return None
    if cmd == "eval" and depth_ < 4:
        return analyze(" ".join(args), ctx, depth_ + 1)
    if cmd == "xargs":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in ("-n", "-I", "-L", "-P", "-s", "-E", "-d", "-a", "-J", "-R", "-S") else 1
        return check_argv(args[i:], ctx, depth_) if i < len(args) else None
    if cmd == "rm":
        return check_rm(args, ctx)
    if cmd in ("chmod", "chown", "chgrp"):
        flags, targets = split_flags(args)
        if is_recursive(flags):
            for t in targets[1:]:
                c, shown = target_class(t, ctx)
                if c:
                    return f"recursive {cmd} of a protected path: {shown}"
        return None
    if cmd == "find":
        return check_find(args, ctx)
    if cmd == "git":
        return check_git(argv, ctx)
    if cmd in ("docker", "podman"):
        words = [a for a in args if not a.startswith("-")]
        if words[:2] == ["system", "prune"]:
            return "docker system prune deletes stopped containers, images and caches"
        if words[:1] == ["volume"] and len(words) > 1 and words[1] in ("rm", "remove", "prune"):
            return "docker volume removal deletes stored data"
        return None
    if cmd == "dropdb":
        return "dropdb deletes a database"
    if cmd == "dd" and any(a.startswith("of=/dev/") for a in args):
        return "dd onto a device"
    if re.match(r"^(mkfs|newfs)", cmd):
        return f"{cmd} formats a device"
    if cmd == "diskutil" and args and re.match(
            r"(?i)^(erase\w*|zerodisk|randomdisk|secureerase|partitiondisk|reformat)$", args[0]):
        return f"diskutil {args[0]} erases a disk"
    if cmd == "diskutil" and args[:1] == ["apfs"] and len(args) > 1 and re.match(
            r"(?i)^(delete\w*|erase\w*)$", args[1]):
        return f"diskutil apfs {args[1]} deletes a volume"
    return None


def uses_sql_client(cmds):
    for argv in cmds:
        argv = unwrap(argv)
        if not argv:
            continue
        b = os.path.basename(argv[0])
        if b in SQL_CLIENTS:
            return True
        if b in ("docker", "podman", "kubectl", "docker-compose") and "exec" in argv:
            if any(os.path.basename(a) in SQL_CLIENTS for a in argv):
                return True
    return False


def analyze(command, ctx, depth_=0):
    text, bodies = scrub(command)
    if re.search(r">\|?\s*/dev/(?:r?disk\d|sd[a-z]|nvme|hd[a-z]|mmcblk)", text):
        return "write to a raw disk device"
    cmds = simple_commands(text)
    if uses_sql_client(cmds) and SQL_DESTRUCTIVE.search(text + "\n" + bodies):
        return "destructive SQL sent to a database client"
    for argv in cmds:
        why = check_argv(argv, ctx, depth_)
        if why:
            return why
    return None


def extras(path, text):
    deny, allow = [], []
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        kind, _, rx = s.partition(" ")
        try:
            pat = re.compile(rx.strip(), re.I)
        except re.error as e:
            sys.stderr.write(f"safety-check: bad pattern in {path}: {rx.strip()} ({e})\n")
            continue
        if kind == "deny":
            deny.append(pat)
        elif kind == "allow":
            allow.append(pat)
    if any(p.search(text) for p in allow):
        return None
    for p in deny:
        if p.search(text):
            return f"repo rule in .claude/safety-extra.patterns: {p.pattern}"
    return None


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    command = ti.get("command") if isinstance(ti, dict) else None
    if not isinstance(command, str) or not command.strip():
        return 0
    project = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("workspaceRoot") or payload.get("cwd") or os.getcwd()
    cwd = ti.get("cwd") if isinstance(ti.get("cwd"), str) else None
    ctx = Ctx(cwd or payload.get("cwd") or os.getcwd(), project)
    why = analyze(command, ctx)
    if not why:
        why = extras(os.environ.get("SAFETY_EXTRA", ""), scrub(command)[0])
    if not why:
        return 0
    shown = command if len(command) <= 300 else command[:300] + " ..."
    sys.stderr.write(
        f"BLOCKED by safety-check: {why}\nCommand: {shown}\n"
        "If this is really intended, ask the operator to run it.\n")
    return 2


sys.exit(main())
PY
