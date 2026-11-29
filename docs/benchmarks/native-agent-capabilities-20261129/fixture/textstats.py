"""Small text statistics helpers."""


def word_count(text):
    return len(text.split(" "))


def top_words(text, n):
    counts = {}
    for w in text.lower().split():
        w = w.strip(".,!?;:")
        counts[w] = counts.get(w, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: kv[1])
    return [w for w, _ in ranked[:n]]


def average_word_length(text):
    words = text.split()
    return sum(len(w) for w in words) / len(words)
