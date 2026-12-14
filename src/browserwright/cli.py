"""Top-level ``browserwright`` CLI dispatch.

Subcommands:
  session new | reset | end | list | prune        (P2: explicit session creation)
  whoami --session=ID
  task <site>/<name> [--arg=val ...]    NOT IN v0.1 ENTRY: minimal stub
  install
  doctor
  list-tasks [--site SITE]
  index rebuild
  memory show [--site SITE | --global]
  version
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

from . import __version__


HELP = """browserwright — Layer 2 of the browser stack.

Usage:
  browserwright -s <session-id> [--env NAME ...] [--timeout SECONDS] -e 'page.goto("https://example.com"); print(page.title())'
  browserwright -s <session-id> [--env NAME ...] [--timeout SECONDS] -f script.py
  browserwright -s <session-id> [--env NAME ...] [--timeout SECONDS] --code-stdin < script.py

      --timeout SECONDS  the call deadline (default 90). When it runs out the
                         code is stopped, its executor is recycled, and the
                         command exits 7 (DeadlineExceeded). One Playwright
                         call running out of its own timeout= exits 8
                         (OperationTimeout) when the code does not catch it.

  browserwright session new --backend=<extension|cdp> --name=SESSION_LABEL [--reuse] [--create | --attach=PORT] [--no-human-input] [--json]
  browserwright recover --session=<id>          (the one recovery verb: exit 0 healthy, 4 needs-human)
  browserwright session reset <id>
  browserwright session end <id>          (also `session end --session=<id>`)
  browserwright session attach-active [--session=ID | -s ID] [--json]
  browserwright session list [--json]
  browserwright session prune [--idle=SECONDS]
  browserwright whoami --session=ID
  browserwright handoff wait <id> [--timeout S]  (0 handed back, 75 pending, 4 declined, 3 expired/cancelled, 1 unknown/unreachable)
  browserwright handoff cancel <id>
  browserwright userscript {push|list|remove|toggle|logs} ...

  browserwright markdown <url> [--mode=auto|article|full] [--backend=extension|cdp]
                               [--attach=<port|url>] [--out=PATH] [--max-chars=N]
                               [--name=LABEL] [--timeout=SECONDS]
      One page as Markdown. Creates and tears down its own session, so it takes
      no -s. Absolute links, shadow DOM flattened in, HTML only.

  browserwright search <query> [--limit=N] [--json] [--backend=extension|cdp]
                               [--attach=<port|url>] [--search-url=TEMPLATE]
                               [--name=LABEL] [--timeout=SECONDS]
      One results page as ranked links (+ answer box / knowledge panel).
      Self-sessioned like markdown. Captcha/consent walls exit 5.

  browserwright -s <session-id> task <site>/<name> [--env NAME ...] [--key=value ...] [--isolated]
  browserwright list-tasks [--site SITE] [--query Q] [--json]

  browserwright install
  browserwright doctor [--json]
  browserwright index rebuild
  browserwright memory show [--site SITE | --global]
  browserwright memory forget --pattern PAT (--site SITE | --global) [--yes]
  browserwright memory replace --pattern PAT --with 'TEXT' (--site SITE | --global) [--yes]

  browserwright version [--json | check]
  browserwright mcp                      (stdio MCP server, 22 structured browser tools)
  browserwright --print-skill            (alias: print-skill)

Global option (valid before or after any subcommand):
  --daemon-url URL   reach the daemon at URL instead of http://127.0.0.1:19990.
                     Equivalent to $BW_DAEMON_URL or the `daemon_url` config
                     key. Setting it explicitly also means browserwright will
                     never auto-start or restart that daemon.
"""

TASK_HELP = """Usage:
  browserwright -s <session-id> task <site>/<name> [--env NAME ...] [--key=value ...] [--isolated]

Runs a site-skill task in the bound Browserwright session. Session may also be
provided as --session=<id> after `task`, or via BD_SESSION.

Tasks run in the daemon-launched resident executor, whose PATH may differ from
the invoking shell. Environment variables are not forwarded implicitly. Select
only the names this request needs; for local executable lookup, use --env PATH.

Flags:
  --env NAME             forward one variable from this CLI process for this
                         task request only; repeat for multiple variables
  --json-args JSON       merge a JSON object into task args
  --json-output          print task result as JSON
  --output json          alias for --json-output

Executable lookup examples:
  browserwright -s "$sid" task local.example/build --env PATH
  browserwright -s "$sid" --env PATH -e 'run_task("local.example/build")'
"""

USERSCRIPT_HELP = """Usage:
  browserwright [-s <session-id>] userscript {push|install|list|remove|toggle|logs} ...

For push/install:
  browserwright -s <session-id> userscript push ./script.user.js [--verify]

`--verify` is handled by browserwright: after a successful daemon push it
reloads the bound tab and prints a screenshot path. Session may also come from
--session=<id> after `userscript`, or BD_SESSION.
"""


def _coerce(value: str) -> object:
    # try JSON first so callers can pass numbers/lists/etc.
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _parse_kv_args(args: list[str]) -> dict:
    out: dict[str, object] = {}
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if not a.startswith("--"):
            i += 1
            continue
        key, eq, value = a[2:].partition("=")
        if eq:
            out[key] = _coerce(value)
        elif i + 1 < n and not args[i + 1].startswith("--"):
            # space form: `--query "hacker news"` (the form --help advertises).
            # Consume the next token as the value unless it's another flag.
            out[key] = _coerce(args[i + 1])
            i += 1
        else:
            out[key] = True
        i += 1
    return out


def _split_global_session(args: list[str]) -> tuple[Optional[str], list[str], Optional[str]]:
    """Extract a leading global ``-s/--session`` without changing command args."""
    session_id: Optional[str] = None
    rest: list[str] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a in {"-s", "--session"}:
            if i + 1 >= n:
                return None, [], f"{a} requires a value"
            session_id = args[i + 1]
            i += 2
            continue
        if a.startswith("--session="):
            session_id = a.split("=", 1)[1]
            i += 1
            continue
        rest.extend(args[i:])
        break
    return session_id, rest, None


def _extract_session_arg(args: list[str]) -> tuple[Optional[str], list[str], Optional[str]]:
    """Remove ``-s/--session`` from a subcommand arg list."""
    session_id: Optional[str] = None
    out: list[str] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a in {"-s", "--session"}:
            if i + 1 >= n:
                return None, [], f"{a} requires a value"
            session_id = args[i + 1]
            i += 2
            continue
        if a.startswith("--session="):
            session_id = a.split("=", 1)[1]
            i += 1
            continue
        out.append(a)
        i += 1
    return session_id, out, None


def _bind_cli_session(session_id: Optional[str]):
    from .errors import NoSession
    from .session import Session, set_session
    from .session_ctx import resolve_session_or_env

    try:
        rec = resolve_session_or_env(session_id)
    except NoSession as e:
        print(str(e), file=sys.stderr)
        return e.exit_code
    set_session(Session(record=rec))
    return 0


def _parse_env_option(
    args: list[str], index: int,
) -> tuple[str, int, Optional[str]]:
    """Parse one name-only ``--env`` option at ``index`` if present."""
    arg = args[index]
    if arg == "--env":
        if index + 1 >= len(args) or args[index + 1].startswith("-"):
            return "", 0, "--env requires a variable name"
        name = args[index + 1]
        consumed = 2
    elif arg.startswith("--env="):
        name = arg.split("=", 1)[1]
        consumed = 1
    else:
        return "", 0, None
    error = _validate_request_env_name(name)
    if error:
        return "", 0, error
    return name, consumed, None


def _parse_execute_args(
    args: list[str],
) -> tuple[Optional[str], Optional[str], list[str], Optional[str]]:
    """Parse playwriter-style execution flags.

    Supports both short and long forms:
      browserwright -s 1 -e 'print(snapshot())'
      browserwright --session=1 --execute='print(snapshot())'
    """
    session_id: Optional[str] = None
    code: Optional[str] = None
    code_file: Optional[str] = None
    env_names: list[str] = []
    code_stdin = False
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a in {"-s", "--session"}:
            if i + 1 >= n:
                return None, None, [], f"{a} requires a value"
            session_id = args[i + 1]
            i += 2
            continue
        if a.startswith("--session="):
            session_id = a.split("=", 1)[1]
            i += 1
            continue
        env_name, consumed, env_error = _parse_env_option(args, i)
        if env_error:
            return None, None, [], env_error
        if consumed:
            env_names.append(env_name)
            i += consumed
            continue
        if a in {"-e", "--execute"}:
            if i + 1 >= n:
                return None, None, [], f"{a} requires a value"
            if code is not None or code_file is not None or code_stdin:
                return (
                    None, None, [],
                    "pass only one of -e, -f, or --code-stdin",
                )
            value = args[i + 1]
            if value == "-":
                code_stdin = True
            else:
                code = value
            i += 2
            continue
        if a.startswith("--execute="):
            if code is not None or code_file is not None or code_stdin:
                return (
                    None, None, [],
                    "pass only one of -e, -f, or --code-stdin",
                )
            value = a.split("=", 1)[1]
            if value == "-":
                code_stdin = True
            else:
                code = value
            i += 1
            continue
        if a in {"-f", "--code-file"}:
            if i + 1 >= n:
                return None, None, [], f"{a} requires a value"
            if code is not None or code_file is not None or code_stdin:
                return (
                    None, None, [],
                    "pass only one of -e, -f, or --code-stdin",
                )
            code_file = args[i + 1]
            i += 2
            continue
        if a.startswith("--code-file="):
            if code is not None or code_file is not None or code_stdin:
                return (
                    None, None, [],
                    "pass only one of -e, -f, or --code-stdin",
                )
            code_file = a.split("=", 1)[1]
            i += 1
            continue
        if a == "--code-stdin":
            if code is not None or code_file is not None or code_stdin:
                return (
                    None, None, [],
                    "pass only one of -e, -f, or --code-stdin",
                )
            code_stdin = True
            i += 1
            continue
        return None, None, [], f"unknown execute argument: {a!r}"
    if not session_id:
        return None, None, [], "missing session id: pass -s <id>"
    if code_file is not None:
        try:
            code = Path(code_file).read_text()
        except OSError as e:
            return (
                None, None, [],
                f"cannot read code file {code_file!r}: {e}",
            )
    elif code_stdin:
        code = sys.stdin.read()
    if code is None:
        return (
            None, None, [],
            "missing code: pass -e '<python>', -f <path>, or --code-stdin",
        )
    return session_id, code, env_names, None


def _validate_request_env_name(name: str) -> Optional[str]:
    """Validate one name-only ``--env`` argument without echoing its value."""
    from ._executor.protocol import is_valid_env_name

    if not name:
        return "--env requires a variable name"
    if "=" in name:
        var_name = name.split("=", 1)[0]
        if is_valid_env_name(var_name):
            return (
                f"--env {var_name!r} must not include a value; "
                "pass the variable name only"
            )
        return "--env must contain a variable name only, not NAME=value"
    if not is_valid_env_name(name):
        return "invalid environment variable name for --env"
    return None


def _resolve_request_env(
    env_names: list[str],
) -> tuple[dict[str, str], Optional[str]]:
    """Select explicit variables from this CLI process for one request."""
    values: dict[str, str] = {}
    for name in env_names:
        if name not in os.environ:
            return {}, f"environment variable {name!r} is not set"
        values[name] = os.environ[name]
    return values, None


def _parse_timeout_value(raw: object) -> tuple[Optional[float], Optional[str]]:
    """Validate one ``--timeout`` value: positive seconds, finite."""
    import math

    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None, f"--timeout must be a number of seconds, got {raw!r}"
    if not math.isfinite(value) or value <= 0:
        return None, f"--timeout must be a positive number of seconds, got {raw!r}"
    return value, None


def _extract_timeout_arg(
    args: list[str],
) -> tuple[Optional[float], list[str], Optional[str]]:
    """Remove ``--timeout SECONDS`` / ``--timeout=SECONDS`` from ``args``.

    The call deadline (ADR-0014). ``None`` means the caller did not set one,
    and the default applies."""
    timeout: Optional[float] = None
    out: list[str] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--timeout":
            if i + 1 >= n:
                return None, [], "--timeout requires a value in seconds"
            raw: object = args[i + 1]
            i += 2
        elif a.startswith("--timeout="):
            raw = a.split("=", 1)[1]
            i += 1
        else:
            out.append(a)
            i += 1
            continue
        timeout, err = _parse_timeout_value(raw)
        if err:
            return None, [], err
    return timeout, out, None


def _cmd_execute(args: list[str]) -> int:
    usage = ("usage: browserwright -s <session-id> [--env NAME ...] "
             "[--timeout SECONDS] "
             "(-e 'print(snapshot())' | -f script.py | --code-stdin)")
    timeout_s, args, err = _extract_timeout_arg(args)
    if not err:
        session_id, code, env_names, err = _parse_execute_args(args)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        print(usage, file=sys.stderr)
        return 1
    request_env, err = _resolve_request_env(env_names)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1
    from .errors import DEFAULT_CALL_TIMEOUT_S
    from .repl import inline
    return inline.run_code(
        code or "",
        session_id=session_id or "",
        env=request_env,
        timeout_s=DEFAULT_CALL_TIMEOUT_S if timeout_s is None else timeout_s,
    )


def _extract_env_args(
    args: list[str],
) -> tuple[list[str], list[str], Optional[str]]:
    """Remove repeatable name-only ``--env`` options from command arguments."""
    env_names: list[str] = []
    out: list[str] = []
    i, n = 0, len(args)
    while i < n:
        arg = args[i]
        env_name, consumed, env_error = _parse_env_option(args, i)
        if env_error:
            return [], [], env_error
        if consumed:
            env_names.append(env_name)
            i += consumed
            continue
        out.append(arg)
        i += 1
    return env_names, out, None


def _cmd_task(args: list[str], *, session_id: Optional[str] = None) -> int:
    if args and args[0] in {"-h", "--help"}:
        sys.stdout.write(TASK_HELP)
        return 0
    usage = (
        "usage: browserwright -s <session-id> task <site>/<name> "
        "[--env NAME ...] [--key=val ...]"
    )
    if not args:
        print(usage, file=sys.stderr)
        return 1
    inner_session, args, err = _extract_session_arg(args)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1
    if inner_session:
        session_id = inner_session
    env_names, args, err = _extract_env_args(args)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1
    request_env, err = _resolve_request_env(env_names)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1
    if not args:
        print(usage, file=sys.stderr)
        return 1
    spec = args[0]
    if "/" not in spec:
        print("task spec must be <site>/<name>", file=sys.stderr)
        return 1
    bound = _bind_cli_session(session_id)
    if bound:
        return bound
    site, name = spec.split("/", 1)
    kwargs = _parse_kv_args(args[1:])
    if kwargs.get("output") == "json":
        kwargs["json_output"] = True
    json_output = bool(kwargs.pop("json_output", False) or kwargs.pop("json-output", False))
    kwargs.pop("output", None)
    # JSON-args envelope for Layer 3 callers.
    js = kwargs.pop("json-args", None)
    if js is not None:
        if isinstance(js, str):
            kwargs.update(json.loads(js))
        elif isinstance(js, dict):
            kwargs.update(js)
    isolated = bool(kwargs.pop("isolated", False))
    from ._executor.client import run_task_on_executor
    from .session import current_session

    try:
        response = run_task_on_executor(
            current_session(),
            site,
            name,
            args=kwargs,
            isolated=isolated,
            env=request_env,
        )
    except Exception as e:  # noqa: BLE001
        print(f"task crashed: {e!r}", file=sys.stderr)
        return 3
    if response.console:
        sys.stdout.write(response.console)
    for warning in response.warnings:
        sys.stderr.write(f"[WARNING] {warning}\n")
    if response.truncated:
        sys.stderr.write("[output truncated]\n")
    if response.error is not None:
        error_type = str(response.error.get("type") or "Exception")
        message = str(response.error.get("msg") or "")
        if error_type == "FileNotFoundError":
            print(f"task not found: {message}", file=sys.stderr)
            return 1
        print(f"task crashed: {error_type}({message!r})", file=sys.stderr)
        return response.exit_code or 3
    if response.task_result_json is None:
        print("task crashed: executor returned no task result", file=sys.stderr)
        return 3
    if json_output:
        result = json.loads(response.task_result_json)
        sys.stdout.write(json.dumps(result, default=str))
    else:
        if response.return_value is None:
            print("task crashed: executor returned no repr result", file=sys.stderr)
            return 3
        if response.truncated:
            # This path prints the repr as DATA, so a silent cut would corrupt
            # the caller's result rather than merely shorten a display string.
            print("[task] result was truncated by the response bound; use "
                  "--output json for the structured result", file=sys.stderr)
        sys.stdout.write(response.return_value)
    sys.stdout.write("\n")
    return 0


MARKDOWN_HELP = """Usage:
  browserwright markdown <url> [--mode=auto|article|full] [--backend=extension|cdp]
                              [--attach=<port|url>] [--out=PATH] [--max-chars=N]
                              [--name=LABEL]

Fetch one page and print it as Markdown. Owns its whole lifecycle: it creates a
throwaway session, navigates, converts, and tears the session down again — so
unlike every other browser-driving command it takes no -s/--session.

Links come out absolute, open shadow roots are flattened in, and same-origin
iframes are inlined. Only HTML is converted; anything else is refused with its
Content-Type rather than silently returning an empty-looking result.

Flags:
  --mode=auto      (default) extract the main content; if extraction collapses,
                   fall back to the page with nav/aside/footer/forms removed
  --mode=article   force extraction
  --mode=full      the page verbatim — use it when you want the navigation,
                   a form, or every link
  --backend        extension (default, the user's real Chrome) | cdp
                   (cdp alone launches an isolated Chrome we own)
  --attach=TARGET  borrow a browser someone else owns instead: a local port
                   (9222) or a CDP URL (ws://…, or http(s)://… whose
                   /json/version names the ws). Implies --backend=cdp; the
                   browser is left running afterwards. Same values as
                   `session new --attach`.
  --out=PATH       write the full Markdown here instead of a temp file
  --max-chars=N    cap what is printed (default 8000; 0 prints everything).
                   The FULL text is always written to the file either way.
  --name=LABEL     session label; shows as the Chrome tab group title
  --timeout=SECONDS
                   the call deadline for the navigate-and-convert step
                   (default 90); running out exits 7 (DeadlineExceeded)
"""

# Runs inside the session's executor, which is the only place a live `page`
# exists. Values arrive through the request environment (names only cross the
# CLI boundary, never values — same discipline as `--env`), and the markdown
# rides back on disk rather than through the executor's 10000-char console cap.
_MARKDOWN_CODE = """
import os
from browserwright.repl.markdown import render_page_markdown

page.goto(os.environ["BW_MD_URL"])
_r = render_page_markdown(page, mode=os.environ["BW_MD_MODE"])
with open(os.environ["BW_MD_OUT"], "w", encoding="utf-8") as _f:
    _f.write(_r.markdown)
_bw_warn("markdown: rendered as %s (%d chars)" % (_r.mode_used, len(_r.markdown)))
for _n in _r.notes:
    _bw_warn("markdown: " + _n)
"""


def _throwaway_options(kw: dict) -> tuple[Optional[dict], Optional[str]]:
    """Parse the flags every self-sessioned command shares (``markdown``,
    ``search``): ``--backend``, ``--attach``, ``--timeout``.

    Returns ``(options, None)`` or ``(None, usage_error)``. Everything is
    validated here so a bad value is refused before anything touches the
    ledger or the daemon.
    """
    attach = kw.get("attach")
    backend = str(kw.get("backend", "cdp" if attach is not None else "extension"))
    if backend not in ("extension", "cdp"):
        return None, f"--backend must be extension or cdp, got {backend!r}"
    if attach is not None:
        if backend != "cdp":
            return None, (f"--attach borrows a CDP browser, so it implies "
                          f"--backend=cdp; got --backend={backend}")
        from .daemon.config import check_cdp_attach
        from .daemon.errors import UserError

        try:
            check_cdp_attach(attach)
        except UserError as e:
            return None, str(e)

    from .errors import DEFAULT_CALL_TIMEOUT_S

    timeout_s: float = DEFAULT_CALL_TIMEOUT_S
    if "timeout" in kw:
        parsed, err = _parse_timeout_value(kw["timeout"])
        if err:
            return None, err
        timeout_s = parsed  # type: ignore[assignment]
    return {"backend": backend, "attach": attach, "timeout_s": timeout_s}, None


def _open_throwaway_session(opts: dict, name: str) -> tuple[Optional[str], int]:
    """Mint the session a self-sessioned command uses and then ends.

    ``cdp`` has no meaning without an owner: it must either launch a browser or
    attach to one. Without --attach there is nobody to attach to, so it
    launches — a real Chrome, which on macOS takes the active window; the
    default backend is ``extension`` precisely so the common path never does
    that. With --attach (e.g. a remote CloakBrowser endpoint) it borrows that
    browser and leaves it be.
    """
    from . import session_create
    from .errors import BrowserwrightError

    try:
        return session_create.new(
            backend=opts["backend"],
            create=(opts["backend"] == "cdp" and opts["attach"] is None),
            attach=opts["attach"],
            name=name,
        ).id, 0
    except (ValueError, BrowserwrightError) as e:
        print(str(e), file=sys.stderr)
        return None, 1


def _end_throwaway_session(cmd: str, sid: str) -> None:
    """Always called from a ``finally``: a leaked session leaves a tab group
    behind in the user's real Chrome (issue #53)."""
    from . import session_create
    from .session_ctx import resolve_session_or_env

    try:
        session_create.end(resolve_session_or_env(sid))
    except Exception as e:  # noqa: BLE001 — never mask the real result
        print(f"[{cmd}] warning: could not end throwaway session {sid}: {e}",
              file=sys.stderr)


def _cmd_markdown(args: list[str]) -> int:
    """``browserwright markdown <url>`` — one page, as Markdown (ADR-0006).

    The one browser-driving command with no session argument: it mints a
    throwaway one, uses it, and ends it. Teardown runs in a `finally` because a
    leaked session leaves a tab group behind in the user's real Chrome (see
    issue #53 for why that path is worth watching).
    """
    if not args or args[0] in {"-h", "--help"}:
        sys.stdout.write(MARKDOWN_HELP)
        return 0 if args else 1

    url = args[0]
    if url.startswith("-"):
        print(f"usage error: expected a URL, got {url!r}", file=sys.stderr)
        print(MARKDOWN_HELP, file=sys.stderr)
        return 1
    kw = _parse_kv_args(args[1:])

    mode = str(kw.get("mode", "auto"))
    from .repl.markdown import DEFAULT_MAX_CHARS, MODES, spill_path

    if mode not in MODES:
        print(f"usage error: --mode must be one of {'|'.join(MODES)}, "
              f"got {mode!r}", file=sys.stderr)
        return 1
    opts, err = _throwaway_options(kw)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1
    try:
        max_chars = int(kw.get("max-chars", DEFAULT_MAX_CHARS))
    except (TypeError, ValueError):
        print("usage error: --max-chars must be an integer (0 = no cap)",
              file=sys.stderr)
        return 1

    out = kw.get("out")
    keep_file = out is not None
    out_path = str(out) if keep_file else spill_path(url)

    import contextlib

    from .repl import inline

    sid, rc = _open_throwaway_session(opts, str(kw.get("name", "markdown")))
    if sid is None:
        return rc

    try:
        rc = inline.run_code(
            _MARKDOWN_CODE,
            session_id=sid,
            env={"BW_MD_URL": url, "BW_MD_OUT": out_path, "BW_MD_MODE": mode},
            timeout_s=opts["timeout_s"],
        )
        if rc != 0:
            return rc
        try:
            text = Path(out_path).read_text(encoding="utf-8")
        except OSError as e:
            print(f"markdown: could not read rendered output: {e}",
                  file=sys.stderr)
            return 3
        if max_chars > 0 and len(text) > max_chars:
            from ._text import truncate_lines as _truncate_lines

            print(f"[markdown] truncated to {max_chars} of {len(text)} chars; "
                  f"full text: {out_path}", file=sys.stderr)
            sys.stdout.write(_truncate_lines(text, max_chars) + "\n")
            keep_file = True  # the caller needs it to see the rest
        else:
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
        return 0
    finally:
        if not keep_file:
            with contextlib.suppress(OSError):
                Path(out_path).unlink()
        _end_throwaway_session("markdown", sid)


SEARCH_HELP = """Usage:
  browserwright search <query> [--limit=N] [--json] [--backend=extension|cdp]
                               [--attach=<port|url>] [--search-url=TEMPLATE]
                               [--name=LABEL] [--timeout=SECONDS]

Search the web in a real browser and print the results page as ranked links:
title, URL, date and snippet, plus the engine's AI Overview, knowledge panel,
"people also ask" and related searches when the query triggered them. Links
only, never page bodies — read the ones worth it with `browserwright markdown`.

Owns its whole lifecycle like `markdown`: a throwaway session, torn down after.
Google's opaque `/goto?url=…` links (what a signed-out browser gets) are
resolved to the real URL. A captcha or consent wall fails with exit 5 instead
of returning an empty list; "nothing matched" is reported as zero results.

Flags:
  --limit=N        max results (default 10)
  --json           print the structured payload instead of text
  --backend        extension (default, the user's real Chrome) | cdp
  --attach=TARGET  borrow a CDP browser (port or ws/http(s) URL); implies
                   --backend=cdp, left running afterwards. Same values as
                   `session new --attach`.
  --search-url=T   results page template; {query} (URL-encoded) and {limit}
                   are substituted. Default: Google. The extraction expects
                   Google's markup.
  --name=LABEL     session label; shows as the Chrome tab group title
  --timeout=SECONDS
                   the call deadline for the search (default 90); running out
                   exits 7 (DeadlineExceeded)
"""

# Runs inside the session's executor; same value-passing discipline as
# _MARKDOWN_CODE, and the payload rides back on disk for the same reason.
_SEARCH_CODE = """
import json, os
from browserwright.repl.search import search_page

_p = search_page(page, os.environ["BW_SEARCH_QUERY"],
                 limit=int(os.environ["BW_SEARCH_LIMIT"]),
                 search_url=os.environ["BW_SEARCH_URL"])
with open(os.environ["BW_SEARCH_OUT"], "w", encoding="utf-8") as _f:
    json.dump(_p, _f, ensure_ascii=False)
_bw_warn("search: %d results%s" % (len(_p["results"]), " (engine: nothing matched)" if _p["noMatch"] else ""))
"""


def _cmd_search(args: list[str]) -> int:
    """``browserwright search <query>`` — one results page, as ranked links.

    Self-sessioned like ``markdown``. Every query word goes in the first
    argument (quote it); flags follow.
    """
    if not args or args[0] in {"-h", "--help"}:
        sys.stdout.write(SEARCH_HELP)
        return 0 if args else 1

    query = args[0].strip()
    if not query or query.startswith("-"):
        print(f"usage error: expected a query, got {args[0]!r}", file=sys.stderr)
        print(SEARCH_HELP, file=sys.stderr)
        return 1
    kw = _parse_kv_args(args[1:])

    from .repl.search import DEFAULT_LIMIT, DEFAULT_SEARCH_URL, render_results

    try:
        limit = int(kw.get("limit", DEFAULT_LIMIT))
        if limit < 1:
            raise ValueError
    except (TypeError, ValueError):
        print("usage error: --limit must be a positive integer", file=sys.stderr)
        return 1
    search_url = kw.get("search-url", DEFAULT_SEARCH_URL)
    if not isinstance(search_url, str) or "{query}" not in search_url:
        print("usage error: --search-url must contain {query}", file=sys.stderr)
        return 1
    opts, err = _throwaway_options(kw)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1

    import contextlib
    import tempfile

    from .repl import inline

    fd, out_path = tempfile.mkstemp(prefix="browserwright-search-", suffix=".json")
    os.close(fd)
    sid, rc = _open_throwaway_session(opts, str(kw.get("name", "search")))
    if sid is None:
        Path(out_path).unlink(missing_ok=True)
        return rc

    try:
        rc = inline.run_code(
            _SEARCH_CODE,
            session_id=sid,
            env={"BW_SEARCH_QUERY": query, "BW_SEARCH_LIMIT": str(limit),
                 "BW_SEARCH_URL": search_url, "BW_SEARCH_OUT": out_path},
            timeout_s=opts["timeout_s"],
        )
        if rc != 0:
            return rc
        try:
            payload = json.loads(Path(out_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"search: could not read the results: {e}", file=sys.stderr)
            return 3
        if kw.get("json"):
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(render_results(payload))
        return 0
    finally:
        with contextlib.suppress(OSError):
            Path(out_path).unlink()
        _end_throwaway_session("search", sid)


def _cmd_doctor(args: list[str]) -> int:
    """A4: a ``{status, message, fix}`` check table.

    ``doctor --json`` emits the machine form; default prints human-readable.
    Every ``fail`` check carries a non-empty ``fix`` (enforced in
    ``doctor_checks``). Exits nonzero (CI-style) if any check fails.
    """
    from .health import doctor_checks

    info = doctor_checks()
    info["skill_version"] = __version__
    checks = info.get("checks", [])
    any_fail = any(c.get("status") == "fail" for c in checks)

    if "--json" in args or "--output=json" in args or args[-2:] == ["--output", "json"]:
        sys.stdout.write(json.dumps(info, indent=2, default=str) + "\n")
        return 1 if any_fail else 0

    print(f"browserwright {__version__}")
    print()
    glyph = {"pass": "✓", "warn": "!", "fail": "✗"}
    for c in checks:
        status = c.get("status", "?")
        mark = glyph.get(status, "?")
        name = c.get("name", "?")
        print(f"  {mark} {name:14s} {c.get('message', '')}")
        # Always surface the recovery action for non-pass checks so the
        # human/agent reading the output has a next step.
        if status != "pass" and c.get("fix"):
            print(f"     fix: {c['fix']}")
    print()
    if any_fail:
        print("doctor: FAIL — address the fixes above.")
        return 1
    print("doctor: ok")
    return 0


def _cmd_install(_: list[str]) -> int:
    from . import install
    return install.run()


def _cmd_list_tasks(args: list[str]) -> int:
    kwargs = _parse_kv_args(args)
    from .discovery import list_tasks
    tasks = list_tasks(site=kwargs.get("site"), query=kwargs.get("query"))
    if kwargs.get("json") or kwargs.get("output") == "json":
        sys.stdout.write(json.dumps(tasks, default=str) + "\n")
        return 0
    if not tasks:
        print("(no tasks found)")
        return 0
    for t in tasks:
        print(f"  {t['site']}/{t['name']}  — {t.get('desc','')}")
    return 0


def _cmd_index(args: list[str]) -> int:
    if args and args[0] == "rebuild":
        from .discovery import rebuild_index
        out = rebuild_index()
        sys.stdout.write(json.dumps({"sites": len(out.get("sites", []))}, default=str) + "\n")
        return 0
    print("usage: browserwright index rebuild", file=sys.stderr)
    return 1


def _cmd_memory(args: list[str]) -> int:
    if not args:
        print("usage: browserwright memory {show|forget|replace} ...", file=sys.stderr)
        return 1
    sub = args[0]
    rest = args[1:]
    kwargs = _parse_kv_args(rest)
    from .memory import global_memory, site_memory

    if sub == "show":
        if kwargs.get("global"):
            out = global_memory().read()
            sys.stdout.write(json.dumps(out, indent=2, default=str) + "\n")
            return 0
        site = kwargs.get("site")
        if not site:
            print("specify --site=SITE or --global", file=sys.stderr)
            return 1
        sys.stdout.write(json.dumps(site_memory(site).read(),
                                    indent=2, default=str) + "\n")
        return 0

    if sub == "forget":
        pattern = kwargs.get("pattern")
        if not pattern:
            print("usage: memory forget --pattern=PAT (--site=SITE | --global) [--yes]",
                  file=sys.stderr)
            return 1
        target_global = bool(kwargs.get("global"))
        site = kwargs.get("site")
        if not target_global and not site:
            print("specify --site=SITE or --global", file=sys.stderr)
            return 1
        mem = global_memory() if target_global else site_memory(site)
        matches = mem.forget(pattern, confirm=True)
        if not matches:
            print("(no matching bullets)")
            return 0
        print(f"would remove {len(matches)} line(s):")
        for ln in matches:
            print(f"  {ln}")
        if not kwargs.get("yes"):
            print("\nrun again with --yes to confirm.")
            return 0
        removed = mem.forget(pattern, confirm=False)
        print(f"removed {len(removed)} line(s).")
        return 0

    if sub == "replace":
        pattern = kwargs.get("pattern")
        replacement = kwargs.get("with")
        if not pattern or not replacement:
            print("usage: memory replace --pattern=PAT --with='new line' "
                  "(--site=SITE | --global) [--yes]", file=sys.stderr)
            return 1
        target_global = bool(kwargs.get("global"))
        site = kwargs.get("site")
        if not target_global and not site:
            print("specify --site=SITE or --global", file=sys.stderr)
            return 1
        mem = global_memory() if target_global else site_memory(site)
        matches = mem.forget(pattern, confirm=True)
        if not matches:
            print("(no matching bullets)")
            return 0
        print(f"would remove {len(matches)} line(s) and append: - {replacement}")
        for ln in matches:
            print(f"  {ln}")
        if not kwargs.get("yes"):
            print("\nrun again with --yes to confirm.")
            return 0
        mem.forget(pattern, confirm=False)
        mem.append(replacement)
        print("replaced.")
        return 0

    print(f"unknown memory subcommand: {sub}", file=sys.stderr)
    return 1


def _cmd_recover(args: list[str], *, session_id: Optional[str] = None) -> int:
    """`browserwright recover --session <id>` — ADR-0013 rule 2, the ONE
    thing an agent does when a call failed.

    Client side first: a dead daemon cannot answer an RPC, so
    `daemon_lifecycle.diagnose(confirm=True)` (two agreeing probes) runs
    here. "Down" or "stale" on the default endpoint is repaired by
    `daemon_lifecycle.ensure` (the sanctioned start/replace path);
    "something else answers on the port", "the probes disagree" and an
    explicitly configured endpoint are `needs-human` because recovery never
    signals or replaces a process it cannot prove is ours. Then the daemon runs
    the per-session ladder and reports the state reached. Exit 0 = healthy,
    4 = needs-human, 2 = usage."""
    kw = _parse_kv_args(args)
    sid = kw.get("session") or session_id
    if not sid:
        print("usage: browserwright recover --session=<id>", file=sys.stderr)
        return 2
    sid = str(sid)
    from . import daemon_lifecycle as lifecycle

    steps: list[str] = []
    verdict = lifecycle.diagnose(confirm=True)
    if verdict.healthy:
        steps.append(f"daemon: {verdict.detail}")
    elif verdict.replaceable:
        steps.append(f"daemon: {verdict.detail}; starting the installed one")
        try:
            after = lifecycle.ensure(f"recover session={sid}", wait=20.0)
        except Exception as e:  # noqa: BLE001
            return _recover_report(sid, "needs-human", steps,
                                   f"daemon could not be started: {e}")
        if not after.up:
            return _recover_report(sid, "needs-human", steps,
                                   "no daemon answered within 20s after the "
                                   "start; `browserwright-daemon logs` has "
                                   "its last words")
        steps.append("daemon: up")
    else:
        return _recover_report(sid, "needs-human", steps, verdict.detail)

    proc = lifecycle.run_verb(["recover", "--session", sid], timeout=120.0)
    if proc.missing or proc.timed_out:
        return _recover_report(sid, "needs-human", steps,
                               f"could not ask the daemon to recover: "
                               f"{proc.stderr}")
    result = proc.json()
    if result is None:
        detail = ((proc.stderr or proc.stdout).strip()[:400]
                  if proc.returncode != 0 else
                  f"unreadable recover result: {proc.stdout[:200]!r}")
        return _recover_report(
            sid, "needs-human", steps,
            detail or f"daemon recover exited {proc.returncode}")
    if proc.returncode not in (0, 4):
        return _recover_report(sid, "needs-human", steps,
                               (proc.stderr or f"daemon recover exited "
                                f"{proc.returncode}").strip()[:400])
    for st in result.get("steps") or []:
        steps.append(f"{st.get('rung')}: {st.get('detail')}")
    return _recover_report(sid, result.get("state") or "needs-human", steps,
                           result.get("reason") or "")


def _recover_report(sid: str, state: str, steps: list[str], reason: str) -> int:
    for line in steps:
        print(f"  - {line}", file=sys.stderr)
    if state == "healthy":
        print(f"session {sid}: healthy — retry your call")
        return 0
    print(f"session {sid}: {state}" + (f" — {reason}" if reason else ""))
    if state == "needs-human":
        print("  a retry will not change this; report it with the lines above "
              "(`browserwright doctor` has the full picture)", file=sys.stderr)
    return 4


def _cmd_session(args: list[str], *, session_id: Optional[str] = None) -> int:
    """``browserwright session {new|attach-active|reset|end|list|prune} ...`` (P2)."""
    from . import session_create
    from . import session_registry as reg

    if not args:
        print("usage: browserwright session {new|attach-active|reset|end|list|prune} ...", file=sys.stderr)
        return 1
    inner_session, args, err = _extract_session_arg(args)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1
    if inner_session:
        session_id = inner_session
    if not args:
        print("usage: browserwright session {new|attach-active|reset|end|list|prune} ...", file=sys.stderr)
        return 1
    sub = args[0]
    kw = _parse_kv_args(args[1:])

    if sub == "new":
        backend = kw.get("backend")
        if backend not in ("extension", "cdp"):
            if backend in ("rdp", "env"):
                # Name the replacement, not just the rejection (#38). Both are
                # names people have in scripts today, and both map onto `cdp`.
                print(session_create._unknown_backend_message(backend),
                      file=sys.stderr)
                return 1
            print("usage: browserwright session new --backend=<extension|cdp> "
                  "--name=SESSION_LABEL [--reuse] [--create | --attach=<port|url>] "
                  "[--no-human-input] [--json]",
                  file=sys.stderr)
            print("--name is a short task-specific session label. Extension sessions "
                  "use it as the Chrome tab group title; cdp sessions use it only to "
                  "label the browser session. --create launches an isolated browser "
                  "we own; --attach borrows one we don't — a local port (9222) or a "
                  "CDP URL (ws://…, or https://… for a cloud/anti-detect browser). "
                  "--no-human-input disables simulated pointer/keyboard delays for "
                  "this session only.",
                  file=sys.stderr)
            return 1
        raw_no_human = kw.get("no-human-input")
        if raw_no_human is not None and raw_no_human is not True:
            print("usage error: --no-human-input is a boolean flag and takes no value",
                  file=sys.stderr)
            return 1
        raw_json = kw.get("json")
        if raw_json is not None and raw_json is not True:
            print("usage error: --json is a boolean flag and takes no value",
                  file=sys.stderr)
            return 1
        human_input = raw_no_human is not True
        json_out = raw_json is True or kw.get("output") == "json"
        try:
            made = session_create.new(
                backend=backend, create=bool(kw.get("create")),
                attach=kw.get("attach"), name=kw.get("name"),
                reuse=bool(kw.get("reuse")),
                human_input=human_input,
            )
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 1
        sid = made.id
        if json_out:
            name_str = str(kw.get("name") or "").strip()
            print(json.dumps(
                session_create.new_session_payload(
                    made, backend=backend, name=name_str),
                sort_keys=True,
            ))
            return 0
        suffix = "" if made.human_input else " (human_input=off)"
        if made.reused:
            print(f"OK: reusing session {sid} (--reuse matched an existing "
                  f"{backend} session named {kw.get('name')!r}){suffix}",
                  file=sys.stderr)
        else:
            print(f"OK: session {sid} created{suffix}", file=sys.stderr)
        if not made.daemon.up:
            print(f"warning: the daemon is not answering yet — "
                  f"{made.daemon.detail}; `browserwright doctor` says why",
                  file=sys.stderr)
        print(sid)  # token-frugal: bare id
        return 0

    if sub == "attach-active":
        from .errors import BrowserwrightError
        from .session_ctx import resolve_session_or_env
        try:
            rec = resolve_session_or_env(session_id)
            message = session_create.attach_active(
                rec, json_out=bool(kw.get("json")))
        except (BrowserwrightError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return getattr(e, "exit_code", 1)
        print(message)
        return 0

    if sub == "end":
        from .errors import BrowserwrightError
        from .session_ctx import resolve_session_or_env
        # Accept a positional id (`session end <id>`) like `reset` does (#100).
        # Before this, a positional id fell through to the generic `no session`
        # blob and the launched browser + ledger row silently survived.
        raw_sid = args[1] if len(args) > 1 and not args[1].startswith("--") else session_id
        try:
            rec = resolve_session_or_env(raw_sid)
            message = session_create.end(rec)
        except BrowserwrightError as e:
            print(str(e), file=sys.stderr)
            return e.exit_code
        print(message)
        return 0

    if sub == "reset":
        from .errors import BrowserwrightError
        from .session_ctx import resolve_session_or_env
        raw_sid = args[1] if len(args) > 1 and not args[1].startswith("--") else session_id
        try:
            rec = resolve_session_or_env(raw_sid)
            message = session_create.reset_executor(rec)
        except BrowserwrightError as e:
            print(str(e), file=sys.stderr)
            return e.exit_code
        print(message)
        return 0

    if sub == "list":
        rows = reg.list_all()
        if kw.get("json") or kw.get("output") == "json":
            # Redacted: this dumps whole records, and a session's endpoint can
            # carry a bearer token now that it lives in the ledger (#38).
            sys.stdout.write(json.dumps(
                [reg.redacted(r) for r in rows], indent=2, default=str) + "\n")
            return 0
        if not rows:
            print("(no sessions)")
            return 0
        for r in rows:
            print(f"  {r['id']:>3}  {r['backend']:9s} {r['owner']:6s} "
                  f"{(r.get('name') or '-'):16s}")
        return 0

    if sub == "prune":
        idle = kw.get("idle", 24 * 3600)
        pruned = session_create.reap(idle_seconds=float(idle))
        print(f"pruned {len(pruned)} idle session(s).")
        return 0

    print(f"unknown session subcommand: {sub}", file=sys.stderr)
    return 1


def _fresh_screenshot_path() -> str:
    """A non-colliding /tmp png path for the userscript --verify screenshot."""
    i = 0
    while True:
        cand = Path("/tmp") / f"browserwright-shot-{os.getpid()}-{i}.png"
        if not cand.exists():
            return str(cand)
        i += 1


def _cmd_userscript(args: list[str], *, session_id: Optional[str] = None) -> int:
    if not args or args[0] in {"-h", "--help"}:
        sys.stdout.write(USERSCRIPT_HELP)
        return 0 if args else 1
    inner_session, args, err = _extract_session_arg(args)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1
    if inner_session:
        session_id = inner_session
    # ``--verify`` is a browserwright-level convenience on ``push``: after a
    # successful push, reload the live tab and screenshot it so the agent sees
    # the effect in one step instead of the manual push→reload→screenshot
    # ritual. It is NOT a daemon flag, so strip it before delegating.
    verify = "--verify" in args
    fwd = [a for a in args if a != "--verify"]

    verb = ["userscript"]
    if session_id:
        verb += ["--session", session_id]
    # The adapter forwards this process's resolved endpoint (ADR-0011), or the
    # child CLI would push/remove userscripts on whichever daemon its own
    # default resolves to. Output goes straight to this terminal.
    from . import daemon_lifecycle as lifecycle
    result = lifecycle.run_verb([*verb, *fwd], timeout=None, capture=False)
    if result.returncode != 0:
        # Push failed — don't reload/screenshot a stale state. Surface the
        # push failure so the agent fixes the script first.
        return result.returncode

    if verify and fwd and fwd[0] in ("push", "install"):
        # Push succeeded; reload the live tab (reload() waits for load) and
        # screenshot so the agent sees the effect in one step. This is a
        # convenience: if there's no drivable session/tab (e.g. run outside a
        # session), report that the push still SUCCEEDED rather than letting an
        # opaque reload error look like a push failure.
        try:
            bound = _bind_cli_session(session_id)
            if bound:
                raise RuntimeError(
                    "no drivable session bound; pass -s <id> or set BD_SESSION"
                )
            # Verification is another instruction in this session, so route
            # it through the resident executor instead of creating a second
            # Playwright connection. This preserves FIFO ordering and the
            # exact page binding used by -e and task.
            from ._executor.client import run_on_executor
            from .session import current_session

            shot = _fresh_screenshot_path()
            response = run_on_executor(
                current_session(),
                "page.reload(wait_until='load')\n"
                f"page.screenshot(path={shot!r})",
            )
            if response.error is not None or response.exit_code != 0:
                error = response.error or {
                    "type": "ExecutorError",
                    "msg": f"verify exited with code {response.exit_code}",
                }
                raise RuntimeError(
                    f"{error.get('type', 'ExecutorError')}: "
                    f"{error.get('msg', '')}"
                )
            print(shot)
        except Exception as e:
            print(f"pushed OK — --verify skipped (no drivable tab): {e}",
                  file=sys.stderr)

    return result.returncode


def _cmd_whoami(args: list[str], *, session_id: Optional[str] = None) -> int:
    """``browserwright whoami --session=ID`` — the ledger view of a session.

    Live-browser fields (group/tab count/sample URL) are filled by a daemon
    round-trip in Phase 5/6; for now we print only ledger-known fields.
    """
    from .errors import NoSession
    from .session_ctx import resolve_session_or_env

    inner_session, args, err = _extract_session_arg(args)
    if err:
        print(f"usage error: {err}", file=sys.stderr)
        return 1
    if inner_session:
        session_id = inner_session
    kw = _parse_kv_args(args)
    try:
        rec = resolve_session_or_env(session_id or kw.get("session"))
    except NoSession as e:
        print(str(e), file=sys.stderr)
        return e.exit_code
    # An allowlist, not a convenience: `workspace` is omitted deliberately
    # because it can hold a CDP endpoint with an embedded token (#38). If you
    # add a field here, run it through `reg.redacted` first.
    view = {k: rec.get(k) for k in ("id", "backend", "owner", "name")}
    sys.stdout.write(json.dumps(view, default=str) + "\n")
    return 0


HANDOFF_HELP = """Usage:
  browserwright handoff wait <id> [--timeout S]
  browserwright handoff cancel <id>

Wait for or cancel a pending user handoff directly on the daemon control
surface (never through the executor; never auto-starts a daemon).

Exit codes for `handoff wait`:
  0   handed back (prints final URL and title of the session's front tab)
  75  still pending (re-run the same command)
  4   declined by user
  3   expired or cancelled (message says which)
  1   unknown handoff id or daemon unreachable
"""


def _cmd_handoff(args: list[str]) -> int:
    """``browserwright handoff {wait|cancel} <id>`` (ADR-0018)."""
    from .primitives.handoff import (
        HandoffRpcError,
        call_handoff_cancel,
        call_handoff_wait,
    )

    if not args or args[0] in {"-h", "--help"}:
        sys.stdout.write(HANDOFF_HELP)
        return 0 if args else 1

    sub = args[0]
    rest = args[1:]

    if sub == "wait":
        if not rest or rest[0] in {"-h", "--help"}:
            print("usage: browserwright handoff wait <id> [--timeout S]", file=sys.stderr)
            return 0 if rest else 1
        hid: Optional[str] = None
        timeout_s = 100.0
        i, n = 0, len(rest)
        while i < n:
            a = rest[i]
            if a == "--timeout":
                if i + 1 >= n:
                    print("usage error: --timeout requires a value", file=sys.stderr)
                    return 1
                raw_t = rest[i + 1]
                i += 2
            elif a.startswith("--timeout="):
                raw_t = a.split("=", 1)[1]
                i += 1
            elif a.startswith("-"):
                print(f"usage error: unknown flag {a!r}", file=sys.stderr)
                return 1
            else:
                if hid is not None:
                    print(f"usage error: unexpected argument {a!r}", file=sys.stderr)
                    return 1
                hid = a
                i += 1
                continue
            try:
                timeout_s = float(raw_t)
            except ValueError:
                print(f"usage error: --timeout must be a number, got {raw_t!r}", file=sys.stderr)
                return 1
            if timeout_s <= 0 or timeout_s > 100:
                print("usage error: --timeout must be > 0 and <= 100 seconds", file=sys.stderr)
                return 1
        if not hid:
            print("usage: browserwright handoff wait <id> [--timeout S]", file=sys.stderr)
            return 1
        try:
            res = call_handoff_wait(hid, timeout_s=timeout_s)
        except HandoffRpcError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1

        state = str(res.get("state") or "")
        if state == "handed_back":
            final = res.get("final") if isinstance(res.get("final"), dict) else {}
            url = str(final.get("url") or "")
            title = str(final.get("title") or "")
            print(f"handed back: {title} ({url})" if title else f"handed back: {url}")
            return 0
        if state == "pending":
            print(
                f"handoff {hid}: still pending, run the same command again: "
                f"browserwright handoff wait {hid}"
            )
            return 75
        if state == "declined":
            print(f"handoff {hid}: declined by user")
            return 4
        if state == "expired":
            print(f"handoff {hid}: expired")
            return 3
        if state == "cancelled":
            print(f"handoff {hid}: cancelled")
            return 3
        print(f"handoff {hid}: unexpected state {state!r}", file=sys.stderr)
        return 1

    if sub == "cancel":
        if not rest or rest[0] in {"-h", "--help"}:
            print("usage: browserwright handoff cancel <id>", file=sys.stderr)
            return 0 if rest else 1
        if len(rest) != 1 or rest[0].startswith("-"):
            print("usage: browserwright handoff cancel <id>", file=sys.stderr)
            return 1
        hid = rest[0]
        try:
            res = call_handoff_cancel(hid)
        except HandoffRpcError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        state = str(res.get("state") or "cancelled")
        print(f"handoff {hid}: {state}")
        return 0

    print(f"unknown handoff subcommand: {sub!r}", file=sys.stderr)
    print(HANDOFF_HELP, file=sys.stderr)
    return 1


def _cmd_print_skill(_: list[str]) -> int:
    """D1: emit the agent-facing skill doc assembled from the running code.

    The version stamp and primitive surface are generated at runtime from
    ``browserwright.__version__`` and ``browserwright.EXPORTS`` respectively,
    so the printed instructions can never silently drift from the installed
    binary.
    """
    from . import skill_doc

    sys.stdout.write(skill_doc.render())
    return 0


def _cmd_version(args: list[str]) -> int:
    from .version import version_info

    info = version_info()
    if args and args[0] == "check":
        relay_status = _extension_relay_status()
        if relay_status:
            info["daemon_version"] = relay_status.get("daemon_version")
            info["running_extensions"] = relay_status.get("extension_details") or []
        # Issue #57 — same fix as the daemon CLI's `version check`, kept in step
        # deliberately: `daemon_version` was fetched and read by nothing, so
        # `(versions ok)` printed directly under `daemon=0.8.2 drift=minor`.
        if "--strict-daemon" in args:
            from .version import apply_strict_daemon

            apply_strict_daemon(info, info["version"])
        if "--json" in args:
            sys.stdout.write(json.dumps(info, sort_keys=True) + "\n")
        elif info["ok"]:
            print(f"browserwright {info['version']} (versions ok)")
        else:
            for issue in info["issues"]:
                print(f"{issue['code']}: {issue['message']}", file=sys.stderr)
        if "--json" not in args:
            for ext in info.get("running_extensions") or []:
                print(
                    "extension "
                    f"{ext.get('install_id') or '?'} "
                    f"version={ext.get('browserwright_version') or ext.get('version') or '?'} "
                    f"daemon={ext.get('daemon_version') or '?'} "
                    f"source={ext.get('install_source') or '?'} "
                    f"drift={ext.get('version_drift') or '?'}"
                )
        return 0 if info["ok"] else 1
    if args and args[0] == "--json":
        sys.stdout.write(json.dumps(info, sort_keys=True) + "\n")
        return 0
    print(__version__)
    return 0


def _extension_relay_status() -> dict | None:
    """``{daemon_version, extension_details}`` for `version check`.

    The daemon's version comes from the one source every lifecycle decision
    uses — the resolved endpoint's ``/__ping__`` (``daemon_lifecycle``), so
    `--daemon-url` / ``$BW_DAEMON_URL`` are honoured. The connected
    extensions come from the relay's ``/__status__``, located through
    ``Config`` (``BD_EXTENSION_PORT`` / toml / ``--config``) — and only when
    the endpoint is on this machine: the relay is machine-local (ADR-0011),
    so a remote daemon's extensions are not ours to read, and the local
    relay would describe a different daemon.
    """
    from . import daemon_lifecycle as lifecycle

    verdict = lifecycle.diagnose()
    if not verdict.up:
        return None
    out: dict = {"daemon_version": verdict.version, "extension_details": []}
    if not verdict.endpoint.is_locally_signalable:
        return out
    try:
        from .daemon.config import load
        from .daemon.relay_status import fetch_json
        from .daemon_url import cli_config_path

        cfg = load(cli_config_path=cli_config_path())
        host, port = cfg.backends.extension.resolved_host_port()
        relay = fetch_json(host, port)
    except Exception:  # noqa: BLE001 - version check must never fail on this
        relay = None
    if relay:
        out["extension_details"] = relay.get("extension_details") or []
    return out


def _split_daemon_url(argv: list[str]) -> list[str]:
    """Pull a global ``--daemon-url <url>`` out of argv and record it.

    Handled here rather than per-subcommand because it is not a command's
    argument: it says which daemon this whole invocation talks to (ADR-0011),
    and every path below — session lookup, executor, `page` — has to agree.
    Recorded process-wide in `daemon_url`, which is the single resolver.
    """
    from .daemon_url import set_cli_daemon_url

    out: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--daemon-url" and i + 1 < len(argv):
            set_cli_daemon_url(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--daemon-url="):
            set_cli_daemon_url(arg.split("=", 1)[1])
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def main(argv: Optional[list[str]] = None) -> None:
    argv = _split_daemon_url(list(sys.argv[1:] if argv is None else argv))

    # `--print-skill` is a flag (leading dash) but is a real command, not help;
    # intercept it before the help check below.
    if argv and argv[0] in {"--print-skill", "print-skill"}:
        sys.exit(_cmd_print_skill(argv[1:]))

    if not argv and not sys.stdin.isatty():
        print("usage: browserwright -s <session-id> -e 'print(snapshot())'",
              file=sys.stderr)
        sys.exit(1)

    if not argv or argv[0] in {"-h", "--help"}:
        sys.stdout.write(HELP)
        sys.exit(0 if argv else 1)

    global_session, command_argv, session_err = _split_global_session(argv)
    if session_err:
        print(f"usage error: {session_err}", file=sys.stderr)
        sys.exit(1)
    if global_session is not None:
        if command_argv and (
            command_argv[0] in {"-e", "--execute", "-f", "--code-file", "--code-stdin"}
            or command_argv[0].startswith("--execute=")
            or command_argv[0].startswith("--code-file=")
            or command_argv[0] == "--env"
            or command_argv[0].startswith("--env=")
            or command_argv[0] == "--timeout"
            or command_argv[0].startswith("--timeout=")
        ):
            sys.exit(_cmd_execute(argv))
        argv = command_argv
        if not argv:
            print("usage error: -s/--session requires a command or execute code", file=sys.stderr)
            sys.exit(1)

    cmd = argv[0]
    rest = argv[1:]

    if cmd in {"--version", "version"}:
        sys.exit(_cmd_version(rest))
    if cmd == "task":
        sys.exit(_cmd_task(rest, session_id=global_session))
    if cmd == "doctor":
        sys.exit(_cmd_doctor(rest))
    if cmd == "install":
        sys.exit(_cmd_install(rest))
    if cmd == "list-tasks":
        sys.exit(_cmd_list_tasks(rest))
    if cmd == "index":
        sys.exit(_cmd_index(rest))
    if cmd == "memory":
        sys.exit(_cmd_memory(rest))
    # Deliberately NOT under the -s branch: these browser-driving commands own
    # their own throwaway session (ADR-0006).
    if cmd == "markdown":
        sys.exit(_cmd_markdown(rest))
    if cmd == "search":
        sys.exit(_cmd_search(rest))
    if cmd == "session":
        sys.exit(_cmd_session(rest, session_id=global_session))
    if cmd == "whoami":
        sys.exit(_cmd_whoami(rest, session_id=global_session))
    if cmd == "handoff":
        sys.exit(_cmd_handoff(rest))
    if cmd == "recover":
        sys.exit(_cmd_recover(rest, session_id=global_session))
    if cmd == "userscript":
        sys.exit(_cmd_userscript(rest, session_id=global_session))
    if cmd == "mcp":
        from .mcp import run_stdio_server

        sys.exit(run_stdio_server(rest))

    print(f"unknown command: {cmd!r}", file=sys.stderr)
    print(HELP, file=sys.stderr)
    sys.exit(1)
