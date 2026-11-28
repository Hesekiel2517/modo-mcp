# Bug report draft for Foundry: crash at quit after PySide touched a widget

## Summary

On macOS, Modo 17.1 aborts while quitting ("Modo quit unexpectedly") as soon
as any Python code has accessed one of Modo's own widgets through PySide6.
The crash happens in `exit()`, after scenes and settings are saved, so no
work is lost, but users see the macOS crash dialog on nearly every quit and
have done so for years.

## Environment

- Modo 17.1v1 (build 251515), macOS 27.0.1, Apple Silicon
- Python 3.10.10 and PySide6 6.3.1 as shipped with Modo

## Steps to reproduce

1. Start Modo. Quit with Cmd+Q: no crash.
2. Start Modo. In the Python console (or any script) run:

   ```python
   from PySide6 import QtWidgets
   QtWidgets.QApplication.instance().allWidgets()
   ```

3. Quit with Cmd+Q.

## Observed

Modo aborts after saving its settings. Main thread:

```
abort
std::terminate
QVariant::~QVariant()
QObjectPrivate::~QObjectPrivate()
QWidgetPrivate::~QWidgetPrivate()
QObject::~QObject()
QWidget::~QWidget()
__cxa_finalize_ranges
exit
Modo17.1v1
```

After step 2 every wrapped widget carries the dynamic property
`_PySideInvalidatePtr` (`widget.dynamicPropertyNames()`). Its QVariant holds
a PySide object whose destructor calls into Python. Modo destroys these
widgets as static objects in `exit()`, after the Python interpreter has
finished, and the destructor terminates the process.

## Expected

Modo quits cleanly whatever scripts did with its widgets.

## Workaround

Removing the property while Python still runs prevents the crash (verified
three times in a row against a crash in the same session without it):

```python
for w in QtWidgets.QApplication.instance().allWidgets():
    w.setProperty("_PySideInvalidatePtr", None)
```

The MCP Bridge kit runs this from an `lxifc.SessionListener`
(`sesl_LastWindowClosed`, `sesl_ShuttingDown`) and from `atexit`. A fix in
Modo could destroy its widgets before finalizing Python, or clear PySide's
wrappers (for example via `shiboken6`) as part of Python shutdown.

## Impact

Any kit that parents a dialog to Modo's main window, looks up a panel, or
inspects the UI through PySide triggers it, so most users with third-party
kits see the crash dialog on every quit. Crash reports at quit drown out
real crashes in support cases.
