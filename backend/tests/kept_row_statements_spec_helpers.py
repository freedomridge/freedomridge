"""The guard of the kept rows (piece g60, part g60b): every statement of the product that writes dataset_field_stats is
on a list somebody looked at, so that the next writer of a field's kept list is seen before it says a list is complete
that is not.

`check(root, looked_at)` reads the source under `root` and answers what is wrong, one line each: a statement that is not
on the list, with its file and line; a listed one that is gone; an entry that does not say what was looked at.

A statement is found by its text (INSERT INTO, UPDATE or DELETE FROM the table), in the strings of the Python files and
in the SQL files. A table's name put in at run time counts where it can be this table's: it has this name as one of its
parts, or the file holds the name by itself, or takes it from a file that does (a list of tables that are swept).

It is NAMED by where it stands, never by its line: the file and the function (or the name a module gives the text), the
kind, and which one of its kind it is there, in the order of the source. A line that moves changes nothing. A function
of the SQL files is one place, whichever files hold a copy of it (the schema, the functions made from it, a migration).
"""

import ast
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

TABLE = 'dataset_field_stats'
KINDS = ('INSERT', 'UPDATE', 'DELETE')
# Where the product's source is, and which files there. The tests are not the product; the scripts that publish the
# repository are not in every copy of it, and write no database.
PRODUCT = {'backend': ('.py', '.sql'), 'python': ('.py',), 'scripts': ('.py',)}
NOT_LOOKED_IN = re.compile(r'(^|/)(tests|node_modules|\.venv[^/]*)/|^scripts/publish')

_PART = r'"?(?:\w|\{[^{}]*\}|%\(\w+\)s|%s|%(?:\d+\$)?I)+"?'
_WRITE = re.compile(
    rf'(?<!FOR\s)(?<!KEY\s)(?<!DO\s)\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:ONLY\s+)?(?:{_PART}\.)?({_PART})',
    re.IGNORECASE,
)
_AT_RUN_TIME = re.compile(r'\{[^{}]*\}|%\(\w+\)s|%s|%(?:\d+\$)?I')


@dataclass(frozen=True)
class LookedAt:
    """One statement somebody looked at. `leaves`: for an INSERT, what it leaves in values_complete and in the mark of a
    row nobody has counted. `field_stays`: for a DELETE, whether the field stays; if it does, `why` a delete is right
    there (the next row is a first row, counted behind the gate)."""

    where: str
    kind: str
    writer: str
    leaves: str = ''
    field_stays: Optional[bool] = None
    why: str = ''
    nth: int = 1


@dataclass
class Statement:
    where: str
    kind: str
    nth: int
    places: list[str] = field(default_factory=list)  # file:line

    def __str__(self) -> str:
        return f'{self.kind}{f" #{self.nth}" if self.nth > 1 else ""} in {self.where}'


@dataclass
class _Text:
    """One string of a file, a value put in at run time standing as {}."""

    where: str
    text: str
    first: int  # its first line in the file
    source: list[str]  # its lines there: as many as the text has, or a string made of several


def _name(node: ast.AST) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ''


class _Strings(ast.NodeVisitor):
    """Every string a Python file makes, whole: joined and formatted ones too. Not its docstrings."""

    def __init__(self, source: str):
        self.lines = source.splitlines()
        self.scope: list[str] = []
        self.found: list[_Text] = []
        self.constants: dict[str, str] = {}
        self.uses: set[str] = set()  # names imported from elsewhere, and attributes
        self.carriers: set[str] = set()  # the module's names whose value holds the table's name by itself
        tree = ast.parse(source)
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, 'target', None)]
            names = [target.id for target in targets if isinstance(target, ast.Name)]
            value = getattr(node, 'value', None)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                self.constants.update(dict.fromkeys(names, value.value))
            if value is not None and any(_by_itself(part) for part in ast.walk(value)):
                self.carriers.update(names)
        self.holds_the_name = any(_by_itself(node) for node in ast.walk(tree))
        self.visit(tree)

    def _inside(self, node: ast.AST, name: str) -> None:
        self.scope.append(name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._inside(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._inside(node, node.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._inside(node, node.name)

    def _assigned(self, node: ast.AST, name: str) -> None:
        """A text a module gives a name stands under that name."""
        if self.scope or not name:
            self.generic_visit(node)
        else:
            self._inside(node, name)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._assigned(node, _name(node.targets[0]))

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._assigned(node, _name(node.target))

    def visit_Expr(self, node: ast.Expr) -> None:
        if not isinstance(node.value, ast.Constant):
            self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.uses.update(alias.name for alias in node.names)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.uses.add(node.attr)
        self.generic_visit(node)

    def _made(self, node: ast.AST) -> Optional[str]:
        """The string this expression makes, or None where it makes none that can be read here."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return ''.join(self._made(part) or '' for part in node.values)
        if isinstance(node, ast.FormattedValue):
            return self.constants.get(_name(node.value), '{}')
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self._made(node.left), self._made(node.right)
            if left is None and right is None:
                return None
            return ''.join(
                made if made is not None else self.constants.get(_name(part), '{}')
                for made, part in ((left, node.left), (right, node.right))
            )
        return None

    def visit(self, node: ast.AST) -> None:
        made = self._made(node) if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)) else None
        if made is None:
            super().visit(node)
            return
        assert isinstance(node, ast.expr)
        source = self.lines[node.lineno - 1 : node.end_lineno]
        self.found.append(_Text('.'.join(self.scope) or '<module>', made, node.lineno, source))
        self._put_in(node)

    def _put_in(self, node: ast.AST) -> None:
        """What a string is given from outside may hold strings of its own."""
        if isinstance(node, ast.FormattedValue):
            self.visit(node.value)
        elif isinstance(node, ast.JoinedStr):
            for part in node.values:
                self._put_in(part)
        elif isinstance(node, ast.BinOp):
            for side in (node.left, node.right):
                if self._made(side) is None:
                    self.visit(side)
                else:
                    self._put_in(side)


def _by_itself(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.split('.')[-1] == TABLE


def _writes(text: _Text, holds_the_name: bool) -> Iterator[tuple[str, int]]:
    """(kind, line) of each statement in the text that writes the table, or can."""
    seen: Counter = Counter()
    for write in _WRITE.finditer(text.text):
        kind, table = write.group(1).split()[0].upper(), write.group(2).strip('"')
        seen[kind] += 1
        parts = _AT_RUN_TIME.split(table)
        if len(parts) > 1 and not any(parts):
            if not holds_the_name:
                continue
        elif not re.fullmatch(r'\w*'.join(map(re.escape, parts)), TABLE):
            continue
        if text.text.count('\n') + 1 == len(text.source):
            yield kind, text.first + text.text.count('\n', 0, write.start())
        else:  # made of several strings: the line that begins the statement
            begins = re.compile(rf'\b{kind}\b', re.IGNORECASE)
            lines = [number for number, line in enumerate(text.source, text.first) if begins.search(line)]
            yield kind, lines[min(seen[kind], len(lines)) - 1] if lines else text.first


_FUNCTION = re.compile(
    r'CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+(?:\w+\.)?(\w+).*?(\$\w*\$).*?\2',
    re.IGNORECASE | re.DOTALL,
)


def _blank(text: str) -> str:
    return re.sub(r'[^\n]', ' ', text)


def _sql_texts(source: str) -> Iterator[tuple[_Text, bool]]:
    """Each function of a SQL file, then the rest of it, with whether the text holds the table's name by itself.
    Comments are blanked out, their lines kept."""
    source = re.sub(r'--[^\n]*|/\*.*?\*/', lambda comment: _blank(comment.group()), source, flags=re.DOTALL)
    rest = source
    for made in _FUNCTION.finditer(source):
        body, first = made.group(), source.count('\n', 0, made.start()) + 1
        rest = rest[: made.start()] + _blank(body) + rest[made.end() :]
        yield _Text(f'sql::{made.group(1)}', body, first, body.split('\n')), f"'{TABLE}'" in body
    yield _Text('', rest, 1, rest.split('\n')), f"'{TABLE}'" in rest


def statements(root: Path) -> list[Statement]:
    """Every statement of the product under `root` that writes the table, or can."""
    files = [
        path
        for folder, kinds in PRODUCT.items()
        for path in sorted((root / folder).rglob('*'))
        if path.suffix in kinds and not NOT_LOOKED_IN.search(path.relative_to(root).as_posix())
    ]
    found: dict[tuple[str, str, int], Statement] = {}

    def add(file: str, texts: list[tuple[_Text, bool]]) -> None:
        nth: Counter = Counter()
        for text, holds in texts:
            where = text.where if text.where.startswith('sql::') else f'{file}::{text.where}'.removesuffix('::')
            for kind, line in _writes(text, holds):
                nth[where, kind] += 1
                key = (where, kind, nth[where, kind])
                found.setdefault(key, Statement(*key)).places.append(f'{file}:{line}')

    python = {path: _Strings(path.read_text()) for path in files if path.suffix == '.py'}
    carriers = {name for strings in python.values() for name in strings.carriers}
    for path in files:
        file = path.relative_to(root).as_posix()
        if path in python:
            strings = python[path]
            holds = strings.holds_the_name or bool(strings.uses & carriers)
            add(file, [(text, holds) for text in strings.found])
        else:
            add(file, list(_sql_texts(path.read_text())))
    return sorted(found.values(), key=lambda one: (KINDS.index(one.kind), one.where, one.nth))


def check(root: Path, looked_at: list[LookedAt]) -> list[str]:
    """What is wrong between the source under `root` and the list; empty where nothing is."""
    found = {(one.where, one.kind, one.nth): one for one in statements(root)}
    listed = {(one.where, one.kind, one.nth): one for one in looked_at}
    problems = [
        f"{', '.join(one.places)}: {one} writes {TABLE} and is not on the looked-at list"
        for key, one in found.items()
        if key not in listed
    ]
    for key, entry in listed.items():
        named = Statement(*key)
        if key not in found:
            problems.append(f'{named} is on the looked-at list and gone from the source')
        if entry.kind == 'INSERT' and not entry.leaves:
            problems.append(f'{named}: the list does not say what it leaves in values_complete and in the mark')
        if entry.kind == 'DELETE' and entry.field_stays is None:
            problems.append(f'{named}: the list does not say whether the field stays')
        if entry.kind == 'DELETE' and entry.field_stays and not entry.why:
            problems.append(f'{named}: the field stays, and the list does not say why a delete is right')
    if len(listed) != len(looked_at):
        problems.append('a statement is on the looked-at list twice')
    return problems
