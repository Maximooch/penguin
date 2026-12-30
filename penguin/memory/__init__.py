"""
Enhanced Memory System for Penguin

This package provides a flexible, interchangeable memory provider architecture
that supports multiple backends while maintaining a consistent interface.

Key Features:
- Multiple provider options (SQLite, File, FAISS, ChromaDB)
- Automatic provider detection and selection
- Comprehensive search capabilities
- Backup and restore functionality
- Migration utilities for legacy data
- Health monitoring and diagnostics

Quick Start:
    from penguin.memory import create_memory_provider
    
    config = {'provider': 'auto', 'storage_path': './memory_db'}
    provider = create_memory_provider(config)
    await provider.initialize()
    
    memory_id = await provider.add_memory("Hello, world!")
    results = await provider.search_memory("hello")
"""

# Core provider system
from .providers.base import MemoryProvider, MemoryProviderError, MemoryTool
from .providers.factory import MemoryProviderFactory, create_memory_provider

# Individual providers (graceful imports)
try:
    from .providers.sqlite_provider import SQLiteMemoryProvider
except ImportError:
    SQLiteMemoryProvider = None

try:
    from .providers.file_provider import FileMemoryProvider
except ImportError:
    FileMemoryProvider = None

try:
    from .providers.faiss_provider import FAISSMemoryProvider
except ImportError:
    FAISSMemoryProvider = None

# Migration utilities
from .migration import MemoryMigration, migrate_memory_system

# Legacy compatibility - maintain existing interfaces
from .summary_notes import SummaryNotes
from .declarative_memory import DeclarativeMemory

# Defer Chroma provider import to avoid heavy dependencies at import-time
# It will be imported lazily by factory or when explicitly needed.
ChromaProvider = None

# Legacy provider interface for backward compatibility
try:
    from .provider import MemoryProvider as LegacyMemoryProvider
    from .provider import MemoryTool as LegacyMemoryTool
except ImportError:
    LegacyMemoryProvider = None
    LegacyMemoryTool = None

# AFTER the existing imports at the top of the file but before other code runs - inject workspace-aware default path
from pathlib import Path
from penguin.config import WORKSPACE_PATH  # Provides the resolved workspace directory

# Workspace-aware default location for all memory provider data. This keeps the project
# repository clean and ensures memory data lives alongside the rest of the runtime
# workspace artefacts (conversations/, logs/, etc.)
DEFAULT_STORAGE_PATH = Path(WORKSPACE_PATH) / "memory_db"

__all__ = [
    # New provider system
    'MemoryProvider',
    'MemoryProviderError',
    'MemoryTool',
    'MemoryProviderFactory',
    'create_memory_provider',
    'create_memory_system',
    
    # Individual providers
    'SQLiteMemoryProvider',
    'FileMemoryProvider', 
    'FAISSMemoryProvider',
    
    # Migration
    'MemoryMigration',
    'migrate_memory_system',
    
    # Legacy compatibility
    'SummaryNotes',
    'DeclarativeMemory',
    'ChromaProvider',
    'LegacyMemoryProvider',
    'LegacyMemoryTool',
]


def get_memory_system_info():
    """Get information about the memory system."""
    return {
        'available_providers': MemoryProviderFactory.get_available_providers(),
        'provider_info': MemoryProviderFactory.get_provider_info(),
        'health_status': MemoryProviderFactory.health_check_all_providers(),
        'version': '2.0.0',
        'features': [
            'Multiple provider backends',
            'Automatic provider selection',
            'Full-text search',
            'Metadata filtering',
            'Backup and restore',
            'Health monitoring',
            'Migration utilities'
        ]
    }


# Convenience function for quick setup
async def create_memory_system(config=None):
    """
    Create and initialize a memory system with sensible defaults.
    
    Args:
        config: Optional provider settings. Omission uses local SQLite full text.
        
    Returns:
        Initialized MemoryTool instance ready for use
    """
    from penguin.config_memory import memory_settings

    settings = memory_settings(
        {"memory": {} if config is None else config}, workspace=Path(WORKSPACE_PATH)
    )
    if not settings["enabled"]:
        raise MemoryProviderError("Memory is disabled")
    provider = create_memory_provider(settings)
    await provider.initialize()
    
    return MemoryTool(provider)
