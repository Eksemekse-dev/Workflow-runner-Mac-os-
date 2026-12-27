"""Podzbiór wyrażeń GitHub Actions: ${{ ... }} oraz warunki if:."""
import json, re

EXPRESSION = re.compile(r"\$\{\{((?:'[^']*'|[^'}]|\}(?!\}))*)\}\}")
TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>-?\d+(?:\.\d+)?)|(?P<op>&&|\|\||==|!=|<=|>=|[!<>().,\[\]])|(?P<name>[A-Za-z_][\w-]*))")
STATUS_FUNCTIONS = ("success", "failure", "always", "cancelled")

def to_text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)

def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return float("nan")

def _equal(a, b):
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    if type(a) is type(b):
        return a == b
    return _number(a) == _number(b)

def evaluate(source, context, failed=False):
    tokens, position = [], 0
    source = source.strip()
    while position < len(source):
        match = TOKEN.match(source, position)
        if not match:
            raise ValueError(f"Nieobsługiwane wyrażenie: {source}")
        tokens.append((match.lastgroup, match[match.lastgroup]))
        position = match.end()

    def peek():
        return tokens[0][1] if tokens and tokens[0][0] == "op" else None

    def take(expected=None):
        if not tokens or (expected and tokens[0][1] != expected):
            raise ValueError(f"Błąd w wyrażeniu: {source}")
        return tokens.pop(0)

    def either():
        value = both()
        while peek() == "||":
            take()
            other = both()
            value = value or other
        return value

    def both():
        value = comparison()
        while peek() == "&&":
            take()
            other = comparison()
            value = value and other
        return value

    def comparison():
        value = unary()
        while peek() in ("==", "!=", "<", ">", "<=", ">="):
            op = take()[1]
            other = unary()
            if op in ("==", "!="):
                value = _equal(value, other) == (op == "==")
            else:
                a, b = _number(value), _number(other)
                value = {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
        return value

    def unary():
        if peek() == "!":
            take()
            return not unary()
        value = primary()
        while peek() in (".", "["):
            if take()[1] == ".":
                key = take()[1]
            else:
                key = either()
                take("]")
            if isinstance(value, dict):
                value = value.get(key)
            elif isinstance(value, list) and isinstance(key, float) and 0 <= key < len(value):
                value = value[int(key)]
            else:
                value = None
        return value

    def primary():
        kind, text = take()
        if kind == "str":
            return text[1:-1].replace("''", "'")
        if kind == "num":
            return float(text)
        if text == "(":
            value = either()
            take(")")
            return value
        if kind != "name":
            raise ValueError(f"Błąd w wyrażeniu: {source}")
        if peek() == "(":
            take()
            args = []
            while peek() != ")":
                args.append(either())
                if peek() == ",":
                    take()
            take(")")
            return call(text, args)
        if text in ("true", "false"):
            return text == "true"
        if text == "null":
            return None
        return context.get(text)

    def call(name, args):
        low = name.lower()
        if low == "success":
            return not failed
        if low == "failure":
            return failed
        if low == "always":
            return True
        if low == "cancelled":
            return False
        if low == "fromjson":
            return json.loads(to_text(args[0]))
        if low == "tojson":
            return json.dumps(args[0])
        if low == "contains":
            if isinstance(args[0], list):
                return any(_equal(x, args[1]) for x in args[0])
            return to_text(args[1]).lower() in to_text(args[0]).lower()
        if low == "startswith":
            return to_text(args[0]).lower().startswith(to_text(args[1]).lower())
        if low == "endswith":
            return to_text(args[0]).lower().endswith(to_text(args[1]).lower())
        if low == "format":
            return re.sub(r"\{(\d+)\}", lambda m: to_text(args[1 + int(m[1])]), to_text(args[0]))
        if low == "join":
            items = args[0] if isinstance(args[0], list) else [args[0]]
            return (to_text(args[1]) if len(args) > 1 else ",").join(map(to_text, items))
        raise ValueError(f"Nieobsługiwana funkcja {name}() w wyrażeniu.")

    result = either()
    if tokens:
        raise ValueError(f"Błąd w wyrażeniu: {source}")
    return result

def interpolate(text, context):
    return EXPRESSION.sub(lambda m: to_text(evaluate(m[1], context)), str(text))

def condition(source, context, failed):
    """Wynik if:. Bez funkcji statusu krok rusza tylko, gdy nic wcześniej nie padło."""
    text = "" if source is None else to_text(source).strip()
    whole = EXPRESSION.fullmatch(text)
    if whole:
        text = whole[1].strip()
    if not text:
        return not failed
    if failed and not re.search(r"\b(%s)\s*\(" % "|".join(STATUS_FUNCTIONS), text):
        return False
    return bool(evaluate(text, context, failed))
