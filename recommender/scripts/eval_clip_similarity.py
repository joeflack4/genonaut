"""Compare tag-affinity-v1 with CLIP-blended scoring on synthetic data and sweep ``weight_similarity``.

Synthetic because real interactions + embeddings need the live DB. Embeddings cluster by visual "style";
``tag_signal`` is the share of items whose tag actually reflects their cluster (the rest get random tags), so the
sweep shows how the best weight shifts with tag quality. Run: ``python recommender/scripts/eval_clip_similarity.py``.
"""

import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from genonaut_recommender import ContentFeatures, Interaction, ScoringConfig, UserProfile  # noqa: E402
from genonaut_recommender.evaluation import EvalCase, evaluate  # noqa: E402

NOW = datetime(2026, 12, 1)
WEIGHTS = (0.0, 0.1, 0.2, 0.35, 0.5, 0.7)


def build(tag_signal, noise, seed=1, clusters=20, dim=64, n_items=600, n_users=60):
    rng = random.Random(seed)
    centers = [[rng.gauss(0, 1) for _ in range(dim)] for _ in range(clusters)]
    emb = lambda c: tuple(x + rng.gauss(0, noise) for x in centers[c])  # noqa: E731
    items, cl = [], {}
    for cid in range(n_items):
        c = cid % clusters
        cl[cid] = c
        tag = f"c{c}" if rng.random() < tag_signal else f"t{rng.randrange(8)}"
        items.append(ContentFeatures(cid, (tag,), "image", rng.random(), NOW - timedelta(days=rng.randrange(1, 30)),
                                     emb(c), emb(c)))
    by = {i.content_id: i for i in items}
    cases = []
    for u in range(n_users):
        members = [x for x in cl if cl[x] == u % clusters]
        rng.shuffle(members)
        train, held = members[:6], members[6:]
        cases.append(EvalCase(UserProfile(interactions=tuple(Interaction(x, "like", created_at=NOW) for x in train)),
                              {x: by[x] for x in train}, frozenset(held)))
    return items, cases


def main():
    print("tag_signal  emb_noise | " + " ".join(f"w={w:<4}" for w in WEIGHTS) + " | best")
    for tag_signal in (0.0, 0.35, 0.7, 1.0):
        for noise in (1.0, 2.5):
            items, cases = build(tag_signal, noise)
            res = [evaluate(cases, items, ScoringConfig(weight_similarity=w), k=10, now=NOW)["precision_at_k"]
                   for w in WEIGHTS]
            best = WEIGHTS[max(range(len(WEIGHTS)), key=lambda i: res[i])]
            print(f"{tag_signal:>10}  {noise:>9} | " + " ".join(f"{r:<6.3f}" for r in res) + f" | {best}")


if __name__ == "__main__":
    main()
