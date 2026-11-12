"""Dependency-free detection of retired submission hooks."""


def command_index(arguments: list[str]) -> int:
    index = 0
    while index < len(arguments):
        value = arguments[index]
        if value in ("--store", "--config"):
            index += 2
        elif value.startswith(("--store=", "--config=")):
            index += 1
        else:
            break
    return index


def retired_hook(arguments: list[str]) -> bool:
    index = command_index(arguments)
    return index < len(arguments) and arguments[index] in ("hook", "native-hook")
