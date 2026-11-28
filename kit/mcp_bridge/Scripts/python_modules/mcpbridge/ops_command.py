# python
"""Command execution and commandservice introspection.

The introspection ops here are the single most important defence against
hallucinated Modo commands: the model can verify a command name and its exact
argument list at runtime instead of relying on training data, where Modo's API
is thinly represented compared with Blender's bpy.
"""

import re

from .errors import OpError
from .undo import UndoBracket

_command_cache = {}
_name_cache = None
_name_cache_time = 0.0
# Minimum seconds between refreshes of the command list triggered by a name
# that is missing from it, so repeated unknown names cost one query, not many.
_REFRESH_INTERVAL = 5.0


def suppress_dialogs(command):
    """Prefix a command so Modo reports failures instead of opening a dialog.

    This matters more here than in a normal script. A modal dialog blocks
    Modo's main thread, which is the same thread the bridge runs jobs on: the
    bridge stops answering entirely and only a human clicking OK in Modo can
    release it. An error return is strictly better than a hung bridge.

    '!!' is the convention used throughout the reference kits.

    Everything is prefixed, service queries included. Leaving those out was a
    mistake: asking the command service for an attribute it does not have
    raises "ScriptQuery: Unknown attribute" as a modal dialog, and since the
    attribute names below are not all documented, probing them is exactly what
    the bridge does. See safe_query for the retry that keeps this safe.
    """
    stripped = command.lstrip()
    if stripped.startswith("!"):
        return command
    return "!!" + stripped


# Attributes that turned out not to exist on this Modo build. Probing one
# raises a dialog, so each is only ever tried once per session.
_unsupported = set()


# --------------------------------------------------------------------------
# Crash guard
#
# Verified on Modo 17.1 (reported 2026-10-07, reproduced twice): a per-command
# commandservice query for a name Modo does not know --
#
#   query commandservice command.username ? {no.such.command}
#
# -- does not fail with an error. It crashes Modo outright. No '!!' prefix and
# no try/except can catch that, so the only defence is never to send such a
# query: every per-command query is checked against the verified command list
# ('query commandservice commands ?', which is safe) before Modo sees it.
#
# The check sits in three places: safe_query (the bridge's own lookups),
# dialog_free's patched lx.eval (anything code sent through modo_run_python or
# modo_run_command evaluates), and op_run_command (for a precise error).
# --------------------------------------------------------------------------

_PER_COMMAND_QUERY = re.compile(
    r"^[\s!+]*query\s+commandservice\s+(command\.\w+)\s*\?\s*(.*?)\s*$",
    re.IGNORECASE | re.DOTALL)


class CrashGuardError(RuntimeError):
    """A query was refused because it would crash Modo."""


def per_command_target(command):
    """Command name targeted by a per-command commandservice query, else None."""
    match = _PER_COMMAND_QUERY.match(str(command))
    if not match:
        return None
    target = match.group(2).strip()
    if target.startswith("{") and target.endswith("}"):
        target = target[1:-1]
    return target.strip().strip("\"'").strip()


def crash_guard_message(command):
    """Why `command` must not reach Modo, or None if it is safe to run."""
    target = per_command_target(command)
    if target is None:
        return None
    if target and _command_exists(target):
        return None
    if not _all_command_names():
        return ("Refused %r: Modo's command list is unavailable, so the name "
                "cannot be verified, and on Modo 17.1 a commandservice query "
                "for an unknown command name crashes Modo." % command)
    similar = _similar_names(target, limit=5) if target else []
    return ("Refused %r: %r is not a command, and on Modo 17.1 a "
            "commandservice query for an unknown command name crashes Modo. "
            "%sCheck names with modo_find_commands or 'query commandservice "
            "commands ?' first (that list query is safe)."
            % (command, target,
               ("Similar commands: %s. " % ", ".join(similar)) if similar else ""))


def check_crash_query(command):
    message = crash_guard_message(command)
    if message:
        raise CrashGuardError(message)


def safe_query(query, multi=False):
    """Run a commandservice query without risking a modal dialog.

    Tries the dialog-suppressed form first and falls back to the plain form if
    the prefix itself is rejected, so introspection still works even if '!!'
    turns out to interfere with query parsing on some build.

    Returns None when the attribute does not exist, and remembers that so the
    same dead attribute is not probed again.
    """
    import lx
    attribute = _attribute_of(query)
    if attribute and attribute in _unsupported:
        return None
    if crash_guard_message(query):
        return None

    runner = getattr(lx, "evalN", lx.eval) if multi else lx.eval
    try:
        return runner(suppress_dialogs(query))
    except Exception as first:
        if "unknown attribute" in str(first).lower():
            if attribute:
                _unsupported.add(attribute)
            return None
        try:
            return runner(query)
        except Exception as second:
            if attribute and "unknown attribute" in str(second).lower():
                _unsupported.add(attribute)
            return None


def _attribute_of(query):
    parts = query.split()
    return parts[2] if len(parts) > 2 else None


def unsupported_attributes():
    return sorted(_unsupported)


_DELETE_COMMANDS = ("item.delete", "delete.item")


def _command_name(command):
    stripped = str(command).lstrip("!+ ").strip()
    return stripped.split()[0] if stripped else ""


class dialog_free(object):
    """Patch lx.eval/evalN so EVERY command run in this scope is dialog-free.

    Wrapping only the bridge's own calls was not enough. Code sent through
    modo_run_python calls lx.eval itself, and those calls were raising modal
    dialogs -- which block Modo's main thread and with it the bridge. Injecting
    a wrapper into the execution namespace would not help either, since the
    code usually does its own `import lx` and would get the real module back.

    Patching the module attribute is the only approach that covers all of it.
    Safe here because bridge jobs are serialised on the main thread: nothing
    else is executing Python while this is in effect, and it is always
    restored.
    """

    def __enter__(self):
        import lx
        self._lx = lx
        self._eval = lx.eval
        self._evalN = getattr(lx, "evalN", None)

        self._eval1 = getattr(lx, "eval1", None)
        # Deleting items and then closing the scene within one script run
        # crashes Modo 17.1 (use after free, reproduced without the bridge,
        # 2026-10-18). One bridge operation is one script run, so a close
        # after a delete in the same operation is refused.
        self.deleted = False
        state = self

        def check(command):
            check_crash_query(command)
            name = _command_name(command)
            if name in _DELETE_COMMANDS:
                state.deleted = True
            elif name == "scene.close" and state.deleted:
                raise CrashGuardError(
                    "Refused 'scene.close': items were deleted earlier in this "
                    "same call, and deleting then closing the scene in one "
                    "script run crashes Modo 17.1. Close the scene in a "
                    "separate call.")

        def guarded_eval(command, *args, **kwargs):
            check(command)
            return self._eval(suppress_dialogs(command), *args, **kwargs)

        lx.eval = guarded_eval
        if self._evalN is not None:
            def guarded_evalN(command, *args, **kwargs):
                check(command)
                return self._evalN(suppress_dialogs(command), *args, **kwargs)
            lx.evalN = guarded_evalN
        if self._eval1 is not None:
            def guarded_eval1(command, *args, **kwargs):
                check(command)
                return self._eval1(suppress_dialogs(command), *args, **kwargs)
            lx.eval1 = guarded_eval1
        return self

    def __exit__(self, exc_type, exc_value, tb):
        self._lx.eval = self._eval
        if self._evalN is not None:
            self._lx.evalN = self._evalN
        if self._eval1 is not None:
            self._lx.eval1 = self._eval1
        return False


def arg_names(command_name):
    """Argument names of a command, or [] if it has none / is unknown.

    Unknown names are never queried (see the crash guard): they return [].
    """
    if not _command_exists(command_name):
        return []
    names = safe_query("query commandservice command.argNames ? {%s}"
                       % command_name, multi=True)
    if not names:
        return []
    if isinstance(names, str):
        return [names]
    return [str(n) for n in names]


def op_run_command(payload):
    import lx
    command = (payload.get("command") or "").strip()
    if not command:
        raise OpError("ValueError", "no command given",
                      hint="Pass a full Modo command string, e.g. "
                           "'item.create mesh'.")

    refused = crash_guard_message(command)
    if refused:
        raise OpError("CrashGuard", refused,
                      hint="Not sent to Modo. Use modo_get_command_info for "
                           "command details; it only queries verified names.")

    is_query = command.endswith("?") or " ?" in command
    with UndoBracket(enabled=not is_query) as bracket:
        try:
            result = lx.eval(suppress_dialogs(command))
        except Exception as exc:
            message = str(exc) or repr(exc)
            raise OpError(type(exc).__name__, message,
                          hint=_command_hint(command, message))

    out = {"command": command, "result": _jsonable(result)}
    if not is_query:
        out["undo_grouped"] = bracket.grouped
    return out


def _command_hint(command, message):
    """Turn a failed command into a concrete next step."""
    name = command.lstrip("!").split()[0] if command.split() else command
    if not _command_exists(name) and _is_tool(name):
        return ("%r is a modelling tool, not a command. Use: tool.set %s on, "
                "tool.setAttr %s <attribute> <value>, tool.doApply, tool.set %s "
                "off. modo_get_command_info('%s') lists its attributes."
                % (name, name, name, name, name))
    if not _command_exists(name):
        similar = _similar_names(name, limit=5)
        lead = ("Command %r does not exist. Similar: %s. Verify with "
                "modo_get_command_info before retrying. " % (name, ", ".join(similar))
                if similar else
                "Command %r does not exist. Search with modo_find_commands, "
                "then confirm with modo_get_command_info. " % name)
        return lead + TOOL_HINT
    return ("Command %r exists, so the arguments or the current selection "
            "state are likely wrong. Check modo_get_command_info('%s') and "
            "modo_get_selection." % (name, name))


def _jsonable(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return str(value)


# --------------------------------------------------------------------------
# commandservice introspection
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# commandservice introspection
#
# Attribute names verified live on Modo 17.1. The first version guessed
# 'command.name ? all' and 'cmd.arg*'; none of those exist, every query failed,
# safe_query swallowed the failures, and both lookup tools silently reported
# every command -- item.create included -- as unknown. The correct forms:
#
#   query commandservice commands ?                     -> all command names
#   query commandservice command.<attr> ? {name}        -> per-command values
#
# Per-argument attributes are plural and return one list for ALL arguments in
# a single query (command.argNames, command.argTypeNames, command.argFlags ...)
# instead of one query per argument.
# --------------------------------------------------------------------------

# Modelling tools (poly.bevel, prim.cube, xfrm.transform ...) are NOT commands
# and never appear in the command list -- verified on 17.1, where poly.bevel is
# absent while tool.set/tool.attr/tool.doApply exist. A name that is not a
# command may well be a tool, so every "unknown command" hint says how tools
# are driven.
TOOL_HINT = (
    "If this is a modelling tool rather than a command (bevel, extrude, "
    "primitives, transforms ...), tools are not in the command list. Drive "
    "them with: tool.set <tool> on, tool.reset <tool>, tool.setAttr <tool> "
    "<attribute> <value>, tool.doApply, tool.set <tool> off.")

# lx.symbol.fCMDARG_* values (verified): what command.argFlags is made of.
_ARG_OPTIONAL = 1
_ARG_QUERY = 2
_ARG_READONLY = 4
_ARG_VARIABLE = 8
_ARG_HIDDEN = 64


def _all_command_names():
    """Every command name known to Modo, cached for the session."""
    global _name_cache, _name_cache_time
    import time
    if _name_cache:
        return _name_cache
    names = safe_query("query commandservice commands ?", multi=True) or []
    if isinstance(names, str):
        names = [names]
    names = sorted(str(n) for n in names)
    # Only cache a real answer, so one failed query does not blind the tools
    # for the rest of the session.
    if names:
        _name_cache = names
        _name_cache_time = time.time()
    return names


def _command_exists(name):
    """True only for a name in Modo's verified command list.

    This used to return True when the list was unavailable, leaving the
    per-command queries to decide. On Modo 17.1 that is not safe: a
    per-command query for an unknown name crashes Modo, so an unverifiable
    name counts as unknown. A name missing from a cached list triggers one
    refresh, in case a kit registered commands after the list was read.
    """
    global _name_cache
    import time
    if not name:
        return False
    names = _all_command_names()
    if name in set(names):
        return True
    if _name_cache and time.time() - _name_cache_time > _REFRESH_INTERVAL:
        _name_cache = None
        return name in set(_all_command_names())
    return False


def _similar_names(name, limit=10):
    """Plausible intended commands for a name that does not exist.

    Two kinds of mistake are covered. Misspellings ('poly.bevle') are caught
    by edit distance. The other is a swapped name: models tend to write
    '<subject>.<verb>' where Modo uses '<verb>.<subject>' -- the hang on
    2026-10-03 13:27 involved 'time.set', which does not exist, where
    'select.time' was meant. Edit distance cannot see that, so commands whose
    segments reuse the query's words are offered first.
    """
    import difflib
    names = _all_command_names()
    if not names:
        return []
    words = [w for w in name.lower().replace("!", "").split(".") if w]

    swapped = []
    if len(words) > 1:
        # The subject reappears as the target's final segment; rank those by
        # how close their other segments are to the misplaced verb
        # ('set' ~ 'select' beats 'set' ~ 'anim').
        scored = []
        for n in names:
            parts = n.lower().split(".")
            if len(parts) > 1 and parts[-1] == words[0]:
                score = max(difflib.SequenceMatcher(None, words[-1], part).ratio()
                            for part in parts[:-1])
                scored.append((-score, n))
        swapped = [n for _, n in sorted(scored)]

    # A truncated name ('item.del') is the strongest signal of all.
    lowered = name.lower().lstrip("!")
    prefix = [n for n in names if n.lower().startswith(lowered)]
    close = difflib.get_close_matches(name, names, n=limit, cutoff=0.6)
    stem = words[-1] if words else ""
    loose = [n for n in names if stem and stem in n.lower()]

    ordered = []
    for n in prefix + swapped + close + loose:
        if n not in ordered and n.lower() != name.lower():
            ordered.append(n)
    return ordered[:limit]


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _first(value):
    values = _as_list(value)
    return values[0] if values else None


def describe_command(name, query=None):
    """Full description of one command, or None if Modo does not know it.

    Kept free of module state apart from the query function so the exact same
    logic can be exercised against a live Modo during diagnosis.
    """
    if query is None:
        if not _command_exists(name):
            return None
        query = safe_query

    def attr(attribute):
        return query("query commandservice %s ? {%s}" % (attribute, name),
                     multi=True)

    usernames = attr("command.username")
    if usernames is None:
        return None

    info = {
        "name": name,
        "username": _first(usernames),
        "description": _first(attr("command.desc")) or None,
        "tooltip": _first(attr("command.tooltip")) or None,
        "example": _first(attr("command.example")) or None,
        "arguments": [],
    }

    arg_list = [str(n) for n in _as_list(attr("command.argNames"))]
    columns = {
        "username": _as_list(attr("command.argUsernames")),
        "type_name": _as_list(attr("command.argTypeNames")),
        "description": _as_list(attr("command.argDescs")),
        "example": _as_list(attr("command.argExamples")),
    }
    flags = _as_list(attr("command.argFlags"))

    for index, arg_name in enumerate(arg_list):
        arg = {"name": arg_name, "index": index}
        for key, values in columns.items():
            if index < len(values) and values[index] not in (None, ""):
                arg[key] = values[index]
        if index < len(flags):
            try:
                bits = int(flags[index])
            except (TypeError, ValueError):
                bits = None
            if bits is not None:
                arg["optional"] = bool(bits & _ARG_OPTIONAL)
                arg["query"] = bool(bits & _ARG_QUERY)
                arg["variable"] = bool(bits & _ARG_VARIABLE)
                if bits & _ARG_READONLY:
                    arg["readonly"] = True
                if bits & _ARG_HIDDEN:
                    arg["hidden"] = True
        info["arguments"].append(arg)
    return info


# --------------------------------------------------------------------------
# Tool introspection
#
# Modelling tools are servers of the 'tool' interface, not commands, so the
# command service cannot see them. Verified on 17.1: the Host service lists
# all of them (325), and spawning one exposes its attributes with types and
# defaults through lx.object.Attributes. Only the tool actually asked about is
# spawned -- never all 325 -- and the result is cached for the session.
# --------------------------------------------------------------------------

_tool_cache = None
_tool_info_cache = {}


def _tool_names():
    global _tool_cache
    if _tool_cache:
        return _tool_cache
    import lx
    names = []
    try:
        host = lx.service.Host()
        interface = lx.symbol.u_TOOL
        for index in range(host.NumServers(interface)):
            try:
                names.append(str(host.ServerByIndex(interface, index).Name()))
            except Exception:
                continue
    except Exception:
        return []
    if names:
        _tool_cache = sorted(names)
    return names


def _is_tool(name):
    return name in set(_tool_names())


def _attribute_default(attrs, index):
    import lx
    try:
        value_type = attrs.Type(index)
        if value_type == lx.symbol.i_TYPE_INTEGER:
            return attrs.GetInt(index)
        if value_type == lx.symbol.i_TYPE_FLOAT:
            return attrs.GetFlt(index)
        if value_type == lx.symbol.i_TYPE_STRING:
            return attrs.GetString(index)
    except Exception:
        pass
    return None


def describe_tool(name):
    """Attributes of one modelling tool, or None if it is not a tool."""
    if name in _tool_info_cache:
        return _tool_info_cache[name]
    if not _is_tool(name):
        return None
    import lx
    info = {"name": name, "kind": "tool", "attributes": [],
            "usage": [
                "tool.set %s on" % name,
                "tool.reset %s" % name,
                "tool.setAttr %s <attribute> <value>" % name,
                "tool.doApply",
                "tool.set %s off" % name,
            ],
            "note": ("A modelling tool, not a command: it cannot be run as "
                     "'%s ...'. Distances are in metres. Most tools act on "
                     "the current selection and selection mode. Use "
                     "tool.setAttr: on 17.1 tool.attr can read back "
                     "correctly while the tool ignores it. Read the mesh only "
                     "after 'tool.set ... off' -- reads while the tool is "
                     "active are wrong." % name)}
    try:
        factory = lx.service.Host().LookupServer(lx.symbol.u_TOOL, name, 0)
        try:
            username = factory.UserName()
            if username and username != name:
                info["username"] = username
        except Exception:
            pass
        attrs = lx.object.Attributes(factory.Spawn())
        for index in range(attrs.Count()):
            entry = {"name": attrs.Name(index)}
            try:
                entry["type_name"] = attrs.TypeName(index)
            except Exception:
                pass
            default = _attribute_default(attrs, index)
            if default is not None:
                entry["default"] = default
            info["attributes"].append(entry)
    except Exception as exc:
        info["attributes_error"] = "%s: %s" % (type(exc).__name__, exc)
    _tool_info_cache[name] = info
    return info


def op_command_info(payload):
    name = (payload.get("command") or "").strip()
    if not name:
        raise OpError("ValueError", "no command given")
    name = name.lstrip("!").split()[0]

    if name in _command_cache:
        return _command_cache[name]

    if not _all_command_names() and not _is_tool(name):
        raise OpError(
            "IntrospectionUnavailable",
            "Modo did not return its command list, so %r cannot be verified"
            % name,
            hint="Per-command queries are only sent for verified names (an "
                 "unknown name crashes Modo 17.1). Try again; if it persists "
                 "run 'query commandservice commands ?' via modo_run_command.")

    info = describe_command(name) if _command_exists(name) else None
    if info is None:
        # Not a command -- but very often a modelling tool the model reached
        # for as if it were one (poly.bevel). Answer with the tool instead.
        info = describe_tool(name)
        if info is not None:
            return info
    if info is None:
        similar = _similar_names(name)
        raise OpError(
            "UnknownCommand", "no such command: %s" % name,
            hint=(("Similar commands: %s. " % ", ".join(similar)) if similar
                  else "Use modo_find_commands to search by keyword. ")
                 + TOOL_HINT)

    _command_cache[name] = info
    return info


def op_find_commands(payload):
    query = (payload.get("query") or "").strip().lower()
    limit = payload.get("limit", 25)
    if not query:
        raise OpError("ValueError", "no query given")

    names = _all_command_names()
    if not names:
        raise OpError(
            "IntrospectionUnavailable",
            "Modo did not return its command list",
            hint="Run 'query commandservice commands ?' via modo_run_command "
                 "to see the raw error.")

    exact = [n for n in names if n.lower() == query]
    prefix = [n for n in names if n.lower().startswith(query) and n not in exact]
    contains = [n for n in names
                if query in n.lower() and n not in exact and n not in prefix]
    ordered = exact + prefix + contains
    if not ordered:
        ordered = _similar_names(query, limit=limit)

    results = []
    known = set(names)
    for name in ordered[:limit]:
        entry = {"name": name}
        if name not in known:
            continue
        username = _first(safe_query(
            "query commandservice command.username ? {%s}" % name, multi=True))
        if username:
            entry["username"] = username
        results.append(entry)

    tools = [t for t in _tool_names() if query in t.lower()]
    out = {"query": query, "total_matches": len(ordered), "results": results}
    if tools:
        out["tools"] = tools[:limit]
        out["tools_note"] = ("These are modelling tools, not commands: use "
                             "tool.set <tool> on / tool.setAttr / tool.doApply. "
                             "modo_get_command_info('<tool>') lists attributes.")
    return out
