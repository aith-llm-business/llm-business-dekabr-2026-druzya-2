"""Deterministic offline lexical retrieval over Markdown policy fragments."""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORPUS = ROOT / "data" / "knowledge_base"
RULE_HEADER = re.compile(r"^## ([A-Z]{3}-\d{2}) — (.+)$", re.MULTILINE)
TOKEN = re.compile(r"[a-zа-я0-9]+")
STOP_WORDS = frozenset(
    "а без бы был была были было быть в во вот все всё где да для до его ее ей"
    " если есть же за и из или им их к как когда ко кто ли либо мне мог можно"
    " мы на над не нее нет ни но о об он она они оно от по под после при про"
    " с со так там те то того тоже только том тот ты у уже ходе мы вы что"
    " чтобы эта эти это этот я".replace("ё", "е").split())


@dataclass(frozen=True)
class Fragment:
    id: str
    document: str
    source: str
    title: str
    text: str


@dataclass(frozen=True)
class SearchHit:
    id: str
    document: str
    source: str
    title: str
    text: str
    score: float


def load_fragments(directory: Path) -> list[Fragment]:
    """Read independent, explicitly identified rules; reject missing or duplicate IDs."""
    fragments = []
    seen = set()
    for path in sorted(directory.glob("*.md")):
        content = path.read_text(encoding="utf-8")
        document = content.splitlines()[0].removeprefix("# ").strip()
        matches = list(RULE_HEADER.finditer(content))
        if not matches:
            raise ValueError(f"No rule headings in {path.name}")
        for i, match in enumerate(matches):
            rule_id, title = match.groups()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
            text = content[match.end():end].strip()
            if rule_id in seen:
                raise ValueError(f"Duplicate rule ID: {rule_id}")
            if not text:
                raise ValueError(f"Empty fragment: {rule_id}")
            seen.add(rule_id)
            fragments.append(Fragment(rule_id, document, path.name, title, text))
    if not fragments:
        raise ValueError(f"No fragments in {directory}")
    return fragments


def tokens(text: str) -> list[str]:
    return [
        token
        for token in TOKEN.findall(text.casefold().replace("ё", "е"))
        if token not in STOP_WORDS and (len(token) > 1 or token.isdigit())
    ]


def token_features(text: str) -> Counter:
    return Counter(tokens(text))


def character_features(text: str) -> Counter:
    result = Counter()
    for token in tokens(text):
        padded = f"^{token}$"
        for n in (3, 4):
            result.update(padded[i:i + n] for i in range(len(padded) - n + 1))
    return result


class TfidfIndex:
    """Sparse, L2-normalized TF-IDF vectors. Unseen query terms count toward norm."""

    def __init__(self, texts: list[str], feature_builder):
        self.feature_builder = feature_builder
        counts = [feature_builder(text) for text in texts]
        document_frequencies = Counter()
        for count in counts:
            document_frequencies.update(count.keys())
        self.default_idf = math.log(len(texts) + 1) + 1
        self.idf = {
            feature: math.log((len(texts) + 1) / (frequency + 1)) + 1
            for feature, frequency in document_frequencies.items()
        }
        self.vectors = [self.vectorize(count) for count in counts]

    def vectorize(self, counts: Counter) -> dict[str, float]:
        weighted = {
            feature: (1 + math.log(frequency)) * self.idf.get(feature, self.default_idf)
            for feature, frequency in counts.items()
        }
        norm = math.sqrt(sum(value * value for value in weighted.values()))
        return {feature: value / norm for feature, value in weighted.items()} if norm else {}

    def scores(self, query: str) -> list[float]:
        query_vector = self.vectorize(self.feature_builder(query))
        return [
            sum(value * vector.get(feature, 0.0) for feature, value in query_vector.items())
            for vector in self.vectors
        ]


class ContextRetriever:
    """Return source-ready fragments, without making the business decision."""

    def __init__(self, fragments: list[Fragment], word_weight: float = 0.4):
        if not 0 <= word_weight <= 1:
            raise ValueError("word_weight must lie in [0, 1]")
        self.fragments = fragments
        self.word_weight = word_weight
        # Repeating the title gives short rule titles a modest lexical influence.
        texts = [f"{fragment.title}\n{fragment.title}\n{fragment.text}" for fragment in fragments]
        self.word_index = TfidfIndex(texts, token_features)
        self.char_index = TfidfIndex(texts, character_features)

    def search(self, query: str, top_k: int = 5, min_score: float = 0.0) -> list[SearchHit]:
        if top_k <= 0:
            raise ValueError("top_k must be positive")
        if not 0 <= min_score <= 1 or not math.isfinite(min_score):
            raise ValueError("min_score must lie in [0, 1]")
        if not query.strip():
            return []
        word_scores = self.word_index.scores(query)
        char_scores = self.char_index.scores(query)
        scored = [
            (max(0.0, min(1.0, self.word_weight * word + (1 - self.word_weight) * char)), fragment)
            for word, char, fragment in zip(word_scores, char_scores, self.fragments)
        ]
        scored.sort(key=lambda pair: (-pair[0], pair[1].id))
        return [
            SearchHit(**asdict(fragment), score=round(score, 10))
            for score, fragment in scored
            if score > 0 and score >= min_score
        ][:top_k]


def main() -> None:
    parser = argparse.ArgumentParser(description="Find corporate context for one agreement.")
    parser.add_argument("query", help="Agreement or question about an agreement")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--min-score", type=float, default=None,
                        help="Minimum score; without it, use evaluated threshold if available")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    args = parser.parse_args()
    threshold = args.min_score
    # The evaluation artifact records the threshold selected on the dev split.
    # It only applies to this synthetic corpus, not to another corpus or domain.
    if threshold is None:
        metrics_file = ROOT / "results" / "metrics.json"
        if args.corpus.resolve() == DEFAULT_CORPUS.resolve() and metrics_file.exists():
            threshold = json.loads(metrics_file.read_text(encoding="utf-8"))["selected_min_score"]
        else:
            threshold = 0.0
    retriever = ContextRetriever(load_fragments(args.corpus))
    hits = retriever.search(args.query, args.top_k, threshold)
    print(json.dumps({
        "query": args.query,
        "top_k": args.top_k,
        "min_score": threshold,
        "context": [asdict(hit) for hit in hits],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
