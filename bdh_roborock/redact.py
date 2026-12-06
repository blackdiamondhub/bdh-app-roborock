"""Keep Roborock secrets out of every log line.

python-roborock logs the account email on a failed login, request params
(which can hold codes) at DEBUG, and local keys while connecting. A filter on
a *logger* does not see records that child loggers propagate to the root
handlers, so redaction happens in two places:

* a record factory, which scrubs every record when it is created, whichever
  logger made it and whatever handler later formats it;
* a filter on every root handler, for handlers installed before or after
  us that format exceptions (tracebacks are text the factory never saw).

:func:`install` runs from ``AppConfig.ready()``, before the app first touches
python-roborock. Values to hide are registered with :func:`remember`.
"""

import logging
import re
import threading

MASK = "[redacted]"
_MIN_LEN = 4  # never register short strings: masking "1" would mangle logs

_lock = threading.Lock()
_values: set[str] = set()
_pattern: re.Pattern | None = None
_installed = False

# Shapes that are secret whatever their value: email addresses, six-digit codes
# after "code", bearer/hawk tokens and key=value pairs with a secret-ish key.
_SHAPES = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?i:(?<=code[\"':= ])\s*\d{4,8})"
    r"|(?i:(?:bearer|hawk)\s+[A-Za-z0-9._~+/=-]{8,})"
    r"|(?i:(?<=[\"' ])(?:token|rriot|local_?key|password|secret|h|s|k)[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9._~+/=-]{6,}"
)


def remember(*values):
    """Hide these strings (tokens, keys, ids, emails) in every later log line."""
    global _pattern
    added = False
    with _lock:
        for value in values:
            if value is None:
                continue
            text = str(value)
            if len(text) >= _MIN_LEN and text not in _values:
                _values.add(text)
                added = True
        if added:
            ordered = sorted(_values, key=len, reverse=True)
            _pattern = re.compile("|".join(re.escape(v) for v in ordered))


def forget_all():
    """Drop every remembered value (tests, and after an account is unlinked)."""
    global _pattern
    with _lock:
        _values.clear()
        _pattern = None


def scrub(text):
    """``text`` with every remembered value and secret shape masked."""
    if not isinstance(text, str) or not text:
        return text
    pattern = _pattern
    if pattern is not None:
        text = pattern.sub(MASK, text)
    return _SHAPES.sub(MASK, text)


def _scrub_record(record):
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - a broken format string must not leak args
        message = f"{record.msg!s} (unformattable arguments)"
    record.msg = scrub(message)
    record.args = None
    if record.exc_info and record.exc_info[1] is not None:
        # Format now, scrubbed, so no handler formats the raw traceback later.
        formatter = logging.Formatter()
        record.exc_text = scrub(formatter.formatException(record.exc_info))
        record.exc_info = None
    elif record.exc_text:
        record.exc_text = scrub(record.exc_text)
    if record.stack_info:
        record.stack_info = scrub(record.stack_info)
    return record


class RedactingFilter(logging.Filter):
    """Scrub a record before a handler formats it. Never drops records."""

    def filter(self, record):
        _scrub_record(record)
        return True


_FILTER = RedactingFilter()


def _attach(handler):
    if _FILTER not in handler.filters:
        handler.addFilter(_FILTER)


def install():
    """Install the record factory and root-handler filters (idempotent)."""
    global _installed
    with _lock:
        if not _installed:
            previous = logging.getLogRecordFactory()

            def factory(*args, **kwargs):
                return _scrub_record(previous(*args, **kwargs))

            factory.bdh_roborock = True
            logging.setLogRecordFactory(factory)
            _installed = True
    for handler in logging.getLogger().handlers:
        _attach(handler)
    # The library's own chatter is not useful on a hub; warnings still show.
    for name in ("roborock", "aiohttp", "aiomqtt", "paho", "vacuum_map_parser_base",
                 "vacuum_map_parser_roborock"):
        logger = logging.getLogger(name)
        if logger.level == logging.NOTSET or logger.level < logging.WARNING:
            logger.setLevel(logging.WARNING)
