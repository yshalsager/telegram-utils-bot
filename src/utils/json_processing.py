from collections.abc import Callable
from datetime import timedelta
from typing import Any

import meteorjson
from humanize import naturalsize, precisedelta

json_options = (
    meteorjson.OPT_INDENT_2
    | meteorjson.OPT_SORT_KEYS
    | meteorjson.OPT_NAIVE_UTC
    | meteorjson.OPT_OMIT_MICROSECONDS
)
processors: dict[str, Callable[[Any], Any]] = {
    'size': naturalsize,
    'duration': lambda x: precisedelta(timedelta(seconds=float(x))),
}


def process_dict(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: processors.get(k, process_dict)(v)
            for k, v in obj.items()
            if not isinstance(v, bytes)
        }
    if isinstance(obj, list):
        return [process_dict(item) for item in obj if not isinstance(item, bytes)]
    if isinstance(obj, bytes):
        return '<bytes>'
    return obj
