import pytest

from valid_social_cli.platforms.linkedin import little_text
from valid_social_cli.text import (
    count_graphemes,
    count_mastodon,
    count_threads,
    count_x,
    find_urls,
    hashtags,
    split_text,
    x_has_link,
)


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("hello", 5),
        ("日本語", 6),
        ("👨‍👩‍👧‍👦", 2),
        ("👍🏽", 2),
        ("🇳🇬", 2),
        ("see https://example.com/a/very/long/path?with=things", 27),
        ("see example.com", 27),
        ("version 1.2.3", 13),
        ("“quoted”", 8),
    ],
)
def test_x_weighting(text, size):
    assert count_x(text) == size


def test_other_counters():
    assert count_graphemes("👨‍👩‍👧‍👦é") == 2
    assert count_mastodon("@me@example.social https://example.com/" + "a" * 90) == 3 + 1 + 23
    assert count_threads("a👍") == 5


def test_links_leave_out_punctuation():
    text = "(see https://a.test/x), https://b.test/y_(z). https://c.test!"
    assert [u for _, _, u in find_urls(text)] == [
        "https://a.test/x",
        "https://b.test/y_(z)",
        "https://c.test",
    ]
    assert not x_has_link("no links here.Really")


def test_hashtags():
    assert hashtags("#one #2 a#b #trois_4 https://x.test/#frag") == ["one", "trois_4"]


def test_linkedin_escaping():
    assert little_text("Hi (you) #Python_dev") == r"Hi \(you\) \#Python\_dev"
    assert little_text("a #Python!") == r"a {hashtag|\#|Python}!"
    assert little_text("a*b @c") == r"a\*b \@c"


def test_split_prefers_sentences_and_loses_nothing():
    text = "First sentence here. Second sentence follows. " * 8
    pieces = split_text(text, 100, len)
    assert all(len(p) <= 100 for p in pieces)
    assert all(p.endswith(".") for p in pieces)
    assert " ".join(pieces).split() == text.split()


def test_split_breaks_a_giant_word_without_cutting_an_emoji():
    pieces = split_text("👨‍👩‍👧‍👦" * 10, 4, count_graphemes)
    assert pieces == ["👨‍👩‍👧‍👦" * 4, "👨‍👩‍👧‍👦" * 4, "👨‍👩‍👧‍👦" * 2]
