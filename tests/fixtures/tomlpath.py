"""A filesystem path as a TOML string, for tests that hand-write a config.

`f'db_path = "{tmp_path}"'` works on macOS and breaks on Windows, where the path is
`C:\\Users\\…` and `\\U` is an escape in a TOML basic string — the file then fails to parse,
which takes down every test that loads it. The app never has this problem because it writes
values through `config.encode_toml_value`; tests should too, so they test what the app does.
"""
import config


def toml_path(p) -> str:
    """`p` as TOML source text, quotes included."""
    return config.encode_toml_value(str(p))
