"""Общие помощники тестов CLI."""


def walk_parsers(parser, path=()):
    """Все (путь команды, парсер) дерева argparse."""
    yield path, parser
    for action in parser._actions:
        if isinstance(getattr(action, "choices", None), dict):
            for name, sub in action.choices.items():
                yield from walk_parsers(sub, (*path, name))
