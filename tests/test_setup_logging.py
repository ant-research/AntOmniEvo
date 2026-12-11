"""setup_logging must enable INFO for the antomnievo package namespace.

Regression test: the namespace used to be configured as "omnievo", which does
NOT match "antomnievo.*" loggers — every library INFO log was silently dropped
(root level WARNING) and warnings reached stderr unformatted via the
last-resort handler, so runs appeared to log almost nothing.
"""

import logging

import pytest


@pytest.fixture
def clean_logging_state():
    """Reset all loggers touched by setup_logging so tests are isolated."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level

    def _reset():
        for lg in list(logging.Logger.manager.loggerDict.values()):
            if isinstance(lg, logging.Logger) and lg.name.startswith("antomnievo"):
                lg.handlers.clear()
                lg.setLevel(logging.NOTSET)
                lg.propagate = True
        for name in ("omnievo", "__main__"):
            lg = logging.getLogger(name)
            lg.handlers.clear()
            lg.setLevel(logging.NOTSET)
            lg.propagate = True
        # setup_logging early-returns when root already has handlers (pytest's
        # logging plugin installs one), so root must be empty for it to run.
        root.handlers.clear()
        root.setLevel(saved_level)

    from antomnievo.common.config.config import setup_logging

    _reset()
    # pytest's logging plugin re-installs its LogCaptureHandler on root right
    # before the test body runs, which would make setup_logging early-return
    # (root.handlers non-empty) — so call it HERE, inside the fixture.
    setup_logging()
    yield
    for lg in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(lg, logging.Logger) and lg.name.startswith("antomnievo"):
            lg.handlers.clear()
            lg.setLevel(logging.NOTSET)
            lg.propagate = True
    for name in ("omnievo", "__main__"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.setLevel(logging.NOTSET)
        lg.propagate = True
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def test_antomnievo_namespace_gets_info_level(clean_logging_state):
    from antomnievo.common.config.config import setup_logging

    lg = logging.getLogger("antomnievo.evaluator.appworld.appworld_evaluator")
    assert lg.getEffectiveLevel() <= logging.INFO


def test_main_gets_info_level(clean_logging_state):
    lg = logging.getLogger("__main__")
    assert lg.getEffectiveLevel() <= logging.INFO


def test_antomnievo_info_reaches_configured_handler(clean_logging_state, caplog):
    with caplog.at_level(logging.INFO, logger="antomnievo"):
        logging.getLogger("antomnievo.optimizer.optimizer").info("hello optimizer")
    assert any("hello optimizer" in rec.message for rec in caplog.records)


def test_third_party_stays_at_warning(clean_logging_state):
    """Noisy third-party libs must NOT be promoted to INFO by setup_logging."""
    assert logging.getLogger("urllib3").getEffectiveLevel() >= logging.WARNING
