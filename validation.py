"""Checks that a sign-up name looks like a real name and a phone number looks real.

These are heuristics: they stop obvious fakes ("asdf", "Mickey Mouse", "aaa bbb", 111-111-1111),
they can't prove who someone is. The admin page can add an account that skips the name checks.
"""
import re

FAKE_FULL = {
    "john doe", "jane doe", "mickey mouse", "minnie mouse", "donald duck", "bugs bunny", "santa claus",
    "no name", "first last", "first name", "last name", "your name", "my name", "test user",
    "harry potter", "darth vader", "spider man", "iron man", "bruce wayne", "peter parker", "joe mama",
    "hugh jass", "mike hunt", "ben dover",
}
FAKE_WORDS = {
    "test", "testing", "asdf", "asdfg", "asdfgh", "qwerty", "fake", "anonymous", "anon", "nobody",
    "unknown", "null", "none", "admin", "idk", "lol", "lmao", "bruh", "dummy", "sample", "example",
    "firstname", "lastname", "fullname", "yourname", "name", "poop", "fart", "penis", "fuck", "shit",
    "bitch", "batman", "superman", "spiderman", "ironman", "pikachu", "minecraft", "roblox",
}
# letter pairs that essentially never occur in real names (random typing produces them a lot)
IMPOSSIBLE_PAIRS = ("qx", "qz", "qj", "jq", "jx", "xj", "zx", "xz", "vq", "qv", "wq", "jz", "zj", "vx", "xv",
                    "kq", "qk", "gq", "qg", "pq", "qp", "fq", "qf", "bq", "qb", "cx", "xc", "mq", "qm", "vj", "jv")
KEYBOARD_RUNS = ("asdf", "qwer", "zxcv", "hjkl", "sdfg", "dfgh", "ghjk", "uiop", "fghj", "qazw", "wsxe")
NAME_PUNCT = " -'’."


def clean_spaces(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def letters(s: str) -> str:
    return "".join(ch for ch in s if ch.isalpha())


def validate_name(raw: str):
    """Returns (cleaned_name, error). error is None when the name looks real."""
    name = clean_spaces(raw)
    if not name:
        return None, "Please enter your first and last name."
    if len(name) > 40:
        return None, "That name is too long (40 characters max)."
    if any(not (ch.isalpha() or ch in NAME_PUNCT) for ch in name):
        return None, "Names can only have letters (no numbers or symbols)."
    parts = name.split(" ")
    if len(parts) < 2:
        return None, "Please enter your first AND last name."
    first, last = letters(parts[0]), letters(parts[-1])
    if len(first) < 2 or len(last) < 2 or len(letters(name)) < 3:
        return None, "Your first and last name each need at least 2 letters."
    low_parts = [letters(p).casefold() for p in parts if letters(p)]
    flat = "".join(low_parts)
    fake = (
        " ".join(low_parts) in FAKE_FULL
        or any(w in FAKE_WORDS for w in low_parts)
        or first.casefold() == last.casefold()
        or re.search(r"(.)\1\1", flat)                                   # aaa, hhhh
        or any(k in flat for k in KEYBOARD_RUNS)                         # asdf, qwer...
        or any(len(w) >= 4 and not re.search(r"[aeiouy]", w) for w in low_parts)   # "bcdfg"
        or len(set(flat)) <= 2 and len(flat) >= 4                        # "abab cdcd" style
        or any(re.search(r"[^aeiouy]{5,}", w) for w in low_parts)        # "xkjtbqw": 5+ consonants in a row
        or any(len(w) >= 6 and re.fullmatch(r"(.{2,3})\1+", w) for w in low_parts)   # "hahaha", "lololo"
        or any(len(w) >= 6 and sum(ch in "aeiouy" for ch in w) / len(w) > 0.75 for w in low_parts)
        or any(pair in flat for pair in IMPOSSIBLE_PAIRS)
    )
    if fake:
        return None, "That doesn't look like a real name. Please use your real first and last name."
    return name, None


def clean_phone(raw: str, strict: bool = True):
    """Returns (normalized_phone, error). 10-digit North American numbers are stored as digits,
    other countries must start with + and are stored as +digits.

    strict=True also rejects numbers that merely look made up (1234 / 0000 / repeating patterns).
    Turn it off when a texted code proves the number is real, so real numbers are never blocked."""
    s = (raw or "").strip()
    digits = re.sub(r"\D", "", s)
    if not digits:
        return None, "Please enter your phone number."
    if s.startswith("+") and not s.startswith("+1"):
        if not 8 <= len(digits) <= 15 or len(set(digits)) <= 2:
            return None, "That phone number doesn't look valid."
        return "+" + digits, None
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    if len(digits) != 10:
        return None, "Enter a 10-digit phone number, like 604 682 0000 (or start with + for other countries)."
    area, exch, line = digits[:3], digits[3:6], digits[6:]
    fake = (area[0] in "01" or exch[0] in "01" or exch == "555" or len(set(digits)) <= 2
            or digits in ("1234567890", "9876543210", "0123456789") or area[1:] == "11")
    if strict:
        fake = (fake
                or len(set(line)) == 1                                        # xxx-xxx-0000, 7777
                or line in ("1234", "2345", "3456", "4567", "5678", "6789",
                            "4321", "5432", "6543", "7654", "8765", "9876")
                or bool(re.fullmatch(r"(\d{2,3})\1+\d?", digits[3:]))         # 682-6826, 121-2121
                or exch == line[:3])
    if fake:
        return None, "That phone number doesn't look real. Please use your own number."
    return digits, None


def fmt_phone(p: str) -> str:
    if p and p.isdigit() and len(p) == 10:
        return f"({p[:3]}) {p[3:6]}-{p[6:]}"
    return p or ""


# ---------- class list (only people on it can create an account) ----------
import unicodedata

EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]{1,64}@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,}$")


def parse_roster(text: str):
    """One name per line. Blank lines and duplicates are dropped; the original spelling is kept."""
    seen, out = set(), []
    for line in (text or "").replace("\r", "\n").split("\n"):
        n = clean_spaces(line)
        k = name_tokens(n)
        if n and k and tuple(k) not in seen:
            seen.add(tuple(k))
            out.append(n)
    return out


def name_tokens(s: str):
    """Lower-case words with accents, apostrophes and periods removed and hyphens read as spaces."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).casefold()
    s = re.sub(r"[-_]", " ", re.sub(r"['’.`]", "", s))
    return [t for t in re.sub(r"[^a-z0-9 ]", " ", s).split() if t]


def name_key(s: str) -> str:
    """Order- and punctuation-insensitive key: 'Pei-Chun Fu' == 'fu pei chun'."""
    return "".join(sorted(name_tokens(s)))


def _dist(a: str, b: str, cap: int) -> int:
    """Edit distance where a swapped pair of neighbouring letters counts as one mistake."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = a[i - 1] != b[j - 1]
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[-1]


def typo_allowance(n: int) -> int:
    return 0 if n < 6 else (1 if n < 12 else 2)


def match_roster(raw: str, roster):
    """Returns (roster_name, None) or (None, 'none'|'ambiguous').
    Capital letters, spacing, hyphens, accents and word order don't matter, and a small typo is
    forgiven (1 mistake in short names, 2 in long ones). If a typo fits two people equally well
    (Anna Zhou / Anna Zhu) we refuse rather than guess; an exact spelling always wins."""
    toks = name_tokens(raw)
    if not toks:
        return None, "none"
    ordered, srt = "".join(toks), name_key(raw)
    exact, close = [], []
    for entry in roster:
        et = name_tokens(entry)
        eo, es = "".join(et), "".join(sorted(et))
        if ordered == eo:
            exact.append((0, entry))
        elif srt == es:
            exact.append((1, entry))
        else:
            if len(toks) != len(et):          # a one-word entry like "tuna" never typo-matches a full name
                continue
            cap = typo_allowance(min(len(srt), len(es)))
            if cap:
                d = min(_dist(ordered, eo, cap), _dist(srt, es, cap))
                if d <= cap:
                    close.append((d, entry))
    pool = exact or close
    if not pool:
        return None, "none"
    best = min(d for d, _ in pool)
    top = [e for d, e in pool if d == best]
    if len(top) > 1:
        return None, "ambiguous"
    return top[0], None


def clean_contact(raw: str, strict: bool = True, allow_email: bool = True):
    """A phone number OR an email. Returns (stored_value, error)."""
    s = (raw or "").strip()
    if "@" in s:
        if not allow_email:
            return None, "Please use a phone number (a code will be texted to it)."
        e = s.lower()
        if len(e) > 80 or not EMAIL_RE.match(e) or ".." in e:
            return None, "That email address doesn't look valid."
        return e, None
    return clean_phone(s, strict)
