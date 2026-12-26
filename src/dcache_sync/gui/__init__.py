"""A tray icon and window around :class:`dcache_sync.watch.Watcher`.

* ``app.py``: the ``dcache-sync-gui`` command, starting and quitting.
* ``folder.py``: runs a Watcher in a thread, for one folder.
* ``window.py``, ``tray.py``, ``notify.py``: what you see.
* ``activity.py``, ``settings.py``, ``log.py``: the other tabs.
* ``add.py``, ``browse.py``, ``login.py``, ``deletes.py``: dialogs, and parts of them.
* ``desktop.py``: the item in the menu, and starting at login.
* ``jobs.py``: work that takes a while, apart from syncing.
* ``texts.py``, ``icons.py``: how a status is shown.

Texts are in English, and can be translated with Qt's own tools: they all go
through ``texts.tr()``.
"""
