"""Ordering of the job-preview panel's scrollable body.

The panel is built in the browser, so there's no rendered markup to assert on here (and the
snapshot goldens only cover server-rendered HTML). What IS worth pinning is the one layout
decision that isn't self-evident from reading the template: which block comes first.
"""
import app

# Everything from the single innerHTML write up to the code that wires its controls.
_BLOCK_START = "bodyEl.innerHTML ="
_BLOCK_END = "// Wire the description-override control"


def _preview_body_block() -> str:
    env = app.app.jinja_env
    src = env.loader.get_source(env, "base.html")[0]
    start = src.index(_BLOCK_START)
    return src[start:src.index(_BLOCK_END, start)]


def test_description_is_built_before_notes_and_attachments():
    """The description must lead the preview body, or it starts below the fold.

    `#jobPreviewBody` is the only scrolling element in the offcanvas column; the meta bar, the
    viability factor breakdown and every override editor above it are non-shrinking flex
    siblings, so the body gets whatever height is left over. Once that stack grew past roughly
    two thirds of the panel, notes + attachments alone filled the remainder and the description
    — the thing the panel exists to show — was only reachable by scrolling a small region.
    """
    block = _preview_body_block()
    desc = block.index('id="jobDescriptionText"')
    notes = block.index('id="jobNotes"')
    attach = block.index('id="jobAttachList"')
    assert desc < notes, "the description must be built before the notes box"
    assert desc < attach, "the description must be built before the attachments list"


def test_preview_body_is_a_single_statement_ending_after_attachments():
    """Guards the concatenation itself: one `=`, one terminating `;`.

    The blocks are chained with `+`, so reordering them means moving the bare leading literal
    and the trailing semicolon too. Getting that wrong is a syntax error that takes the whole
    script block — not just the panel — down, and nothing else in the suite would notice.
    """
    block = _preview_body_block()
    assert block.count("bodyEl.innerHTML") == 1
    # Comment lines are skipped: prose in them legitimately contains semicolons.
    code = [l for l in block.splitlines() if not l.strip().startswith("//")]
    terminators = [l.strip() for l in code if l.rstrip().endswith("';")]
    assert terminators == ["+ '</div></div>';"], (
        f"expected exactly one statement terminator, on the attachments block; got {terminators}")
    assert block.index('id="jobDescriptionText"') < block.index("+ '</div></div>';")
