# Instructions for coding agents

dcache-sync keeps a local folder and a dCache folder in sync, both ways. It is built on
ADA ([dcache-pyclient](https://github.com/sara-nl/dcache-pyclient)). Never losing a file matters more than speed or elegant code.

Read these parts of [README.md](README.md) before changing how syncing works: "How it
works", "Safety", "Known limitations", and "Checked on a real dCache".

Also read "dCache notes" in the
[AGENTS.md of Ada](https://github.com/sara-nl/dcache-pyclient/blob/main/AGENTS.md), or in
`../dcache-pyclient` if you have a clone there: they apply here too. The rest of that
document, such as the way of working with branches, is only for Ada.

## Working together

* Show the changes and wait for an OK before every commit, also small ones. That OK is only
  for those changes. Pushing needs an OK too.
* Propose the next version number with the changes. It is only in
  `src/dcache_sync/__init__.py`. Small additions and fixes are a patch step (0.2.0 → 0.2.1);
  keep minor steps for substantial features.
* Say honestly what was tested, how, and what was not.
* Don't change dcache-pyclient from here. Work around a problem, and add it to "Wishes for
  Ada" in the README.

## Commands

Set up the environment as in "Development" in the README. Then, before you show changes:

```
.venv/bin/pytest -q
.venv/bin/flake8 --max-line-length 100 src tests
```

The tests need no network and no display. The whole suite takes less than a minute.

## Where things are

| Files in `src/dcache_sync/` | What they do |
|---|---|
| `planner.py` | Decides what should happen: a pure three-way comparison, no I/O |
| `executor.py` | Carries out the plan, and checks again just before each change |
| `sync.py` | One round: scan, plan, check the limits, execute |
| `watch.py` | Keeps syncing: events, rounds, outages, pausing |
| `remote.py`, `localfs.py` | The two sides; `Remote` is the interface, `AdaRemote` uses Ada |
| `movers.py` | Fewer transfers at a time while dCache has a queue |
| `state.py` | What both sides agreed on after the last sync (SQLite) |
| `errors.py`, `outage.py` | What an error means, and waiting until dCache is back |
| `status.py` | What a user interface can show |
| `cli.py`, `gui/` | The commands, and the window with the tray icon (Qt, PySide6) |

`tests/fake_remote.py` is an in-memory stand-in for dCache.

## Rules for the code

* **Never lose data.** Don't overwrite or delete something that changed since the scan.
  Verify checksums. If one side can't be read, that never means "everything was deleted".
  When in doubt, keep both versions.
* **dCache is a busy system** with queues and limits. Any request or transfer may hang, fail,
  or be carried out although the answer got lost. Give each a time limit, only try again
  where that is safe, and don't let one hold up the rest.
* **A file in dCache can't be changed**, only replaced. A new upload has a new PNFS ID.
* **Never cause staging.** Leave files alone that are only on tape.
* **Be sparing with requests.** A folder tree can have 10,000 folders, and listing each is a
  request.
* **Don't block the window.** Work that takes time belongs in another thread (`gui/jobs.py`).
  Only the main thread touches widgets.
* Only use private parts of Ada or httpx if there is no other way, and list it in "Wishes for
  Ada". Keep working, with less, if they are missing.
* Python 3.9 must still work. Linux comes first; don't needlessly break macOS or Windows.
* Write new behaviour together with tests; for a bug, a test that fails without the fix.

## Texts

* Code, comments, commit messages and texts for the user are in English: short, plain words.
* Texts in the window go through `tr()` in `gui/texts.py`, so that they can be translated.
* Comments say why, not what.
* Commit messages: a short first line that starts with a verb ("Restore files from the
  trash"), then why if that isn't obvious.
* Update the README with the change, including the number of tests under "Development".
* This repository is public. Don't put names of production systems, accounts, personal
  details, tokens or macaroons in code, tests, documentation or commit messages.

## Testing on a real dCache

* Only on a test server, and only if the user has said which one and with which login. Never
  print passwords, tokens or macaroons.
* Make your own folder with a recognisable, unique name. Remove it afterwards, also when the
  test fails. Leave everything else alone, also in the user's own synced folders.
* Try a script on a small scale first. Don't put more load on the server than dcache-sync
  itself does.
* Add what you learned to "Checked on a real dCache" in the README.
