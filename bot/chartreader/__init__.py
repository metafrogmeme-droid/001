"""ChartReader beta: a chart picture in; a pattern name, a confidence and one
line of reason out. Experimental, hidden, and off unless ``CHARTREADER_BETA``
is set (``docs/chartreader-beta.md``).

It reads and answers. It places nothing, creates or changes no signal, order
or alert, and writes no file: the per-user limits live in memory and the
picture is gone when the request ends. Nothing here imports the engine, the
executor, the risk gate or the config; ``tests/test_chartreader_places_nothing.py``
holds that.

    settings   the six environment variables
    limits     per-user requests per day and the gap between two
    image      jpg, png or webp, at most 5 MB, metadata stripped
    client     the HTTP contract with the inference backend
    reader     one read from picture to reply, and the reply's wording
    gateway    the website's door (POST /gateway/chartreader/predict)

The Telegram door is ``bot/skills/chartreader_commands.py``.
"""
