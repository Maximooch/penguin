"""Preview a proposed workflow without starting a model or creating a project.

Run from the checkout with ``uv run misc/dream_integration_example.py``.
"""

from penguin.project.specification_preview import preview_markdown

__all__ = ["main"]

_PLAN = """# Spec: Local book catalog

## Requirements
- [ ] Index the sample titles
- [ ] Add a title search

## Acceptance Criteria
- [ ] Unknown titles return an empty result
- [ ] Search preserves punctuation
"""


def main() -> None:
    """Show the parsed proposal for human review before execution."""
    proposal = preview_markdown(_PLAN)
    print(proposal.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
