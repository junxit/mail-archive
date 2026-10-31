"""The databases' schema migrations, shipped as SQL files (docs/decisions.md, D8).

Each schema has a directory of numbered files, ``NNNN_description.sql``, with a ``-- Up`` and a
``-- Down`` section, which :mod:`mail_archive.core.db` reads and applies:

- ``cache/``: the header cache, ``cache.db``.
"""
