"""The TUI's other screens: the keys screen (``?``), and the reader's: its links, its source and
saving an attachment (#8). Later tickets add settings, add-account, Explorer, bulk operations and
compose (docs/PLAN.md §6).

A screen that asks before something leaves the app, a link opening or a file being written,
ignores ``Enter`` for :data:`CONFIRM_DELAY` seconds after it appears, so that a key typed ahead,
before what it shows could be read, never says yes.
"""

#: How long a confirmation ignores Enter once it appears, in seconds.
CONFIRM_DELAY = 0.4
