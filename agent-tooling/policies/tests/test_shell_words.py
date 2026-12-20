"""Tests for shell_words, the command splitter of the shape-matching policies."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
from shell_words import commands  # noqa: E402


def words(text):
    return [c.words for c in commands(text)]


class ShellWords(unittest.TestCase):
    def test_neighbouring_operators_do_not_glue(self):
        self.assertEqual(words("(true);rm x"), [["true"], ["rm", "x"]])
        self.assertEqual(words("echo $(date);rm x"), [["date"], ["echo", "$(date)"], ["rm", "x"]])
        self.assertEqual(words("a&&(b)||c"), [["a"], ["b"], ["c"]])
        self.assertEqual(words("x=$((1+2));rm x"), [["x=$((1+2))"], ["rm", "x"]])

    def test_quoted_and_escaped_operators_are_words(self):
        self.assertEqual(words(r"find . \( -name 'a' -o -name b \) -exec ls {} \;"),
                         [["find", ".", "(", "-name", "a", "-o", "-name", "b", ")", "-exec", "ls", "{}", ";"]])
        self.assertEqual(words("awk -F ';' x | grep '>'"), [["awk", "-F", ";", "x"], ["grep", ">"]])

    def test_the_rest_of_the_command_after_a_substitution_stays_with_it(self):
        self.assertEqual(words("[ $(wc -l < f) -ge 3 ]"), [["wc", "-l"], ["[", "$(wc -l < f)", "-ge", "3", "]"]])
        self.assertEqual(words('cp "$(dirname "$x")/a b" c'),
                         [["dirname", "$x"], ["cp", '$(dirname "$x")/a b', "c"]])
        self.assertEqual(words("echo `ls a`/b"), [["ls", "a"], ["echo", "`ls a`/b"]])

    def test_single_quotes_expand_nothing(self):
        self.assertEqual(words("echo '$(rm x)' 'a`rm y`'"), [["echo", "$(rm x)", "a`rm y`"]])

    def test_redirections(self):
        c = commands("a 2>&1 >out 2>>err <in &>all <<<'b c'")[0]
        self.assertEqual(c.words, ["a"])
        self.assertEqual(c.redirs, [(">", "out"), (">>", "err"), ("<", "in"), ("&>", "all"), ("<<<", "b c")])
        self.assertEqual(commands("echo 2 > f")[0].words, ["echo", "2"])

    def test_separators_comments_and_continuations(self):
        self.assertEqual([c.sep for c in commands("a | b && c\nd")], [None, "|", "&&", ";"])
        self.assertEqual(words("a # don't; rm x\nb \\\n c"), [["a"], ["b", "c"]])
        self.assertEqual(words("a#b"), [["a#b"]])

    def test_subshells_have_their_own_group(self):
        a, b, c, d = commands("cd a; (cd b); (cd c); d")
        self.assertEqual((a.group, d.group), ((), ()))
        self.assertEqual(len({b.group, c.group}), 2)

    def test_process_substitution(self):
        self.assertEqual(words("diff <(cat a) b"), [["cat", "a"], ["diff", "<(cat a)", "b"]])

    def test_unclosed_is_none(self):
        for text in ("echo 'a", 'echo "a', "echo $(a", "echo `a", "echo ${a"):
            self.assertIsNone(commands(text), text)


if __name__ == "__main__":
    unittest.main()
