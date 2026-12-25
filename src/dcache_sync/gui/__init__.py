"""A tray icon and window around :class:`dcache_sync.watch.Watcher`.

* ``app.py``: the ``dcache-sync-gui`` command, starting and quitting.
* ``folder.py``: runs a Watcher in a thread, for one folder.
* ``window.py``, ``tray.py``: what you see.
* ``texts.py``, ``icons.py``: how a status is shown.

Texts are in English, and can be translated with Qt's own tools: they all go
through ``texts.tr()``.
"""
