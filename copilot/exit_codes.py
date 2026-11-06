"""Exit codes the app and its supervisor agree on (no heavy imports: the supervisor loads this)."""

# The cards panel's close button: the app quit cleanly on purpose and the supervisor should exit too (the
# same end state as Ctrl+Alt+Shift+Q), so Back + Forward can't bring it back. Python errors exit 1 and
# native crashes 0xC0000000 and up, so neither can be mistaken for it.
CLOSE_EXIT_CODE = 77
