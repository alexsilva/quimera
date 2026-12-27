import logging

import quimera.app as app_module
import quimera.app.config as app_config
from quimera.app.config import logger
from quimera.app.core import QuimeraApp
from quimera.app.handlers import PromptAwareStderrHandler


def test_quimera_app_public_api_surface_is_stable():
    """Verifica que quimera app public api surface is stable."""
    assert app_module.__all__ == ["logger", "PromptAwareStderrHandler"]
    assert tuple(app_module.__all__) == ("logger", "PromptAwareStderrHandler")
    assert app_module.logger.name == "quimera.staging"
    assert app_module.PromptAwareStderrHandler.__name__ == "PromptAwareStderrHandler"
    assert QuimeraApp.__name__ == "QuimeraApp"
    assert not hasattr(app_module, "QuimeraApp")
    assert app_module.logger is logger
    assert app_module.PromptAwareStderrHandler is PromptAwareStderrHandler
    assert hasattr(app_module, "logger")
    assert hasattr(app_module, "PromptAwareStderrHandler")


def test_runtime_mcp_logger_uses_file_handler_only():
    """MCP server deve ir para arquivo, sem vazar ruído para o chat."""
    mcp_logger = logging.getLogger("quimera.runtime.mcp.server")

    assert app_config.handler not in mcp_logger.handlers
    assert any(
        isinstance(handler, logging.FileHandler) for handler in mcp_logger.handlers
    )
    assert mcp_logger.propagate is False
    assert mcp_logger.level == app_config.numeric_level
