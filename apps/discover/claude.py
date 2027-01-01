"""
Claude's pass over the For You deck — optional, switched on under App
Settings → For You, with a Claude API key under General.

The deck is always built the classical way first (tasks.build_deck). Claude
then gets a shortlist — that deck plus the next-best candidates, shuffled so
the order they're listed in doesn't sway it — and a summary of what you like
and don't, and picks and orders the deck and writes a line for each card.

Its answer is only trusted as far as it checks out: a pick has to be a
number from the shortlist, the deck's hard rules (one per franchise, two per
creator, no genre runs, the trending cap) are applied again, a reason has to
point at a title you actually liked, and if too few picks survive the
classical deck stands. Anything going wrong — no key, the API down, a
refusal — leaves the classical deck as it was.

What's sent: the titles you've watched, liked, passed on or rated, and the
candidates' TMDB details. Nothing else.
"""
import json
import logging

from config import env_file

from . import deck, features
from .genres import MOVIE_GENRES, TV_GENRES

log = logging.getLogger('daredevil.discover.claude')

MODEL = 'claude-opus-5-5'
EFFORT = 'low'          # a ranking with short reasons doesn't need long thinking
SHORTLIST = 100
MIN_KEPT = 0.75         # of the deck — fewer good picks than this and the classical deck stands
LIKED, DISLIKED, PASSED = 25, 12, 15
REASON_CHARS = 200
HYPE = ('must-watch', 'must watch', 'masterpiece', "you'll love", 'you will love')
BAND_WORDS = {'head': 'famous', 'mid': 'known', 'tail': 'little-known'}

SCHEMA = {
    'type': 'object',
    'properties': {
        'picks': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'id': {'type': 'integer'},
                    'anchor': {'type': 'string'},
                    'reason': {'type': 'string'},
                },
                'required': ['id', 'anchor', 'reason'],
                'additionalProperties': False,
            },
        },
    },
    'required': ['picks'],
    'additionalProperties': False,
}

SYSTEM = """You choose and order a personal swipe deck of films and TV shows for one person. They swipe right to add a title to their library, left to pass, or up if they've already seen it.

You get what they've liked (numbered L1, L2 …), what they didn't like or passed on, and numbered candidates (#1, #2 …) with their TMDB details.

Pick the requested number of candidates, best first. The first cards matter most: lead with the ones they're most likely to want. Keep the deck varied — mix genres and moods, and don't put two titles from the same franchise or creator next to each other. Judge how well known a title is the way they do: aim for the same mix of famous and little-known titles as their favourites, and don't rank a title higher just because it's famous. A few honest stretch picks — outside their usual genres but linked by a creator, theme or tone they like — are welcome.

For each pick give its number as `id`, and a `reason` of at most 25 words, written to them ("you"), on what it shares with something they liked. Name that title's L-number as `anchor`, or "none" for a stretch pick, and say plainly that it's a stretch. Use only facts from the lists you're given. Skip praise words like "masterpiece" or "must-watch"."""


class Unusable(Exception):
    """Claude answered, but not with something the deck can use."""


def _genre_names(ids, media_type):
    lookup = MOVIE_GENRES if media_type == 'movie' else TV_GENRES
    return [lookup[g] for g in ids if g in lookup]


def _year(r):
    return (r.get('release_date') or r.get('first_air_date') or '')[:4]


def _how(seed, watched, decisions):
    """A few words on why a seed says what it does about their taste."""
    if seed.source == 'plex' and (w := watched.get(seed.key)):
        if w.rating is not None:
            return f'rated {w.rating / 2:g}/5'
        if w.media_type == 'movie':
            return 'watched' if w.plays <= 1 else f'watched {w.plays} times'
        if w.plays / max(w.total, 1) >= 0.75:
            return 'finished it'
        return f'watched {w.plays} of {w.total} episodes' + (', then stopped' if seed.weight < 0 else '')
    if seed.source == 'seen' and (d := decisions.get(seed.key)):
        return {1: 'seen elsewhere, loved it', 0: 'seen elsewhere, it was OK'}.get(d.rating, "seen elsewhere, didn't like it")
    if seed.source == 'swipe':
        return 'added it from For You'
    return 'in their library, not watched yet'


def _title(seed, profiles):
    p = profiles.get(seed.key) or {}
    kind = 'film' if seed.media_type == 'movie' else 'TV'
    return f'{seed.title or p.get("title", "")} ({kind}{", " + str(p["year"]) if p.get("year") else ""})'


def _taste(seeds, profiles, stats, watched, decisions):
    """(the taste part of the prompt, {seed title: L-number})."""
    liked = sorted((s for s in seeds if s.weight > 0), key=lambda s: s.weight, reverse=True)[:LIKED]
    disliked = sorted((s for s in seeds if s.weight < 0), key=lambda s: s.weight)[:DISLIKED]
    anchors = {s.title or (profiles.get(s.key) or {}).get('title', ''): f'L{n}' for n, s in enumerate(liked, 1)}
    lines = ['What they like:']
    lines += [f'L{n} {_title(s, profiles)} — {_how(s, watched, decisions)}' for n, s in enumerate(liked, 1)]
    if disliked:
        lines += ['', "What they didn't like:"]
        lines += [f'- {_title(s, profiles)} — {_how(s, watched, decisions)}' for s in disliked]
    passed = sorted((d for d in decisions.values() if d.direction == 'left' and d.title),
                    key=lambda d: d.decided_at, reverse=True)[:PASSED]
    if passed:
        lines += ['', 'Recently passed on: ' + '; '.join(d.title for d in passed)]
    genres = [MOVIE_GENRES.get(int(g)) or TV_GENRES.get(int(g)) for g in stats.top('g', 5)]
    if genres := [g for g in genres if g]:
        lines += ['', 'Genres they lean to: ' + ', '.join(genres)]
    bands = [features.band(s.media_type, (profiles.get(s.key) or {}).get('vote_count', 0)) for s in liked]
    if bands:
        mix = ', '.join(f'{bands.count(b)} {word}' for b, word in BAND_WORDS.items())
        lines += [f'How well known what they like is: {mix}']
    return '\n'.join(lines), anchors


def _line(n, c, anchors):
    p, r = c.profile or {}, c.result
    votes = c.vote_count
    parts = [
        f'#{n}', 'film' if c.media_type == 'movie' else 'TV',
        f'{r.get("title") or r.get("name")} ({_year(r)})' if _year(r) else (r.get('title') or r.get('name')),
        ', '.join(_genre_names(p.get('genres') or r.get('genre_ids') or [], c.media_type)),
        ', '.join(name for _, name in p.get('keywords', [])[:6]),
        ('by ' + ', '.join(name for _, name in p['makers'])) if p.get('makers') else '',
        ('with ' + ', '.join(name for _, name in p['cast'][:2])) if p.get('cast') else '',
        ('on ' if c.media_type == 'tv' else 'from ') + ', '.join(name for _, name in p['studios']) if p.get('studios') else '',
        f'{r.get("vote_average", 0):.1f} from {votes:,} votes ({BAND_WORDS[features.band(c.media_type, votes)]})'
        if votes else 'not out yet',
        ('via ' + ', '.join(anchors[t] for t in c.because[:3] if t in anchors)) if any(t in anchors for t in c.because) else '',
        ' '.join((r.get('overview') or '').split()[:30]),
    ]
    return ' · '.join(x for x in parts if x)


def _ask(key, prompt):
    import anthropic
    client = anthropic.Anthropic(api_key=key, timeout=180, max_retries=2)
    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        # If a safety check declines, Anthropic re-runs it on the model it recommends for that case
        betas=['server-side-fallback-2026-07-01'],
        fallbacks='default',
        output_config={'effort': EFFORT, 'format': {'type': 'json_schema', 'schema': SCHEMA}},
        system=SYSTEM,
        messages=[{'role': 'user', 'content': prompt}],
    )
    if response.stop_reason == 'refusal':
        raise Unusable('Claude declined')
    if response.stop_reason == 'max_tokens':
        raise Unusable('Claude ran out of room')
    text = next((b.text for b in response.content if b.type == 'text'), '')
    try:
        return json.loads(text)['picks'], response.usage
    except (ValueError, KeyError, TypeError):
        raise Unusable('Claude answered with something other than the picks')


def _checked(picks, numbered, anchors):
    """[(candidate, reason or None)] for the picks that are real shortlist
    numbers, in Claude's order, each once. A reason is kept only if it names
    a title they liked (or owns up to being a stretch) and reads plainly."""
    out, taken = [], set()
    for p in picks:
        c = numbered.get(p.get('id')) if isinstance(p, dict) else None
        if c is None or c.key in taken:
            continue
        taken.add(c.key)
        reason = ' '.join(str(p.get('reason') or '').split())
        anchor = str(p.get('anchor') or '').strip()
        grounded = anchor in anchors.values() or anchor.lower() == 'none'
        if not (reason and grounded and len(reason) <= REASON_CHARS and not any(h in reason.lower() for h in HYPE)):
            reason = None
        out.append((c, reason))
    return out


def rerank(cards, candidates, seeds, profiles, stats, size, trending_cap, rng):
    """
    (deck, ranker, note). The deck is Claude's if its answer checks out
    (ranker 'claude', or 'claude_partial' when some cards were topped up
    from the classical deck), else `cards` unchanged ('classical').
    """
    from .models import DiscoverDecision, WatchedTitle

    key = env_file.setting('ANTHROPIC_API_KEY').strip()
    if not key:
        return cards, 'classical', 'no Claude API key set'
    in_deck = {c.key for c in cards}
    others = sorted((c for c in candidates if c.key not in in_deck), key=lambda c: c.score, reverse=True)
    shortlist = list(cards) + others[:max(SHORTLIST - len(cards), 0)]
    rng.shuffle(shortlist)
    numbered = dict(enumerate(shortlist, 1))

    watched = {(w.media_type, w.tmdb_id): w for w in WatchedTitle.objects.all()}
    decisions = {(d.media_type, d.tmdb_id): d for d in DiscoverDecision.objects.all()}
    taste, anchors = _taste(seeds, profiles, stats, watched, decisions)
    want = min(size, len(shortlist))
    prompt = (f'{taste}\n\nCandidates:\n' + '\n'.join(_line(n, c, anchors) for n, c in numbered.items())
              + f'\n\nPick {want}.')

    try:
        import anthropic
    except ImportError:
        return cards, 'classical', 'the anthropic package is not installed — rebuild the image'
    try:
        picks, usage = _ask(key, prompt)
    except Unusable as e:
        return cards, 'classical', str(e)
    except anthropic.AuthenticationError:
        return cards, 'classical', 'Claude turned the API key down'
    except anthropic.PermissionDeniedError:
        return cards, 'classical', "the Claude API key can't use this model"
    except anthropic.RateLimitError:
        return cards, 'classical', 'Claude is rate-limiting this key'
    except anthropic.APIStatusError as e:
        log.warning('For You: Claude — %s', e)
        return cards, 'classical', f'Claude answered {e.status_code}'
    except anthropic.APIConnectionError:
        return cards, 'classical', "couldn't reach Claude"

    checked = _checked(picks, numbered, anchors)
    tokens = f'{usage.input_tokens:,} in / {usage.output_tokens:,} out tokens'
    if len(checked) < MIN_KEPT * want:
        return cards, 'classical', f'Claude gave {len(checked)} usable picks of {want}, kept the classical order ({tokens})'
    reasons = {c.key: r for c, r in checked}
    chosen = [c for c, _ in checked]
    final = deck.follow(chosen + [c for c in cards if c.key not in reasons], size, trending_cap)
    for c in final:
        if reasons.get(c.key):
            c.reason = reasons[c.key]
    from_claude = sum(1 for c in final if c.key in reasons)
    ranker = 'claude' if from_claude == len(final) else 'claude_partial'
    return final, ranker, f'ranked by Claude, {from_claude} of {len(final)} picks its own ({tokens})'
