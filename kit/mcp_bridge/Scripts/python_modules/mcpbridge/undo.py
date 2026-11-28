# python
"""Undo bracketing: one tool call == one undo step.

Rationale (spec section 7.2): a single run_python call may fire twenty
commands. Without a bracket the user needs twenty Ctrl+Z presses and has to
guess where the model's action began. "One LLM action = one undo" is the only
behaviour a user can reasonably predict.

DISABLED BY DEFAULT -- and it stays that way until the correct commands for a
given Modo build are known.

The original version probed candidate command pairs by firing them blind. No
misbehaviour was ever actually observed -- an early report of vanishing
geometry turned out to be a scene switch, not a rollback. The reason for not
guessing is structural rather than empirical: if an open command succeeds and
its matching close does not, an undo group stays open and everything recorded
into it can be discarded at the next rollback. Firing unverified commands that
could do that is not a reasonable default, however unlikely.

So: no probing, no guessing. Grouping is off unless someone passes a pair that
has been checked on their build -- which takes one call now that command
introspection works:

    modo_get_command_info("app.undoGroupOpen")

If it resolves, enable grouping with it:

    mcpBridge.start undoOpen:"app.undoGroupOpen" undoClose:"app.undoGroupClose"

With grouping off, each Modo command keeps its own native undo behaviour --
several Ctrl+Z presses to reverse one tool call, which is merely inconvenient.
Every mutating response reports "undo_grouped": false so the state is never
assumed.
"""

# Set only via configure(); never guessed.
_commands = None


def configure(open_command, close_command):
    """Enable grouping with a command pair known to work on this build."""
    global _commands
    if open_command and close_command:
        _commands = (open_command, close_command)
    else:
        _commands = None
    return _commands


def available():
    return _commands is not None


def describe():
    return {"undo_grouping": bool(_commands),
            "open": _commands[0] if _commands else None,
            "close": _commands[1] if _commands else None}


class UndoBracket(object):
    """Context manager. Never raises on its own -- undo grouping is a nicety,
    not a reason to fail the user's actual operation.
    """

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.grouped = False

    def __enter__(self):
        if not self.enabled or not available():
            return self
        import lx
        try:
            lx.eval(_commands[0])
            self.grouped = True
        except Exception:
            # Failing to open is fine; failing to close would not be, which is
            # why nothing is opened unless the pair was configured explicitly.
            self.grouped = False
        return self

    def __exit__(self, exc_type, exc_value, tb):
        if self.grouped:
            import lx
            try:
                lx.eval(_commands[1])
            except Exception:
                # An open group that cannot be closed is the dangerous state:
                # say so loudly rather than let it silently swallow later work.
                try:
                    lx.out("mcp_bridge: WARNING failed to close undo group "
                           "with %r -- run 'mcpBridge.start' without undoOpen/"
                           "undoClose to disable grouping." % (_commands[1],))
                except Exception:
                    pass
        return False  # never swallow the operation's own exception
