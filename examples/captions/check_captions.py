"""Check captions.txt against narration.txt. Exit 1 and list every broken rule."""
import sys
from pathlib import Path

SHORTEST, LONGEST = 16, 28
WEAK_ENDINGS = {"a", "an", "the", "of", "to", "in", "and", "for", "that", "his", "their", "its", "no"}

sentences = Path("narration.txt").read_text(encoding="utf-8").splitlines()
captions = Path("captions.txt").read_text(encoding="utf-8").splitlines()
problems = []

for number, caption in enumerate(captions, 1):
    if caption != " ".join(caption.split()):
        problems.append(f"line {number} has extra spaces or tabs, or is empty")
    if not SHORTEST <= len(caption) <= LONGEST:
        problems.append(f"line {number} has {len(caption)} characters: {caption}")
    if caption.split() and caption.split()[-1].lower() in WEAK_ENDINGS:
        problems.append(f"line {number} ends with a weak word: {caption}")
    if any(mark in caption for mark in (". ", "! ", "? ")):
        problems.append(f"line {number} crosses a sentence end: {caption}")

if " ".join(captions).split() != " ".join(sentences).split():
    problems.append("the words are not the same as in narration.txt")

if problems:
    sys.exit("\n".join(problems))
