"""Names as documents print them, compared the way a person would.

A booking form, an invoice, a receipt and an insurance cover note all name
the customer, and the KYC (PAN, Aadhaar) says who the customer is. The
same person appears as "Mr. Biswabhanu Biswal", "BISWAL BISWABHANU" or
"B. Biswal": honorifics, order and initials are not a different customer.
A different person is. Dealer names differ in the same ways ("Sarthak
Motors Pvt. Ltd." against "SARTHAK MOTORS").
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any

from audit_core import memory_release

_HONORIFICS = frozenset({
    "MR", "MRS", "MS", "MISS", "MX", "DR", "SHRI", "SRI", "SMT", "KUMARI", "KU", "MASTER", "PROF",
    "M/S", "MS.", "MESSRS",
})
_ORG_SUFFIXES = frozenset({
    "PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "INC", "CO", "COMPANY", "CORP", "CORPORATION",
    "AND", "&", "THE", "PVTLTD",
})
# "Biswabhanu Biswal S/O Kailash Biswal": the relation after S/O, D/O, W/O,
# C/O is not part of the name.
_RELATION = re.compile(r"\b(S|D|W|C)\s*/\s*O\b.*$", re.IGNORECASE)
_NOISE = re.compile(r"[^A-Z0-9&/ ]+")
# The joined strings may differ by one misread letter ("BISWAL" / "BISWAI"):
# that is still the same customer, a different surname is not.
_SAME_RATIO = 0.92


def _tokens(value: Any, *, drop: frozenset[str]) -> list[str]:
    text = _RELATION.sub("", str(value or "").upper())
    text = text.replace("M/S", " ").replace("M/S.", " ")
    text = _NOISE.sub(" ", text)
    # A word with a digit in it is not part of a name: receipts print the
    # customer as "RASHMI RANJAN BISWAL- R270908806" or "GANGA NARAYAN
    # NANDA-AGKPN5802B" (the receipt number, the PAN) (2026-10-28).
    return [t for t in text.split() if t and t not in drop and not any(c.isdigit() for c in t)]


def _one_letter_apart(a: str, b: str) -> bool:
    """One letter misread, missed, added, or two neighbours swapped."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


# Only a word this long may differ by one letter: in a short word one letter
# is a different word.
_MISREAD_MIN = 5


def _misread_once(left: list[str], right: list[str]) -> bool:
    """The same words in the same order but one, which is one letter apart
    ("BINAY KUMAR BEHERA" / "Binay Kumar Behar", "PRITI RANJAN PANDA" /
    "PRITI RNAJAN PANDA"). The module's rule -- one misread letter is still
    the customer, a different surname is not -- applied word by word, since
    on a short name the whole-string ratio cannot tell one letter from two."""
    if len(left) != len(right) or len(left) < 2:
        return False
    different = [(a, b) for a, b in zip(left, right, strict=True) if a != b]
    return (len(different) == 1 and min(len(different[0][0]), len(different[0][1])) >= _MISREAD_MIN - 1
            and max(len(different[0][0]), len(different[0][1])) >= _MISREAD_MIN
            and _one_letter_apart(*different[0]))


# Short forms Odisha documents print for the same word (2026-11-16, 199 open
# "customer name differs" tasks: "Sanjip ku sahoo" / SANJIB KUMAR SAHOO,
# "Girish ch. Biswal" / GIRISH CHANDRA BISWAL, "MD MUMTAZ" / MOHAMMAD MUMTAZ).
# KU first is the honorific Kumari ("Ku. Priya"); anywhere else it is Kumar.
_SHORT_FORMS = {
    "KU": "KUMAR", "KR": "KUMAR", "KL": "KUMAR", "KMR": "KUMAR", "KUM": "KUMAR",
    "CH": "CHANDRA", "CHD": "CHANDRA", "CHANDR": "CHANDRA", "CHNDRA": "CHANDRA",
    "MD": "MOHAMMAD", "MOHD": "MOHAMMAD", "MOHAMMED": "MOHAMMAD", "MOHAMED": "MOHAMMAD",
    "MAHAMMED": "MOHAMMAD", "MUHAMMAD": "MOHAMMAD", "MAHAMMAD": "MOHAMMAD", "MOHAMAD": "MOHAMMAD",
    "PD": "PRASAD", "PRASD": "PRASAD",
}


def person_tokens(value: Any) -> list[str]:
    raw = _tokens(value, drop=_HONORIFICS - {"KU"})
    if raw and raw[0] == "KU":
        raw = raw[1:]
    return [_SHORT_FORMS.get(t, t) for t in raw]


_DIGRAPHS = (("BH", "B"), ("PH", "F"), ("SH", "S"), ("TH", "T"), ("DH", "D"), ("KH", "K"), ("GH", "G"),
             ("JH", "J"), ("CHH", "C"), ("CH", "C"), ("OO", "U"), ("EE", "I"), ("AA", "A"), ("RU", "RI"))


@lru_cache(maxsize=65536)
def _sound_key(word: str) -> str:
    """How a name word sounds, as Odia names are spelt in English: Sahu and
    Sahoo, Dilip and Dillip, Choudhury and Chhoudhury, Prabhat and Pravat,
    Behera and Bihera are one word (2026-11-16). Aspirates and doubled letters
    go, V and W are B, Y is I, a word's closing A goes."""
    key = re.sub(r"[^A-Z]", "", str(word).upper())
    for pair, single in _DIGRAPHS:
        key = key.replace(pair, single)
    key = key.replace("V", "B").replace("W", "B").replace("Y", "I").replace("Z", "J")
    key = re.sub(r"(.)\1+", r"\1", key)
    return key[:-1] if len(key) > 3 and key.endswith("A") else key


def sound_key(word: str) -> str:
    return _sound_key(str(word))


def org_tokens(value: Any) -> list[str]:
    return _tokens(value, drop=_ORG_SUFFIXES)


def _initial_matches(short: str, full: str) -> bool:
    return len(short) == 1 and full.startswith(short)


def _tokens_match(left: list[str], right: list[str]) -> bool:
    """Every token on the shorter side has a counterpart on the longer side
    (the same word, or an initial of it), and at least one whole word is
    shared, so "A. Sahoo" is Anita Sahoo but "A. B." is nobody."""
    if not left or not right:
        return False
    if sorted(left) == sorted(right):
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    # One word is a surname, not a customer: "PRADHAN" (or "Pradhan Enterprises" once the
    # company words go) is not every Pradhan (2026-11-19: one Journey took five Pradhans).
    if len(shorter) == 1 and len(longer) > 1:
        return False
    unused = list(longer)
    whole = 0
    for token in shorter:
        hit = next((t for t in unused if t == token), None)
        if hit is None and len(token) > 2:
            # The same word spelt as it sounds (Sahu / Sahoo), 2026-11-16.
            hit = next((t for t in unused if len(t) > 2 and sound_key(t) == sound_key(token)), None)
        if hit is None:
            hit = next((t for t in unused if _initial_matches(token, t) or _initial_matches(t, token)), None)
        elif len(token) > 1:
            # A shared one-letter word is an initial, not a word in common (2026-11-19:
            # "S P COM" was taken for "C F S HOME SOLUTIONS" on the S alone).
            whole += 1
        if hit is None:
            return False
        unused.remove(hit)
    return whole > 0


def _ratio_at_least(a: str, b: str, threshold: float) -> bool:
    """SequenceMatcher(a, b).ratio() >= threshold, without computing the ratio when its cheap
    upper bounds (real_quick_ratio, quick_ratio) already fall short -- the same answer."""
    matcher = SequenceMatcher(None, a, b)
    return (matcher.real_quick_ratio() >= threshold and matcher.quick_ratio() >= threshold
            and matcher.ratio() >= threshold)


def _close_enough(left: list[str], right: list[str]) -> bool:
    a, b = " ".join(sorted(left)), " ".join(sorted(right))
    return bool(a and b) and _ratio_at_least(a, b, _SAME_RATIO)


_SOUND_RATIO = 0.92
_SOUND_MIN = 10


def _sounds_alike(left: list[str], right: list[str]) -> bool:
    """The whole names, written together and spelt as they sound, the same or
    one letter apart on a long name (Tusharkant Mohanty / Tusar Kanta Mohanty)."""
    for x, y in ((left, right), (sorted(left), sorted(right))):
        a, b = sound_key("".join(x)), sound_key("".join(y))
        if a == b:
            return True
        if min(len(a), len(b)) >= _SOUND_MIN and _ratio_at_least(a, b, _SOUND_RATIO) \
                and not _differs_at_a_word_start(x, y):
            return True
    return False


def _keyed(words: list[str]) -> tuple[str, set[int]]:
    """The words spelt as they sound, written together, and where each begins."""
    out, starts = "", set()
    for word in words:
        key = sound_key(word)
        if key:
            starts.add(len(out))
            out += key
    return out, starts


def _differs_at_a_word_start(left: list[str], right: list[str]) -> bool:
    """Whether the one letter the two names differ by begins a word: Bharat and
    Sarat Kumar Subudhi, Ahamad and Samad Reza are other people, however long
    the rest of the name (live 2026-11-16: both closed as spellings). A letter
    inside a word, or a word split differently, is still a spelling."""
    a, a_starts = _keyed(left)
    b, b_starts = _keyed(right)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b).get_opcodes():
        if tag == "equal":
            continue
        if (i1 in a_starts and i2 > i1) or (j1 in b_starts and j2 > j1):
            return True
    return False


def same_name_word_for_word(left: Any, right: Any) -> bool:
    """Whether two printed names agree word for word: the same number of words, each word the
    same however spelt (Sahu / Sahoo, Mallik / Mallick: alike in sound, or one letter apart but
    not in its first letter), in any order -- or the same letters spaced differently
    ("RASMIRANJAN" / "RASMI RANJAN"). A company: the same company (same_organisation).

    Stricter than same_person, which also takes a word missing ("Chitta Ranjan Patra" and
    "Ranjana Patra") and a first letter differing ("Sitendra" / "Jitendra"): that suits one
    Journey's own papers, not finding a Journey among hundreds by a name alone (DMS booking
    matching, product owner 2026-11-24)."""
    if _is_company(left) or _is_company(right):
        return same_organisation(left, right)
    a, b = person_tokens(left), person_tokens(right)
    if not a or not b:
        return False
    if "".join(a) == "".join(b):
        return True
    if len(a) != len(b):
        return False
    rest = list(b)
    for word in a:
        found = next((i for i, other in enumerate(rest)
                      if sound_key(word) == sound_key(other)
                      or (len(word) >= _MISREAD_MIN and word[0] == other[0] and _one_letter_apart(word, other))), None)
        if found is None:
            return False
        rest.pop(found)
    return True


def same_person(left: Any, right: Any) -> bool:
    """Whether two printed names are the same customer (see _same_person). Every rule reads a
    name only as str(value or ""), so the answer is memoised on that text: a DMS booking dump
    compares each of its rows with every Journey's names, several times over, and uncached the
    upload's matching outlived the database's 60 s idle-in-transaction limit and failed
    (2026-11-20, Utkal's 441-row booking dump: five uploads, HTTP 500 after 66-81 s)."""
    return _same_person(str(left or ""), str(right or ""))


@lru_cache(maxsize=262144)
def _same_person(left: str, right: str) -> bool:
    """Whether two printed names are the same customer.

    Also (2026-10-28): the same letters split differently ("RASMIRANJAN" /
    "RASMI RANJAN"), one word one letter apart, and -- for a company buying --
    the same company once the legal suffixes go ("PVT LTD" / "PRIVATE LIMITED")."""
    # A company is compared as a company: its legal words (Private, Limited) are not words of
    # the name (2026-11-19: "SWITZ FOODS PRIVATE LIMITED" was taken for "C F S HOME SOLUTIONS
    # PRIVATE LIMITED" on PRIVATE LIMITED and the initials S, F).
    if _is_company(left) or _is_company(right):
        return same_organisation(left, right) or _same_person_tokens(person_tokens(left), person_tokens(right),
                                                                     company=True)
    return _same_person_tokens(person_tokens(left), person_tokens(right))


def _same_person_tokens(a: list[str], b: list[str], *, company: bool = False) -> bool:
    if company:
        legal = _ORG_SUFFIXES | _COMPANY_WORDS
        a, b = [t for t in a if t not in legal], [t for t in b if t not in legal]
    if _tokens_match(a, b) or _close_enough(a, b) or _misread_once(a, b):
        return True
    if a and b and "".join(a) == "".join(b):
        return True
    # one word written as two, spelt as it sounds (Soumyaranjan / Saumya Ranjan)
    return bool(a and b and _sounds_alike(a, b))


_COMPANY_WORDS = frozenset({"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "PVTLTD", "TRUST", "SOCIETY",
                            "ENTERPRISES", "CORPORATION", "COMPANY", "INDUSTRIES"})


def _is_company(value: Any) -> bool:
    return bool(set(_NOISE.sub(" ", str(value or "").upper()).split()) & _COMPANY_WORDS)


# A PAN read with its letters masked, as some PAN copies print or DigiLocker
# shows them: "PXXXXJ KXXXR NXXXX" (product owner 2026-10-28).
_MASKED_TOKEN = re.compile(r"[A-Za-z]X{2,}")


def is_masked(value: Any) -> bool:
    """Whether a printed name has its letters masked with X."""
    return bool(_MASKED_TOKEN.search(str(value or "")))


def masked_matches(masked: Any, full: Any) -> bool:
    """Whether a masked name fits a full one: the same words, each of the same
    length, every letter that is not masked the same ("MXXXXI JXXa" is Minati Jena).
    The full name's honorific is not a word of the name (2026-11-01: "Mr.
    Sushanta Sahoo" on a booking form fits "SXXXXXXA SXXXO"; a PAN prints none).

    Words written together on one side and apart on the other are the same
    words (2026-11-01): "SXXXXXXXXXXN BXXXD" is Soumya Ranjan Barad -- the PAN
    prints SOUMYARANJAN as one word, the booking docket as two. Each masked word
    then covers whole words of the full name, or the other way round, and every
    letter it shows is in its place."""
    left = [t for t in re.sub(r"[^A-Za-z ]+", " ", str(masked or "")).upper().split() if t]
    right = [t for t in re.sub(r"[^A-Za-z ]+", " ", str(full or "")).upper().split() if t]
    if not left:
        return False

    def same(m: str, f: str) -> bool:
        return len(m) == len(f) and all(a == "X" or a == b for a, b in zip(m, f, strict=True))

    def fits(words: list[str]) -> bool:
        return len(left) == len(words) and all(same(m, f) for m, f in zip(left, words, strict=True))

    def fits_joined(words: list[str]) -> bool:
        i = j = 0
        while i < len(left) and j < len(words):
            m, f = left[i], words[j]
            while len(m) != len(f):
                if len(m) < len(f):
                    i += 1
                    if i == len(left):
                        return False
                    m += left[i]
                else:
                    j += 1
                    if j == len(words):
                        return False
                    f += words[j]
            if not same(m, f):
                return False
            i, j = i + 1, j + 1
        return i == len(left) and j == len(words)

    return fits(right) or fits(person_tokens(full)) or fits_joined(right) or fits_joined(person_tokens(full))


def masked_resembles(masked: Any, full: Any) -> bool:
    """Whether a masked name is the full one when the mask does not keep the
    words' lengths (live 2026-11-03, five bookings: a ten-letter first name
    printed with nine Xs between its first and last letters, a six-letter
    surname printed "CX"): the same number of words, and each word's letters that
    show at its two ends are the full word's; a word with no mask is the same
    word. Looser than masked_matches, so used only where the full name is the
    booking's own verified KYC name."""
    left = [t for t in re.sub(r"[^A-Za-z ]+", " ", str(masked or "")).upper().split() if t]
    right = person_tokens(full) or [t for t in re.sub(r"[^A-Za-z ]+", " ", str(full or "")).upper().split() if t]
    right = [str(t).upper() for t in right]
    if not left or len(left) != len(right) or not any("X" in m for m in left):
        return False
    for m, f in zip(left, right, strict=True):
        if "X" not in m:
            if m != f:
                return False
            continue
        if (m[0] != "X" and m[0] != f[0]) or (m[-1] != "X" and m[-1] != f[-1]):
            return False
    return True


def same_organisation(left: Any, right: Any) -> bool:
    """Whether two printed names are the same dealership: the same words
    once the legal suffixes go, one a prefix of the other ("Sarthak Motors"
    and "Sarthak Motors Bhubaneswar"), or one letter apart."""
    a, b = org_tokens(left), org_tokens(right)
    if not a or not b:
        return False
    if a == b or (min(len(a), len(b)) >= 2 and (a[: len(b)] == b or b[: len(a)] == a)):
        return True
    # Initials written apart or together, and a word singular or plural, are the same company
    # (2026-11-19: "Gk and son automobile pvt ltd" is "G K & SONS AUTOMOBILES PRIVATE LIMITED").
    if len(_org_key(a)) >= _MISREAD_MIN and _org_key(a) == _org_key(b):
        return True
    return _tokens_match(a, b) or _close_enough(a, b)


def _org_key(tokens: list[str]) -> str:
    """A company's words written together, each in the singular (SONS -> SON)."""
    return "".join(t[:-1] if len(t) > 3 and t.endswith("S") else t for t in tokens)


def dealership_word(value: Any) -> str | None:
    """The distinctive first word of a dealership's name ("Shivnath Motors"
    -> "SHIVNATH"), or None when it is too short to tell dealerships apart."""
    tokens = org_tokens(value)
    return tokens[0] if tokens and len(tokens[0]) >= _MISREAD_MIN else None


def same_dealership_group(left: Any, right: Any, master_words: list[str]) -> bool:
    """Whether two printed dealer names are variants of one dealership of the
    tenant's dealer master (product owner 2026-10-30: "Shivnath Group",
    "Shivnath Motors (India) Pvt Ltd" and "Shivanath Motors" are one
    dealership for now). Both names must start with the master's distinctive
    word, one letter of misreading allowed."""
    a, b = org_tokens(left), org_tokens(right)
    if not a or not b:
        return False
    for word in master_words:
        if _one_letter_apart(a[0], word) and _one_letter_apart(b[0], word):
            return True
    return False


# A firm's name, as a proprietor's business prints on its documents
# ("M/S SHREE SHYAM ENTERPRISES", "MAA MANGALA TRADERS", "TARA BAKERY").
_FIRM_PREFIX = re.compile(r"^\s*(M\s*/\s*S\b|MESSRS\b)", re.IGNORECASE)
_FIRM_WORDS = frozenset({
    "ENTERPRISE", "ENTERPRISES", "ENTERPRISERS", "TRADERS", "TRADER", "TRADING", "STORE", "STORES", "SUPPLIER",
    "SUPPLIERS", "AGENCY", "AGENCIES", "BAKERY", "BOREWELL", "CONSTRUCTION", "CONSTRUCTIONS", "TRANSPORT",
    "TRANSPORTS", "SERVICE", "SERVICES", "MARBLE", "MARBLES", "TILES", "GLASS", "ASSOCIATES", "AGRO", "ELECTRICAL",
    "ELECTRICALS", "WORKSHOP", "INDUSTRIES", "INDUSTRY", "UDYOG", "ADVERTISING", "CORPORATION", "CENTRE", "CENTER",
    "MEDICAL", "MEDICALS", "HARDWARE", "BUILDERS", "DEVELOPERS", "PROJECTS", "INFRA", "INFRACON", "LOGISTICS",
    "ROADLINES", "CARRIERS", "SOLUTIONS", "FOODS", "HOTEL", "RESTAURANT", "FURNITURE", "JEWELLERS", "TEXTILES",
    "PHARMA", "CLINIC", "HOSPITAL", "SCHOOL", "TRUST", "SOCIETY", "ENGINEERING", "ENGINEERS", "WORKS", "MART",
    "EMPORIUM", "BHANDAR", "SHOP", "PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "COMPANY", "DEPARTMENT", "FIRM",
})


def is_firm_name(value: Any) -> bool:
    """Whether a printed name is a firm's rather than a person's (2026-10-28)."""
    text = str(value or "")
    if _FIRM_PREFIX.search(text):
        return True
    words = set(_NOISE.sub(" ", text.upper()).split())
    return bool(words & _FIRM_WORDS)


def display_name(value: Any) -> str:
    """The name as printed, trimmed, for a task the PC reads."""
    return " ".join(str(value or "").split()) or "blank"


# The relative a KYC page prints beside its holder: the Aadhaar's S/O, D/O or W/O name, the
# PAN's father's (or other relationship) name (2026-12-04).
RELATIVE_FIELDS = ("aadhaar_relationship_name", "pan_father_name", "pan_relationship_name")


def is_relatives_name(name: object, relatives: object) -> bool:
    """Whether a name read as a KYC page's holder is the relative that page prints
    beside the holder (2026-12-04, UTK-SB-261204-006): the address side of Kanishk's
    Aadhaar was read as holder "Sunil Kumar", S/O "Sunil Kumar" -- his father. Such a
    holder name names nobody: the same words as the relative's, exactly (a son and a
    father one letter apart, Rajesh and Ramesh, are two people, so no spelling slack)."""
    words = person_tokens(name) if isinstance(name, str) else []
    if not words:
        return False
    if isinstance(relatives, str) or not isinstance(relatives, list | tuple | set | frozenset):
        relatives = [relatives]
    return any(isinstance(r, str) and person_tokens(r) == words for r in relatives)


# Both caches fill during one job (a DMS report's rows against the Journeys' names) and are
# let go once nobody has asked them anything for ten minutes (memory_release, 9 Dec 2026).
memory_release.empty_when_idle(_sound_key, _same_person)
