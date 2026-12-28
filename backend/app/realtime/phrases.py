"""Incremental phrase boundaries with lookahead for decimals and abbreviations."""

import re


class PhraseSegmenter:
    def __init__(self, min_words: int = 5, max_chars: int = 240):
        self.min_words = min_words
        self.max_chars = max_chars
        self.buffer = ""

    def feed(self, text: str, *, final: bool = False) -> list[str]:
        self.buffer += text
        phrases: list[str] = []
        while self.buffer.strip():
            cut = None
            for index, char in enumerate(self.buffer):
                if char not in ".!?।,;:":
                    continue
                # Wait for one more character to disambiguate a streaming period.
                if index + 1 == len(self.buffer) and not final:
                    break
                following = self.buffer[index + 1 : index + 2]
                if following and not following.isspace():
                    continue
                prefix = self.buffer[: index + 1]
                if char == "." and re.search(
                    r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|vs|etc)|\b[A-Z]|\b[A-Za-z](?:\.[A-Za-z])+)$",
                    prefix[:-1],
                    re.I,
                ):
                    continue
                if len(prefix.split()) >= self.min_words:
                    cut = index + 1
                    break
            if cut is None and len(self.buffer) > self.max_chars:
                # Prefer whitespace; never cut inside a number, name or word.
                cut = self.buffer.rfind(" ", 0, self.max_chars)
                if cut <= 0:
                    cut = None
            if cut is None:
                break
            phrases.append(self.buffer[:cut].strip())
            self.buffer = self.buffer[cut:].lstrip()
        if final and self.buffer.strip():
            phrases.append(self.buffer.strip())
            self.buffer = ""
        return phrases
