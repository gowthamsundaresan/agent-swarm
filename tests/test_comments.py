import ast
import io
import re
import subprocess
import sys
import tokenize
import unittest
from pathlib import Path

from pygments.lexers import get_lexer_by_name
from pygments.token import Comment

ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = {
    "py": "python",
    "pyi": "python",
    "sh": "bash",
    "bash": "bash",
    "zsh": "bash",
    "yaml": "yaml",
    "yml": "yaml",
    "toml": "toml",
    "lock": "toml",
    "json": "json",
    "html": "html",
    "svg": "xml",
    "xml": "xml",
    "css": "css",
    "js": "javascript",
    "mjs": "javascript",
    "ts": "typescript",
    "md": "markdown",
    "dockerfile": "docker",
    "cu": "cuda",
    "cuh": "cuda",
    "c": "c",
    "h": "c",
    "cpp": "cpp",
    "rs": "rust",
    "go": "go",
    "service": "lines",
    "gitignore": "lines",
    "pre-commit": "bash",
}


def comments(language, text):
    if language == "python":
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT and not (
                token.start == (1, 0) and token.string.startswith("#!/")
            ):
                yield token.start[0]
        for node in ast.walk(ast.parse(text)):
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                yield node.lineno
    elif language == "markdown":
        for marker in re.finditer(r"<!--", text):
            yield text.count("\n", 0, marker.start()) + 1
        for fence in re.finditer(
            r"^`{3}([\w-]+)[ \t]*\n(.*?)^`{3}[ \t]*$", text, re.M | re.S
        ):
            lang = LANGUAGES.get(fence[1])
            if lang and lang != "markdown":
                offset = text.count("\n", 0, fence.start(2))
                yield from (n + offset for n in comments(lang, fence[2]))
    elif language == "lines":
        for n, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith(("#", ";")):
                yield n
    else:
        lexer = get_lexer_by_name(language)
        for pos, kind, value in lexer.get_tokens_unprocessed(text + "\n"):
            if kind not in Comment or kind in Comment.Preproc:
                continue
            if pos == 0 and kind == Comment.Hashbang and value.startswith("#!/"):
                continue
            yield text.count("\n", 0, pos) + 1


def violations(staged=False):
    names = (
        subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
        .decode()
        .split("\0")
    )
    for name in filter(None, names):
        path = ROOT / name
        language = LANGUAGES.get(name.rsplit("/", 1)[-1].rsplit(".", 1)[-1].lower())
        if not language or (not staged and not path.is_file()):
            continue
        text = (
            subprocess.check_output(["git", "show", ":" + name], cwd=ROOT).decode()
            if staged
            else path.read_text()
        )
        try:
            for n in sorted(set(comments(language, text))):
                yield f"{name}:{n}: remove the comment or standalone documentation string"
        except (SyntaxError, tokenize.TokenError) as error:
            yield f"{name}: {error}"


class CommentPolicy(unittest.TestCase):
    def test_repository(self):
        if not (ROOT / ".git").exists():
            self.skipTest("Source archive has no Git index")
        self.assertEqual(list(violations()), [])

    def test_markers_in_data_are_allowed(self):
        for language, text in [
            ("python", 'msg = "# one"\nq = 4 // 2'),
            ("bash", '#!/bin/sh\necho "# two"'),
            ("javascript", 'fetch("https://example.com/")'),
            ("css", "#main { color: #fff }"),
            ("markdown", "# Heading\n\n[Link](#heading)"),
        ]:
            with self.subTest(language=language):
                self.assertEqual(list(comments(language, text)), [])

    def test_comments_are_rejected(self):
        for language, text in [
            ("python", "value = 1  # note"),
            ("python", '"""note"""'),
            ("bash", "echo ok # note"),
            ("javascript", "x = 1 // note"),
            ("css", "/* note */"),
            ("yaml", "key: value # note"),
            ("toml", "key = 1 # note"),
            ("html", "<!-- note -->"),
            ("markdown", "```sh\n# note\n```"),
            ("docker", "# note\nFROM scratch"),
        ]:
            with self.subTest(language=language):
                self.assertTrue(list(comments(language, text)))


if __name__ == "__main__":
    errors = list(violations("--staged" in sys.argv))
    if errors:
        sys.exit("\n".join(errors))
