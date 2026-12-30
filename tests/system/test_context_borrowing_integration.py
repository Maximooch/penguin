"""Context loans belong to the active conversation manager's budget."""

from pathlib import Path

from penguin.system.conversation_manager import ConversationManager
from penguin.system.state import MessageCategory


def test_active_window_lends_only_available_dialog_tokens(tmp_path: Path) -> None:
    manager = ConversationManager(workspace_path=tmp_path, auto_save_interval=0)
    try:
        window = manager.get_current_context_window()
        assert window is not None
        context = window.get_budget(MessageCategory.CONTEXT)
        dialog = window.get_budget(MessageCategory.DIALOG)
        original = context.max_category_tokens
        window.update_usage(MessageCategory.CONTEXT, original + 80)
        window.update_usage(MessageCategory.DIALOG, dialog.max_category_tokens - 100)
        assert window.auto_rebalance_budgets() == {"DIALOG -> CONTEXT": 50}
        assert manager.get_current_context_window() is window
        assert context.max_category_tokens == original + 50
        assert window.get_available_tokens(MessageCategory.DIALOG) == 50
        assert window.get_available_tokens(MessageCategory.CONTEXT) == 0
        assert window.is_over_budget(MessageCategory.CONTEXT)
    finally:
        manager.close()
